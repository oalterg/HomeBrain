#!/bin/bash
set -euo pipefail

# Dashboard updates (including an old manager's self-updated script) must
# leave the manager cgroup before restarting it. A fixed unit rejects overlap.
# Journal/file logging survives the caller disappearing; no pipe back to it.
if [[ "${HOMEBRAIN_UPDATE_DETACHED:-0}" != 1 ]]; then
    exec systemd-run --unit=homebrain-update --collect --wait \
        --setenv=HOMEBRAIN_UPDATE_DETACHED=1 \
        --setenv="ALLOW_DOWNGRADE=${ALLOW_DOWNGRADE:-0}" \
        --setenv="SKIP_PREUPDATE_BACKUP=${SKIP_PREUPDATE_BACKUP:-0}" \
        /bin/bash "$(readlink -f "$0")" "$@"
fi

SCRIPT_DIR="$(dirname "$(readlink -f "$0")")"
source "$SCRIPT_DIR/common.sh"
hold_power_lock

# --- Configuration ---
REPO_OWNER="oalterg"
REPO_NAME="HomeBrain"
INSTALL_DIR="/opt/homebrain"
LOG_FILE="/var/log/homebrain/manager_update.log"
ENV_FILE="$INSTALL_DIR/.env"

if [ -t 1 ]; then :; else exec >> "$LOG_FILE" 2>&1; fi

log_info "========================================"
log_info "Update Started: $(date)"
log_info "Channel: ${1:-stable} | Target: ${2:-main}"

# Arguments: $1 = Channel (stable/beta), $2 = Target Ref
CHANNEL="${1:-stable}"
TARGET_REF="${2:-main}"

# --- Downgrade guard ------------------------------------------------------
# Gathers the installed vs. target version signals and aborts the update if it
# would move the stack backwards (see detect_downgrade in common.sh for why
# that is unrecoverable). Call with the path to the TARGET docker-compose.yml
# so we can compare the Nextcloud image tag; an empty/missing path falls back
# to the release-version signal alone. Honours ALLOW_DOWNGRADE=1 as a
# deliberate, backup-in-hand override.
abort_if_downgrade() {
    local target_compose="${1:-}"

    local inst_channel="" inst_ref="" inst_commit=""
    if [[ -f "$INSTALL_DIR/version.json" ]] && command -v jq >/dev/null 2>&1; then
        inst_channel=$(jq -r '.channel // empty' "$INSTALL_DIR/version.json" 2>/dev/null || echo "")
        inst_ref=$(jq -r '.ref // empty' "$INSTALL_DIR/version.json" 2>/dev/null || echo "")
        inst_commit=$(installed_compare_ref "$INSTALL_DIR/version.json")
    fi

    local inst_nc="" tgt_nc=""
    [[ -f "$INSTALL_DIR/docker-compose.yml" ]] && inst_nc=$(parse_nc_tag "$INSTALL_DIR/docker-compose.yml")
    [[ -n "$target_compose" && -f "$target_compose" ]] && tgt_nc=$(parse_nc_tag "$target_compose")

    local reason
    if reason=$(detect_downgrade "$inst_channel" "$inst_ref" "$CHANNEL" "$TARGET_REF" "$inst_nc" "$tgt_nc"); then
        # A non-stable box moving onto a stable tag is only a real downgrade
        # when the tag predates the installed commit. The pure version signals
        # cannot see ancestry, so ask the GitHub compare API: "behind" or
        # "identical" means the tag contains the installed ref — a roll-forward
        # onto the release channel, which is exactly how a box that once took a
        # beta build gets back onto stable. Compare against the installed
        # commit, not the ref: a beta ref is "main", and once anything merges
        # after a release, TAG...main reads "ahead" however old the box is.
        # Network failure leaves the guard conservative (refuse).
        if [[ "$inst_channel" != "stable" && "$CHANNEL" == "stable" && -n "$inst_commit" ]]; then
            local cmp_status=""
            cmp_status=$(curl -f -s --max-time 20 \
                "https://api.github.com/repos/$REPO_OWNER/$REPO_NAME/compare/${TARGET_REF}...${inst_commit}" \
                2>/dev/null | jq -r '.status // empty' 2>/dev/null) || cmp_status=""
            local installed="$inst_ref"
            [[ "$inst_commit" != "$inst_ref" ]] && installed="${inst_ref} @ ${inst_commit:0:7}"
            if [[ "$cmp_status" == "behind" || "$cmp_status" == "identical" ]]; then
                log_info "Channel move ${inst_channel} (${installed}) -> stable ${TARGET_REF} is a roll-forward (the tag contains ${inst_commit:0:7}); allowing."
                return 0
            fi
            log_info "GitHub compare ${TARGET_REF}...${inst_commit:0:7} (installed ${installed}): ${cmp_status:-no answer}."
        fi
        if [[ "${ALLOW_DOWNGRADE:-0}" == "1" ]]; then
            log_warn "DOWNGRADE OVERRIDE (ALLOW_DOWNGRADE=1): $reason"
            log_warn "Proceeding anyway — Nextcloud and/or the dashboard may break. Hope you have a backup."
            return 0
        fi
        log_error "Refusing downgrade: $reason"
        log_error "HomeBrain updates are one-way: Nextcloud will not start on an older image once"
        log_error "its data has migrated, and the dashboard breaks on a mixed code tree."
        log_error "To go back, restore a pre-upgrade backup instead:"
        log_error "    sudo bash $INSTALL_DIR/scripts/restore.sh"
        log_error "If you understand the risk and have a backup, re-run with ALLOW_DOWNGRADE=1."
        exit 1
    fi
}

# 0. Self-Update Check
# Ensure we start clean even if a previous run aborted without cleanup
SELF_TMP_DIR="/tmp/homebrain_self_update"
rm -rf "$SELF_TMP_DIR"
mkdir -p "$SELF_TMP_DIR"
trap 'rm -rf "$SELF_TMP_DIR"' EXIT

log_info "Checking for update script changes..."

if [ "$CHANNEL" == "stable" ]; then
    BASE_URL="https://raw.githubusercontent.com/$REPO_OWNER/$REPO_NAME/$TARGET_REF/scripts"
else
    BASE_URL="https://raw.githubusercontent.com/$REPO_OWNER/$REPO_NAME/main/scripts"
fi

# Hardened curl: timeout, retries, fail on error
curl -L -f -s --max-time 30 --retry 3 --retry-delay 5 "$BASE_URL/update.sh" -o "$SELF_TMP_DIR/update.sh" || { log_error "Failed to fetch new update script"; exit 1; }
curl -L -f -s --max-time 30 --retry 3 --retry-delay 5 "$BASE_URL/common.sh" -o "$SELF_TMP_DIR/common.sh" || { log_error "Failed to fetch new common script"; exit 1; }

chmod +x "$SELF_TMP_DIR/update.sh"

# Downgrade guard (Layer 1) — MUST run before the self-update re-exec below.
# A stable->old update self-updates to the target's update.sh and exec's it;
# older scripts have no guard, so checking here is the only place that protects
# the re-exec. Fetch the target docker-compose.yml (one level up from BASE_URL)
# for the authoritative Nextcloud tag; if that fetch fails we still catch the
# common beta->stable / older-tag cases from version.json alone.
RAW_ROOT="${BASE_URL%/scripts}"
TARGET_COMPOSE="$SELF_TMP_DIR/target-compose.yml"
curl -L -f -s --max-time 30 --retry 2 --retry-delay 3 "$RAW_ROOT/docker-compose.yml" -o "$TARGET_COMPOSE" \
    || { log_warn "Could not fetch target docker-compose.yml; checking release version only."; rm -f "$TARGET_COMPOSE"; }
abort_if_downgrade "$TARGET_COMPOSE"

CURRENT_UPDATE="$SCRIPT_DIR/update.sh"
CURRENT_COMMON="$SCRIPT_DIR/common.sh"

if ! cmp -s "$CURRENT_UPDATE" "$SELF_TMP_DIR/update.sh" || ! cmp -s "$CURRENT_COMMON" "$SELF_TMP_DIR/common.sh" ; then
    log_info "Changes detected in update.sh or common.sh. Reloading with new versions..."
    exec "$SELF_TMP_DIR/update.sh" "$CHANNEL" "$TARGET_REF"
fi

log_info "Update script and common up-to-date. Proceeding..."

# Before anything long starts: a nightly upgrade's needrestart must not
# restart this unit mid-update (see install_needrestart_guard).
install_needrestart_guard || log_warn "needrestart guard not written — an unattended upgrade could restart this update."

load_env

# 1. Prepare Environment
mkdir -p "/tmp" # Ensure tmp exists
TEMP_DIR=$(mktemp -d)
trap 'rm -rf "$TEMP_DIR" "$SELF_TMP_DIR"' EXIT  # Double-trap for safety

# 2. Download Artifact
if [ "$CHANNEL" == "stable" ]; then
    URL="https://github.com/$REPO_OWNER/$REPO_NAME/archive/refs/tags/$TARGET_REF.tar.gz"
else
    URL="https://github.com/$REPO_OWNER/$REPO_NAME/archive/refs/heads/main.tar.gz"
fi

log_info "Downloading from $URL..."
curl -L -f -s --max-time 60 --retry 3 --retry-delay 5 "$URL" -o "$TEMP_DIR/update.tar.gz" || { log_error "Download failed"; exit 1; }

# 3. Extract
log_info "Extracting..."
mkdir -p "$TEMP_DIR/extract"
tar -xzf "$TEMP_DIR/update.tar.gz" --strip-components=1 -C "$TEMP_DIR/extract" || { log_error "Extraction failed"; exit 1; }
# Beta downloads whatever main is at this moment, so record the commit the
# archive itself names; the downgrade guard compares a release against it.
INSTALLED_COMMIT="$(tarball_commit "$TEMP_DIR/update.tar.gz")"
if [[ -n "$INSTALLED_COMMIT" ]]; then
    log_info "Archive is commit ${INSTALLED_COMMIT:0:7}."
else
    log_warn "Archive names no commit; a later move to stable will compare against '${TARGET_REF}'."
fi

# Downgrade guard (Layer 2) — authoritative, network-free re-check now that the
# real target tree is on disk. Runs before the destructive rsync so a downgrade
# that slipped past the best-effort Layer 1 fetch still aborts before any data
# or code is touched.
abort_if_downgrade "$TEMP_DIR/extract/docker-compose.yml"

# 4. Atomic File Sync
log_info "Applying file updates, preserving configuration..."

# Capture pinned dep versions before sync so we can detect bumps afterward
old_llama_tag=""
old_openclaw_ver=""
old_vault_tag=""
if [[ -f "$INSTALL_DIR/config/platform_models.json" ]]; then
    cp "$INSTALL_DIR/config/platform_models.json" "$TEMP_DIR/previous-models.json"
fi
if command -v jq >/dev/null 2>&1 && [[ -f "$INSTALL_DIR/config/versions.json" ]]; then
    old_llama_tag=$(jq -r '.llama_cpp.tag // empty' "$INSTALL_DIR/config/versions.json" 2>/dev/null || echo "")
    old_openclaw_ver=$(jq -r '.openclaw.version // empty' "$INSTALL_DIR/config/versions.json" 2>/dev/null || echo "")
    old_vault_tag=$(jq -r '.vaultwarden.tag // empty' "$INSTALL_DIR/config/versions.json" 2>/dev/null || echo "")
fi

# Back up the docker-compose.yml just in case
cp "$INSTALL_DIR/docker-compose.yml" "$TEMP_DIR/extract/docker-compose.yml.backup"

# rsync ensures we get new files, delete removed files, but exclude our preserved configs from being overwritten if they were missing in source.
# --delete removes every box-state file the tarball lacks, so each one written
# into INSTALL_DIR must be listed. Losing .installed_versions.json rebuilt
# llama.cpp from source on every Arc update; losing .secret_key logged
# everyone out; x86 keeps factory_config.txt here (no /boot/firmware); and a
# legacy box's Nextcloud data would be gone before the layout migration below
# could move it. test_update_guard.sh fails when a new path is missing here.
rsync -a --delete \
--exclude='.env' \
--exclude='.setup_complete' \
--exclude='docker-compose.override.yml' \
--exclude='.git' \
--exclude='version.json' \
--exclude='venv' \
--exclude='.platform.json' \
--exclude='.ai_setup_state' \
--exclude='.installed_versions.json' \
--exclude='.secret_key' \
--exclude='.first_boot_update_done' \
--exclude='.registration_complete' \
--exclude='.setup_started' \
--exclude='.install_creds_staging' \
--exclude='.restoring' \
--exclude='.restore_failed' \
--exclude='factory_config.txt' \
--exclude='install_creds.json' \
--exclude='/nextcloud-data' \
"$TEMP_DIR/extract/" "$INSTALL_DIR/" || { log_error "Rsync failed"; exit 1; }

# Refresh the hardware record against the freshly-synced common.sh. Excluded
# from the rsync above (it is generated state, not shipped code) so a failure
# here leaves the previous record in place rather than no record at all.
emit_platform_json || log_warn "Could not refresh the platform record."

# 4b. Pre-update snapshot — DB dumps + configs + vault + OpenClaw (everything
# except the Nextcloud data tree, which updates don't touch), so "restore a
# pre-upgrade backup" is always possible instead of a hope. Placed AFTER the
# rsync so the freshly-synced backup.sh (which understands --strategy system)
# runs, and BEFORE any docker image pull/up or dependency bump — the steps
# that actually migrate data forward. Non-fatal: a missing backup drive must
# not make updates impossible, but we warn loudly. SKIP_PREUPDATE_BACKUP=1
# skips it.
if [[ -f "$INSTALL_DIR/.setup_complete" && "${SKIP_PREUPDATE_BACKUP:-0}" != "1" ]]; then
    # Internal-storage mode has no mountpoint — backup.sh mkdirs its own dir.
    if [[ "${BACKUP_INTERNAL:-false}" == "true" ]] \
        || mountpoint -q "${BACKUP_MOUNTDIR:-/mnt/backup}" 2>/dev/null; then
        log_info "Taking pre-update system snapshot..."
        # --skip-offsite: this snapshot is a LOCAL rollback point and the
        # update blocks until backup.sh exits — without the flag a configured
        # off-site mirror turns every update into a multi-hour WAN upload.
        # The scheduled backup mirrors on its own cadence.
        if bash "$INSTALL_DIR/scripts/backup.sh" --strategy system --skip-offsite; then
            log_info "Pre-update snapshot complete."
        else
            log_warn "PRE-UPDATE SNAPSHOT FAILED — continuing, but there is no fresh restore point for this update."
        fi
    else
        log_warn "No backup drive mounted — skipping pre-update snapshot."
    fi
fi

# Update pinned deps when versions.json changed in this release
if command -v jq >/dev/null 2>&1 && [[ -f "$INSTALL_DIR/config/versions.json" ]]; then
    new_llama_tag=$(jq -r '.llama_cpp.tag // empty' "$INSTALL_DIR/config/versions.json" 2>/dev/null || echo "")
    new_openclaw_ver=$(jq -r '.openclaw.version // empty' "$INSTALL_DIR/config/versions.json" 2>/dev/null || echo "")
    new_vault_tag=$(jq -r '.vaultwarden.tag // empty' "$INSTALL_DIR/config/versions.json" 2>/dev/null || echo "")
    # Vault tag drives the vaultwarden image — write it into .env so the next
    # `docker compose pull/up` picks the new image. Compose pull below handles
    # the actual rebuild.
    if [[ -n "$new_vault_tag" ]] && [[ "$old_vault_tag" != "$new_vault_tag" ]]; then
        log_info "Vaultwarden: ${old_vault_tag:-unset} → ${new_vault_tag}. Updating .env pin."
        if grep -q "^VAULTWARDEN_TAG=" "$ENV_FILE" 2>/dev/null; then
            sed -i "s|^VAULTWARDEN_TAG=.*|VAULTWARDEN_TAG='${new_vault_tag}'|" "$ENV_FILE"
        else
            echo "VAULTWARDEN_TAG='${new_vault_tag}'" >> "$ENV_FILE"
        fi
        # Re-export, don't just rewrite the file. `load_env` above did `set -a;
        # source .env`, so on every bump after the first the OLD tag is already
        # an exported variable — and Compose resolves ${VAULTWARDEN_TAG} from the
        # real environment in preference to --env-file. Without this the sed is
        # correct on disk and completely ignored, and the box silently keeps the
        # previous image. (The `load_env` further down happens to paper over this
        # today, but only when utilities.sh is present and executable.)
        export VAULTWARDEN_TAG="$new_vault_tag"
    fi
    # The agent's web browser, before the OpenClaw refresh below: that refresh
    # turns OpenClaw's Chrome-driven browser tool off only once the camofox
    # image exists.
    if [[ "${HAS_GPU:-false}" == "true" ]] && command -v openclaw >/dev/null 2>&1; then
        ensure_camofox || log_warn "The agent keeps the browser it had until the next update."
        ensure_bw || log_warn "The agent cannot read the vault until the next update."
    fi
    # Resolve from INSTALL_DIR, not SCRIPT_DIR: after the self-reload re-exec'd
    # the new update.sh from /tmp/homebrain_self_update, $SCRIPT_DIR points there
    # — and only update.sh + common.sh are downloaded into that dir. A
    # $SCRIPT_DIR-relative path would miss update-deps.sh entirely, so this whole
    # block (llama/openclaw version bumps AND the plugin/config drift catch-all)
    # would silently skip on every update that also changes update.sh. The
    # rsync above already put the current update-deps.sh in place under INSTALL_DIR.
    UPDATE_DEPS_SCRIPT="$INSTALL_DIR/scripts/update-deps.sh"
    if [[ -f "$UPDATE_DEPS_SCRIPT" ]] && [[ "${HAS_GPU:-false}" == "true" ]]; then
        # The shared tag stays put when only a source recipe moves (SYCL tracks
        # a llama.cpp commit while Vulkan stays on the release asset). Compare
        # the pin this platform actually installs, and regenerate the unit so
        # a backend change picks up its flags rather than only swapping the binary.
        llama_want="$new_llama_tag"
        llama_src=""
        if [[ -n "${HB_PLATFORM_TAG:-}" ]]; then
            # git_ref plus a hash of any patches, as install_llamacpp records it
            llama_src=$(llama_source_build_id "$INSTALL_DIR/config/versions.json" \
                "$HB_PLATFORM_TAG") || die "Could not resolve the llama.cpp source build; check the pinned patches."
            [[ -n "$llama_src" ]] && llama_want="$llama_src"
        fi
        llama_have=""
        if [[ -f "$INSTALL_DIR/.installed_versions.json" ]]; then
            llama_have=$(jq -r '.llama_cpp.tag // empty' "$INSTALL_DIR/.installed_versions.json" 2>/dev/null || echo "")
        fi
        # Three reasons to reinstall: the shared pin moved (not for a source
        # build with its own commit: update_llama rebuilds unconditionally, ~10
        # minutes on the Arc); a source build is not at its commit (an unknown
        # record counts, as before); a release install is known to lag its pin.
        if { [[ -z "$llama_src" && -n "$new_llama_tag" && "$old_llama_tag" != "$new_llama_tag" ]] \
            || [[ -n "$llama_src" && "$llama_src" != "$llama_have" ]] \
            || { [[ -z "$llama_src" ]] && pin_lags "$llama_want" "$llama_have"; }; }; then
            log_info "llama.cpp: ${llama_have:-${old_llama_tag:-unset}} → ${llama_want}. Updating binary..."
            bash "$INSTALL_DIR/scripts/utilities.sh" update_llama || log_warn "llama.cpp update failed — check logs."
        elif [[ "${HB_GPU_BACKEND:-}" == "sycl" ]]; then
            bash "$INSTALL_DIR/scripts/utilities.sh" refresh_llama_runtime "$TEMP_DIR/previous-models.json" \
                || log_warn "SYCL runtime refresh failed — check logs."
        fi
        # A missing binary is a first install, owned by start_ai_auto_setup
        # below. This branch is an in-place upgrade of a stack that is already
        # there; running it on an absent install would pull OpenClaw in before
        # llama-server and block the update on npm.
        openclaw_have=$(installed_openclaw_version "$INSTALL_DIR/.installed_versions.json")
        if { [[ -n "$new_openclaw_ver" && "$old_openclaw_ver" != "$new_openclaw_ver" ]] \
             || pin_lags "$new_openclaw_ver" "$openclaw_have"; } \
           && command -v openclaw >/dev/null 2>&1; then
            log_info "OpenClaw: ${openclaw_have:-${old_openclaw_ver:-unset}} → ${new_openclaw_ver}. Updating..."
            bash "$UPDATE_DEPS_SCRIPT" openclaw || log_warn "OpenClaw update failed — check logs."
        else
            # Config drift catch-all. The openclaw npm package didn't change,
            # but the patch_openclaw_config jq pipeline in utilities.sh (new
            # schema keys, one-shot migrations, refreshed allowedOrigins, …)
            # still might have — and it is otherwise ONLY applied by
            # setup_openclaw (which the version-bump branch above runs and
            # this one does not).
            # Delegate to utilities.sh's `refresh_openclaw` subcommand, run as a
            # SUBPROCESS — never `source` it. Sourcing utilities.sh executes
            # common.sh's top-level side effects under this script's `set -e`, and
            # resets SCRIPT_DIR to this script's $0 (the /tmp self-update dir after
            # the re-exec), so load_versions' `die` fires on the wrong path and
            # exits THIS script straight past any `|| true`. A subprocess keeps
            # utilities.sh's SCRIPT_DIR / set -e / die fully isolated — we only
            # read its return code. The subcommand snapshots openclaw.json,
            # re-patches config (which includes one-shot migrations like the
            # WhatsApp removal), and restarts the gateway only when the file
            # actually changed.
            UTILS_FILE="$INSTALL_DIR/scripts/utilities.sh"
            if command -v openclaw >/dev/null 2>&1 && [[ -f "$UTILS_FILE" ]]; then
                log_info "Refreshing openclaw config against current install..."
                bash "$UTILS_FILE" refresh_openclaw \
                    || log_warn "openclaw config refresh failed — check logs."
            else
                log_warn "openclaw config refresh skipped: openclaw=$(command -v openclaw||echo missing) utils=$UTILS_FILE present=$([[ -f $UTILS_FILE ]]&&echo y||echo n)"
            fi
        fi
    fi
fi

bash "$INSTALL_DIR/scripts/utilities.sh" refresh_whisper_runtime \
    || log_warn "Whisper CPU isolation refresh failed — check logs."
# Speech-to-text on the GPU when the configured model leaves room for it.
bash "$INSTALL_DIR/scripts/utilities.sh" apply_whisper_device \
    || log_warn "Whisper GPU placement failed — check logs."
# picture.sh install copies the ComfyUI launcher once; keep it current.
COMFY_LAUNCHER="${HOMEBRAIN_HOME:-/home/homebrain}/comfy-xpu.sh"
if [[ -f "$COMFY_LAUNCHER" ]] && ! cmp -s "$INSTALL_DIR/config/comfy-xpu.sh" "$COMFY_LAUNCHER"; then
    install -o homebrain -g homebrain -m 755 "$INSTALL_DIR/config/comfy-xpu.sh" "$COMFY_LAUNCHER" \
        && log_info "Picture launcher updated." || log_warn "Picture launcher update failed."
fi
# Only on a box that already has the mesh client: installing it is the owner's
# choice (dashboard → Remote access). No-op when the pin is what is installed.
if command -v tailscale >/dev/null 2>&1; then
    bash "$INSTALL_DIR/scripts/utilities.sh" ensure_tailscale \
        || log_warn "tailscale pin refresh failed — check logs."
fi
# Boxes provisioned before auto-setup, and a failed first attempt. No-op when
# the stack is installed, opted out, or this GPU is not first-class. Detached,
# so the update does not wait on the download.
start_ai_auto_setup

# 5. Dependency Management
log_info "Updating Python dependencies..."
install_python_venv_deps

# 6a. Service Synchronization (Golden Master)
# This generalized block handles ALL service file updates (Gunicorn, Venv, or future changes).
# It ensures the active systemd units match the repository versions exactly.
UNITS_CHANGED=false
for UNIT in homebrain-manager.service homebrain-health.service homebrain-health.timer \
            homebrain-nighttime.service homebrain-nighttime.timer \
            homebrain-offsite.service homebrain-offsite.timer \
            homebrain-ha-watch.service homebrain-email-watch.service \
            homebrain-media.service homebrain-picture.service homebrain-video.service \
            homebrain-gpu-recover.service homebrain-gpu-recover.timer \
            homebrain-gpu-wedged.service homebrain-gpu-aspm.service \
            homebrain-gpu-keepalive.service homebrain-gpu-keepalive.timer \
            homebrain-activity-led.service \
            homebrain-mdns.service inhibit-sleep.service; do
    INSTALLED_SVC="/etc/systemd/system/$UNIT"
    REPO_SVC="$INSTALL_DIR/config/$UNIT"

    if [ -f "$REPO_SVC" ]; then
        # silent compare: returns 1 if different
        if ! cmp -s "$REPO_SVC" "$INSTALLED_SVC"; then
            log_info "$UNIT drift detected. Synchronizing with repository version..."

            # Backup and atomic replace
            [ -f "$INSTALLED_SVC" ] && cp "$INSTALLED_SVC" "${INSTALLED_SVC}.bak_$(date +%s)"
            cp "$REPO_SVC" "$INSTALLED_SVC"
            chmod 644 "$INSTALLED_SVC"
            UNITS_CHANGED=true
        fi
    else
        log_warn "Repository service file missing ($REPO_SVC). Skipping synchronization."
    fi
done
# The fixed morning briefing. The agent makes its own now.
if [[ -f /etc/systemd/system/homebrain-briefing.timer ]]; then
    systemctl disable --now homebrain-briefing.timer || true
    rm -f /etc/systemd/system/homebrain-briefing.* /var/lib/homebrain/briefing{,_state}.json
    systemctl daemon-reload
fi
if [ "$UNITS_CHANGED" = true ]; then
    systemctl daemon-reload
    log_info "Service files synchronized."
    # A running inhibitor keeps the locks it started with.
    systemctl try-restart inhibit-sleep.service || true
    # Caddy takes host :80/:443. Release gunicorn from :80 before compose publishes Caddy.
    systemctl restart homebrain-manager || die "Manager restart failed; aborting LAN migration."
fi
# The health timer ships disabled on boxes provisioned before it existed —
# enable it (idempotent). smartmontools is a provision-time dep; install it
# here once so pre-existing boxes get SMART monitoring too (best-effort).
systemctl enable --now homebrain-health.timer 2>/dev/null || true
chmod +x "$INSTALL_DIR/scripts/recover_gpu.sh" 2>/dev/null || true
# HomeCloud has no llama-server unit. Enabling the timer there logs a skipped
# condition every minute and never has anything to recover.
if [[ -f /etc/systemd/system/llama-server.service ]]; then
    command -v fuser >/dev/null 2>&1 || apt-get install -y -qq psmisc \
        || log_warn "GPU recovery needs psmisc (fuser)."
    systemctl enable --now homebrain-gpu-recover.timer 2>/dev/null || true
    systemctl enable --now homebrain-gpu-keepalive.timer 2>/dev/null || true
fi
install_gpu_power_units
# Same for the off-site resume timer on boxes provisioned before it existed.
systemctl enable --now homebrain-offsite.timer 2>/dev/null || true
# HA watchers: ping on HA state_changed. Unit condition is OpenClaw present.
systemctl enable --now homebrain-ha-watch.service 2>/dev/null || true
systemctl enable --now homebrain-email-watch.service 2>/dev/null || true
systemctl enable --now homebrain-media.service 2>/dev/null || true
systemctl enable homebrain-activity-led.service 2>/dev/null || true
# Restart, so a running one picks up a changed script.
systemctl restart homebrain-activity-led.service || log_warn "Activity light failed to restart."
# mDNS aliases for nc/vault/ha-homebrain.local. New on boxes that predates LAN HTTPS.
command -v avahi-publish >/dev/null 2>&1 \
    || apt-get install -y -qq avahi-daemon avahi-utils libnss-mdns 2>/dev/null \
    || log_warn "avahi install failed — nc/vault/ha-homebrain.local will not resolve on the LAN."
chmod +x "$INSTALL_DIR/scripts/publish_mdns.sh" 2>/dev/null || true
ensure_lan_hosts
systemctl enable --now avahi-daemon.service 2>/dev/null || true
systemctl enable homebrain-mdns.service 2>/dev/null || true
systemctl restart homebrain-mdns.service || log_warn "LAN name publisher failed to restart."
# Drop the short-lived drop-in that delayed dockerd until a default route
# existed. It delayed every boot, and the tunnel it was for is gone.
# Idempotent, no-op on a box that never had it.
remove_docker_wait_dropin || log_warn "Could not remove the docker wait-for-route drop-in."
# Passwordless sudo for the agent. Only ensure_homebrain_user installs this,
# and update.sh never calls it — it runs `docker compose up` directly rather
# than deploy.sh. Without this an updated box gets the openclaw side of the
# change (tools.exec=full, applied by refresh_openclaw above, so the agent
# stops asking for approval) while sudo still demands a password — every
# privileged command the agent tries then fails. Half-applied is worse than
# either end state. Idempotent; validates with visudo before installing.
ensure_homebrain_sudo || log_warn "Could not configure passwordless sudo for ${HOMEBRAIN_USER}."
command -v smartctl >/dev/null 2>&1 || apt-get install -y -qq smartmontools 2>/dev/null \
    || log_warn "smartmontools install failed — SMART monitoring disabled until next update."

# The HA MCP runs on the system python and needs a websocket client for
# device setup (registries, flows, translations are websocket-only).
python3 -c 'import websocket' 2>/dev/null || apt-get install -y -qq python3-websocket 2>/dev/null \
    || log_warn "python3-websocket install failed — the agent cannot set up Home Assistant devices."

# Boxes provisioned before phone pairing shipped have no qrencode, and the
# pairing card is the whole feature.
command -v qrencode >/dev/null 2>&1 || apt-get install -y -qq qrencode 2>/dev/null \
    || log_warn "qrencode install failed — the phone pairing code cannot be drawn."

# OS security patches apply themselves nightly (Debian defaults: security
# origin only, no automatic reboots — kernel updates wait for the next manual
# reboot). Idempotent, best-effort.
command -v unattended-upgrade >/dev/null 2>&1 || apt-get install -y -qq unattended-upgrades 2>/dev/null \
    || log_warn "unattended-upgrades install failed — OS security patches stay manual."
if command -v unattended-upgrade >/dev/null 2>&1; then
    printf 'APT::Periodic::Update-Package-Lists "1";\nAPT::Periodic::Unattended-Upgrade "1";\n' \
        > /etc/apt/apt.conf.d/20auto-upgrades
fi

# Remove the stale OpenClaw firewall allow older provisions added — the
# gateway binds loopback only and is reached via the manager's proxy, so the
# rule just advertised a closed port. Idempotent, no-op without ufw.
command -v ufw >/dev/null 2>&1 && ufw delete allow 18789/tcp >/dev/null 2>&1 || true
# LAN HTTPS: Caddy on 80/443; manager :8000 only from the Docker bridge.
if command -v ufw >/dev/null 2>&1 && ufw status 2>/dev/null | grep -q "active"; then
    ufw allow 80/tcp >/dev/null 2>&1 || true
    ufw allow 443/tcp >/dev/null 2>&1 || true
    ufw delete allow from 172.16.0.0/12 to any port 8000 proto tcp >/dev/null 2>&1 || true
    ufw delete allow 8080/tcp >/dev/null 2>&1 || true
    ufw delete allow 8123/tcp >/dev/null 2>&1 || true
fi

# Migrate backup scheduling cron -> persistent systemd timer. Cron silently
# skips runs the box sleeps through; the timer catches up on next boot. Only
# when a cron entry exists (i.e. the user actually configured backups) —
# never invent a schedule.
if [[ -f /etc/cron.d/homebrain-backup || -f /etc/cron.d/nextcloud-backup ]]; then
    log_info "Migrating backup schedule from cron to a persistent systemd timer..."
    bash "$INSTALL_DIR/scripts/utilities.sh" backup_timer \
        || log_warn "Backup timer migration failed — cron entry left in place."
fi


# 6b. Layout Migration (idempotent — _detect_migration_work probes first;
# no-op on already-consolidated targets, so this is safe to run every update).
# Runs AFTER rsync (so the latest migrate_to_consolidated_layout is in place)
# and BEFORE docker compose pull/up (so any data move + .env rewrite is
# reflected in the next mount).
#
# Resolve from INSTALL_DIR, not SCRIPT_DIR: when self-reload exec'd the new
# update.sh from /tmp/homebrain_self_update, $SCRIPT_DIR points there — and
# only update.sh + common.sh are downloaded into that dir, so utilities.sh
# would be missing and migration would silently skip.
INSTALLED_UTILS="$INSTALL_DIR/scripts/utilities.sh"
if [[ -x "$INSTALLED_UTILS" ]]; then
    log_info "Running directory consolidation migration..."
    if ! bash "$INSTALLED_UTILS" migrate; then
        log_warn "Migration reported issues; continuing — see /var/log/homebrain for details."
    fi
    # Migration may have rewritten NEXTCLOUD_DATA_DIR; reload so the
    # docker compose step below sees the canonical path.
    load_env
else
    log_warn "utilities.sh missing at $INSTALLED_UTILS — skipping migration."
fi

# 6. Docker Stack Update
log_info "Updating Docker Stack..."
retire_tunnel
# A box that changed subnet since it was provisioned still carries the old
# VAULT_LAN_IP in .env, so Caddy's cert names an address it no longer answers
# on. Re-derive before `up`, which then recreates caddy with the right SAN.
refresh_vault_lan_ip
strip_vault_config_overrides
migrate_stick_override
cd "${INSTALL_DIR}" || die "Failed to cd to ${INSTALL_DIR}"
# Runtime profiles so a running proton-bridge is rebuilt when its tag moves and
# is not treated as an orphan by `up --remove-orphans`.
profiles=$(get_runtime_profiles)
ensure_searxng_secret
if camofox_installed; then ensure_camofox_key; fi
# Pull latest images defined in compose
docker compose --env-file "$ENV_FILE" $(get_compose_args) ${profiles} pull --ignore-buildable || { log_error "Docker pull failed"; exit 1; }
# A box that missed a Nextcloud major steps through it before the new image starts.
nextcloud_step_through
# Restart containers (recreates them if image changed or compose file changed)
docker compose --env-file "$ENV_FILE" $(get_compose_args) ${profiles} up -d --remove-orphans || { log_error "Docker up failed"; exit 1; }
# `up` leaves Caddy running when only its mounted config changed, and rsync put
# a new file in place: the container still holds the old one until a restart.
if ! docker compose --env-file "$ENV_FILE" $(get_compose_args) exec -T caddy cat /etc/caddy/Caddyfile 2>/dev/null \
        | cmp -s - "$INSTALL_DIR/config/Caddyfile"; then
    docker compose --env-file "$ENV_FILE" $(get_compose_args) restart caddy \
        || log_warn "Caddy did not restart; its new routes start with the next reboot."
fi

# Teach Nextcloud the HTTPS names. A box that still has overwriteprotocol=http
# and http://homebrain.local:8080 would fight the new Caddy routes.
# A Nextcloud major upgrade runs before the container reports healthy: over
# three minutes on a Pi 4. The wait ends as soon as it is healthy.
wait_for_healthy "nextcloud" 600 || die "Nextcloud is not ready for proxy migration."
configure_nc_ha_proxy_settings || die "Failed to apply LAN HTTPS proxy settings."

# 6c. Nextcloud schema reconcile — a docker image bump lands new code in the
# html volume, but the DB migration still has to run. The image entrypoint's
# auto-upgrade is skipped when the container isn't recreated and can be left
# incomplete after a recovery, stranding NC on the "use the command line
# updater" page. reconcile_nextcloud is an idempotent no-op when nothing pends.
reconcile_nextcloud

# 6d. The images this update replaced. After the stack is up, so a failed
# update keeps them.
prune_superseded_images || log_warn "Could not remove superseded images."

# 7. Write Version File
cat > "$INSTALL_DIR/version.json" <<EOF
{
  "channel": "$CHANNEL",
  "ref": "$TARGET_REF",
  "commit": "$INSTALLED_COMMIT",
  "updated_at": "$(date -u +"%Y-%m-%dT%H:%M:%SZ")"
}
EOF

log_info "Restarting Manager Service..."
systemctl restart homebrain-manager || { log_error "Service restart failed"; exit 1; }
