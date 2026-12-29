#!/bin/bash

# --- Global Configuration ---
# Overridable so a probe can source this file without pointing at the live tree
# (emit_platform_json writes under INSTALL_DIR). Everything else keeps the
# hardcoded default it always had.
export INSTALL_DIR="${INSTALL_DIR:-/opt/homebrain}"
# Same reason: sourcing this file mkdir's LOG_DIR, which needs root. Under
# `set -e` that made every script here unrunnable off the box, so a test could
# source common.sh but never invoke utilities.sh as the manager actually does.
export LOG_DIR="${LOG_DIR:-/var/log/homebrain}"
export ENV_FILE="$INSTALL_DIR/.env"
export COMPOSE_FILE="$INSTALL_DIR/docker-compose.yml"
export OVERRIDE_FILE="$INSTALL_DIR/docker-compose.override.yml"
export BACKUP_MOUNTDIR="/mnt/backup"
# The no-drive location (BACKUP_INTERNAL=true). Mirrors INTERNAL_BACKUP_DIR in
# app.py; the two must name the same directory.
export INTERNAL_BACKUP_DIR="${INTERNAL_BACKUP_DIR:-/var/backups/homebrain}"

# HBK1 envelope helper (docs/plans/BACKUP_UNLOCK.md). Prefer the box venv so
# `cryptography` is present; fall back to whatever python3 is on PATH (CI).
backup_crypto_python() {
    if [[ -x "${INSTALL_DIR}/venv/bin/python3" ]]; then
        printf '%s\n' "${INSTALL_DIR}/venv/bin/python3"
    else
        printf '%s\n' "python3"
    fi
}
BACKUP_CRYPTO="${INSTALL_DIR}/src/backup_crypto.py"

# --- Canonical HomeBrain OS User ---
export HOMEBRAIN_USER="homebrain"
export HOMEBRAIN_HOME="/home/${HOMEBRAIN_USER}"

# Ensure log directory exists
mkdir -p "$LOG_DIR"

# --- Logging Helpers ---
log_info() { echo "[INFO] $1" >&2; }
log_warn() { echo "[WARN] $1" >&2; }
log_error() { echo "[ERROR] $1" >&2; }
die() { log_error "$1" >&2; exit 1; }

# Stable inode, shared for the entire operation; nighttime takes it exclusively.
# Never unlink this lock. Child scripts may take another shared descriptor.
hold_power_lock() {
    local state_dir="${HOMEBRAIN_STATE_DIR:-/var/lib/homebrain}"
    [[ -f "$state_dir/nighttime.json" ]] || return 0
    exec 197>"$state_dir/power.lock"
    flock -sn 197 || die "Nighttime shutdown is starting; retry after the box wakes."
}

# Run a command as the HomeBrain OS user with systemd user session environment.
# Required for openclaw daemon/gateway which uses systemd user services.
run_as_admin() {
    local hb_uid
    hb_uid=$(id -u "${HOMEBRAIN_USER}")
    # Ensure linger is enabled (allows user services without login)
    loginctl enable-linger "${HOMEBRAIN_USER}" 2>/dev/null || true
    # Ensure runtime dir exists
    mkdir -p "/run/user/${hb_uid}" 2>/dev/null || true
    chown "${HOMEBRAIN_USER}:${HOMEBRAIN_USER}" "/run/user/${hb_uid}" 2>/dev/null || true
    # From a directory the admin user can enter. Run by hand via sudo, the
    # caller's cwd is often a home directory it cannot, and OpenClaw's node
    # then fails to spawn systemctl (EACCES): `daemon install` and doctor's
    # gateway ownership check both break.
    (
        cd / || exit
        sudo -u "${HOMEBRAIN_USER}" \
            XDG_RUNTIME_DIR="/run/user/${hb_uid}" \
            DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/${hb_uid}/bus" \
            "$@"
    )
}

# --- Downgrade Protection ---
# HomeBrain's update path is one-way. Two things make a downgrade unsafe:
#   1. Nextcloud migrates its data + config version forward the first time a
#      newer image boots, then *refuses to start* on an older image
#      ("update needed" / "version of the data is higher than the docker
#      image version"). There is no supported automated rollback.
#   2. The Flask manager's templates and app.py move together; a partially- or
#      fully-applied downgrade leaves new templates rendered by an old app.py
#      that lacks the inject_platform() context processor, so every page 500s
#      with `'platform' is undefined`.
# The only safe way back is restore.sh from a pre-upgrade backup, so we refuse
# downgrades up front instead of letting them corrupt state.

# version_lt A B -> exit 0 (true) if version A is strictly older than B.
# Pure bash dot-segment compare: no `sort -V`, so it behaves identically on the
# Linux targets and on a macOS dev box running the test suite. Non-numeric
# trailing junk in a segment (e.g. "0-rc1") is stripped to its leading digits.
version_lt() {
    if [ "$1" = "$2" ]; then return 1; fi
    local IFS=.
    # shellcheck disable=SC2206  # word-splitting on '.' is intentional here
    local -a a=($1) b=($2)
    local i max=${#a[@]}
    if [ "${#b[@]}" -gt "$max" ]; then max=${#b[@]}; fi
    for ((i = 0; i < max; i++)); do
        local ai="${a[i]:-0}" bi="${b[i]:-0}"
        ai="${ai%%[!0-9]*}"; bi="${bi%%[!0-9]*}"
        ai=$((10#${ai:-0})); bi=$((10#${bi:-0}))
        if ((ai < bi)); then return 0; fi
        if ((ai > bi)); then return 1; fi
    done
    return 1
}

# parse_nc_tag FILE -> echoes the x.y.z Nextcloud version from a docker-compose
# file (ignores the "-apache" image suffix). Empty if not found.
parse_nc_tag() {
    grep -Eo 'nextcloud:[0-9]+\.[0-9]+\.[0-9]+' "$1" 2>/dev/null | head -n1 | cut -d: -f2
}

# tarball_commit ARCHIVE -> echoes the commit a GitHub (git archive) tarball was
# cut from, read from its pax global header. Empty for an archive that carries
# none, so callers fall back to the ref they asked for.
tarball_commit() {
    python3 -I - "$1" 2>/dev/null <<'PY' || true
import re, sys, tarfile
with tarfile.open(sys.argv[1]) as t:
    c = t.pax_headers.get("comment", "")
print(c if re.fullmatch(r"[0-9a-f]{40}", c) else "")
PY
}

# installed_compare_ref VERSION_JSON -> echoes what the downgrade guard asks
# GitHub to compare a release tag against: the commit update.sh last installed.
# A version.json from before commits were recorded gives its ref instead. On a
# beta box that ref is the literal "main", which moves with every merge, so a
# release cut before the latest merge looked older than the box.
installed_compare_ref() {
    [[ -f "$1" ]] || return 0
    jq -r 'if (.commit // "") != "" then .commit else (.ref // empty) end' "$1" 2>/dev/null || true
}

# detect_downgrade <inst_channel> <inst_ref> <tgt_channel> <tgt_ref> \
#                  <inst_nc_tag> <tgt_nc_tag>
# Echoes a human-readable reason and returns 0 when moving installed->target is
# a downgrade; returns 1 (silent) otherwise. Pure function — no I/O beyond the
# reason on stdout — so it is exhaustively unit-tested.
detect_downgrade() {
    local inst_channel="$1" inst_ref="$2" tgt_channel="$3" tgt_ref="$4"
    local inst_nc="$5" tgt_nc="$6"

    # 1. Nextcloud is the unrecoverable one — check it first and report loudest.
    if [ -n "$inst_nc" ] && [ -n "$tgt_nc" ] && version_lt "$tgt_nc" "$inst_nc"; then
        echo "Nextcloud ${inst_nc} -> ${tgt_nc} (data already migrated to ${inst_nc}; the older image will refuse to start)"
        return 0
    fi

    # 2. HomeBrain release regression. update.sh treats every non-"stable"
    #    channel (beta, dev, ...) as the bleeding edge: it builds from main,
    #    which is at or ahead of every stable tag. So any non-stable -> stable
    #    move is a downgrade by definition. stable -> stable compares the tags.
    if [ -n "$inst_channel" ]; then
        if [ "$inst_channel" != "stable" ] && [ "$tgt_channel" = "stable" ]; then
            echo "${inst_channel} (tracks main) -> stable ${tgt_ref} (main is ahead of every stable release)"
            return 0
        fi
        if [ "$inst_channel" = "stable" ] && [ "$tgt_channel" = "stable" ] \
            && [ -n "$inst_ref" ] && [ -n "$tgt_ref" ] \
            && version_lt "${tgt_ref#v}" "${inst_ref#v}"; then
            echo "release ${inst_ref} -> ${tgt_ref}"
            return 0
        fi
    fi

    return 1
}

# Whether a component is installed at a version other than its pin. update.sh
# used to reinstall only when the pin itself moved between the old and new
# versions.json, so a box whose install never reached the old pin kept lagging:
# .69 ran OpenClaw 2026.7.1-2 under a 2026.7.35 pin through every update. An
# unknown installed version (empty) is not evidence of drift.
pin_lags() {   # pin_lags <pinned> <installed>
    [[ -n "$1" && -n "$2" && "$1" != "$2" ]]
}

# What a llama.cpp source build records as its version: the recipe's git_ref,
# then "+p" and a hash of the patches it applies on top, if any. Editing or
# adding a patch then rebuilds the same way moving the pin does. Prints nothing
# when the platform has no source recipe with a git_ref; fails when a listed
# patch is missing. Patch paths are relative to the directory above config/.
llama_source_build_id() {   # llama_source_build_id <versions.json> <platform_tag>
    local versions_file="$1" tag="$2" root ref p
    local -a patches=()
    ref=$(jq -r --arg t "$tag" '.llama_cpp.source_build[$t].git_ref // empty' "$versions_file" 2>/dev/null) || return 1
    [[ -n "$ref" ]] || return 0
    root="$(dirname "$versions_file")/.."
    while IFS= read -r p; do
        [[ -n "$p" ]] && patches+=("$p")
    done < <(jq -r --arg t "$tag" '.llama_cpp.source_build[$t].patches // [] | .[]' "$versions_file")
    if (( ${#patches[@]} == 0 )); then
        echo "$ref"
        return 0
    fi
    for p in "${patches[@]}"; do
        [[ -f "$root/$p" ]] || { echo "llama.cpp patch not found: $p" >&2; return 1; }
    done
    echo "${ref}+p$(for p in "${patches[@]}"; do cat "$root/$p"; done | sha256sum | cut -c1-12)"
}

# The installed OpenClaw version: the install record, else the CLI's own report
# ("OpenClaw 2026.8.33 (f773aa0)"). Empty when neither knows.
installed_openclaw_version() {   # installed_openclaw_version <installed_versions.json>
    local v=""
    if [[ -f "$1" ]]; then
        v=$(jq -r '.openclaw.version // empty' "$1" 2>/dev/null || true)
    fi
    if [[ -z "$v" ]] && command -v openclaw >/dev/null 2>&1; then
        v=$(openclaw --version 2>/dev/null | awk 'NR == 1 {print $2}' || true)
    fi
    echo "$v"
}

# needrestart restarts every service that maps an upgraded library, and
# unattended-upgrades (enabled by update.sh) runs it after each nightly
# upgrade. For a job unit a restart kills the job and starts it over: on .69
# an openssl upgrade landed mid-update, killed the llama.cpp build, left
# llama-server stopped, and the restarted update failed its first download.
# Daemons are still restarted onto the patched libraries.
NEEDRESTART_GUARD="${NEEDRESTART_GUARD:-/etc/needrestart/conf.d/homebrain.conf}"
install_needrestart_guard() {
    [[ -d "$(dirname "$NEEDRESTART_GUARD")" ]] || return 0
    cat > "$NEEDRESTART_GUARD" <<'EOF'
# Managed by HomeBrain (scripts/common.sh:install_needrestart_guard).
# Never restart a HomeBrain job mid-run: a restart kills it and starts it over.
$nrconf{override_rc}{qr(^homebrain-(update|ai-setup|backup|offsite|picture|video|gpu-recover|gpu-wedged|gpu-keepalive|gpu-aspm)\.service$)} = 0;
EOF
}

# --- Platform Detection ---
# One probe, one record. Everything that varies by hardware keys off this: which
# llama.cpp binary we install, the flag profile we run it with, how we read GPU
# telemetry, and which host hardening we apply. Previously each of those made its
# own guess from `uname -m`, and bash and app.py disagreed about what a GPU is.
#
#   HB_ARCH         x86_64 | aarch64 | ...
#   HB_GPU_DRIVER   amdgpu | nvidia | i915 | xe | none
#   HB_GPU_BACKEND  vulkan | cuda | sycl | none
#   HB_GPU_MEMORY   discrete | unified | none   (how memory is reported; a large xe BAR is discrete)
#   HB_GPU_BAR_BYTES  largest prefetchable BAR, bytes. 0 when the device has no resource file.
#   HB_PLATFORM_TAG "${HB_ARCH}-${HB_GPU_BACKEND}", the key used in config files
#   HAS_GPU         derived: driver != none. Unchanged meaning, unchanged callers.
#
# HB_SYSFS_ROOT prefixes every sysfs read so the fixture tests can point this at
# a fake tree — the only way any of this is verifiable without owning the hardware.
# Largest prefetchable memory BAR in a PCI `resource` file, in bytes.
# Echoes 0 when the file is missing or has no such region. 0x200 is
# IORESOURCE_MEM and 0x2000 is IORESOURCE_PREFETCH.
_largest_prefetch_bar_bytes() {
    local res="$1" start end flags best=0 size
    [[ -n "$res" && -r "$res" ]] || { echo 0; return 0; }
    while read -r start end flags _; do
        [[ -n "${start:-}" && "$start" != 0x0000000000000000 ]] || continue
        flags=$((flags))
        if (( (flags & 512) == 0 || (flags & 8192) == 0 )); then
            continue
        fi
        start=$((start))
        end=$((end))
        size=$((end - start + 1))
        if (( size > best )); then
            best=$size
        fi
    done < "$res"
    echo "$best"
}

detect_platform() {
  local sysfs="${HB_SYSFS_ROOT:-}"
  HB_ARCH="$(uname -m)"
  HB_GPU_DRIVER="none"
  HB_GPU_BAR_BYTES=0

  # Driver identity comes from the render node's bound driver, not from the
  # architecture. Display-only engines (RPi VideoCore vc4/v3d) expose a render
  # node too, so only compute-capable drivers count.
  local link drv found="" devdir bar xe_dev="" i915_dev=""
  for link in "${sysfs}"/sys/class/drm/renderD*/device/driver; do
    [[ -L "$link" ]] || continue
    # sysfs always makes this a symlink into .../bus/pci/drivers/<name>; plain
    # readlink (no -f) keeps the fixture tests portable to a macOS dev box.
    drv="$(basename "$(readlink "$link")")"
    case "$drv" in
      amdgpu|nvidia|i915|xe) found+=" ${drv} " ;;
      *) continue ;;
    esac
    # Two nodes can share a driver. Keep the one with the larger VRAM window.
    devdir="$(dirname "$link")"
    bar="$(_largest_prefetch_bar_bytes "$devdir/resource")"
    case "$drv" in
      xe)
        if [[ -z "$xe_dev" ]] || [[ "$bar" -gt "$(_largest_prefetch_bar_bytes "$xe_dev/resource")" ]]; then
          xe_dev="$devdir"
        fi
        ;;
      i915)
        if [[ -z "$i915_dev" ]] || [[ "$bar" -gt "$(_largest_prefetch_bar_bytes "$i915_dev/resource")" ]]; then
          i915_dev="$devdir"
        fi
        ;;
    esac
  done

  # Prefer a discrete card over an integrated one. On a hybrid box the iGPU
  # usually takes renderD128 and would win a first-match scan, but it is not the
  # card we want to size the model for or install a backend against.
  for drv in nvidia amdgpu xe i915; do
    if [[ "$found" == *" ${drv} "* ]]; then HB_GPU_DRIVER="$drv"; break; fi
  done

  # Fallback: a GPU that is present on the bus but whose driver failed to probe
  # has no render node. This is not hypothetical — the Navi 44 VCN ring-test bug
  # takes amdgpu down exactly that way, and the modprobe workaround that fixes it
  # is applied under HAS_GPU. Matching on vendor keeps that recovery path alive.
  # Deliberately narrower than a bare VGA-class match: a display chip from any
  # other vendor must not flip an RPi-class board into the AI stack.
  if [[ "$HB_GPU_DRIVER" == "none" ]] && command -v lspci &>/dev/null; then
    local pci
    pci="$(lspci 2>/dev/null | grep -iE "VGA|3D controller|Display controller" || true)"
    case "$pci" in
      *NVIDIA*)           HB_GPU_DRIVER="nvidia" ;;
      *AMD*|*ATI*|*Radeon*) HB_GPU_DRIVER="amdgpu" ;;
      *Intel*)            HB_GPU_DRIVER="i915" ;;
    esac
  fi

  case "$HB_GPU_DRIVER" in
    amdgpu)   HB_GPU_BACKEND="vulkan"; HB_GPU_MEMORY="discrete" ;;
    # Grace-class parts (DGX Spark, Jetson) share one LPDDR pool with the CPU;
    # aarch64 is the practical proxy for that. x86 NVIDIA is discrete VRAM.
    # This only decides how memory is *labelled* — nothing else depends on it.
    nvidia)   HB_GPU_BACKEND="cuda"
              if [[ "$HB_ARCH" == "aarch64" ]]; then
                  HB_GPU_MEMORY="unified"
              else
                  HB_GPU_MEMORY="discrete"
              fi ;;
    i915|xe)
      # An iGPU shares system RAM and exposes a small BAR. A discrete Arc opens
      # a multi-gigabyte prefetchable BAR once Resizable BAR is on. No resource
      # file keeps the unified answer, so a fixture that only names the driver
      # does not change meaning.
      case "$HB_GPU_DRIVER" in
        xe)  devdir="$xe_dev" ;;
        i915) devdir="$i915_dev" ;;
      esac
      HB_GPU_BAR_BYTES="$(_largest_prefetch_bar_bytes "${devdir:-}/resource")"
      if [[ "${HB_GPU_BAR_BYTES:-0}" -ge 4294967296 ]]; then
        HB_GPU_MEMORY="discrete"
      else
        HB_GPU_MEMORY="unified"
      fi
      # Discrete Arc. SYCL was about 2× Vulkan on the Pro B60 (docs/BENCHMARKS.md,
      # 2026-09-26). Integrated xe/i915 was not measured and stays on Vulkan.
      if [[ "$HB_GPU_DRIVER" == "xe" && "$HB_GPU_MEMORY" == "discrete" ]]; then
        HB_GPU_BACKEND="sycl"
      else
        HB_GPU_BACKEND="vulkan"
      fi
      ;;
    *)        HB_GPU_BACKEND="none";   HB_GPU_MEMORY="none"; HB_GPU_BAR_BYTES=0 ;;
  esac

  HB_PLATFORM_TAG="${HB_ARCH}-${HB_GPU_BACKEND}"
  if [[ "$HB_GPU_DRIVER" == "none" ]]; then HAS_GPU=false; else HAS_GPU=true; fi
  export HB_ARCH HB_GPU_DRIVER HB_GPU_BACKEND HB_GPU_MEMORY HB_GPU_BAR_BYTES HB_PLATFORM_TAG HAS_GPU
}
detect_platform

# Back-compat alias. Callers that only want the boolean keep working.
detect_gpu() { detect_platform; }

# AMD, and a discrete Arc Pro (xe with a prefetchable BAR of at least 4 GiB).
# Integrated Intel, NVIDIA, and a box with no compute GPU stay on the dashboard
# Install button — HAS_GPU is a wider set than the stacks we have measured.
# Raspberry Pi VideoCore (vc4/v3d) is not in that set: it exposes a render node
# and still resolves to driver none, so a Pi never starts this install.
ai_auto_install_eligible() {
    case "${HB_GPU_DRIVER:-none}" in
        amdgpu) return 0 ;;
        xe) [[ "${HB_GPU_MEMORY:-none}" == "discrete" ]] ;;
        *) return 1 ;;
    esac
}

# Both halves present. A stopped unit still counts: an owner who shut the
# stack down must not have the next update start it again.
ai_stack_installed() {
    command -v openclaw >/dev/null 2>&1 \
        && [[ -f /etc/systemd/system/llama-server.service ]]
}

# Write the record where app.py can read it without re-implementing the probe.
# Called from provision.sh and on manager start; regenerating at boot is enough,
# since the only thing that changes this is a driver that stopped loading.
emit_platform_json() {
    detect_platform
    local dest="${1:-${INSTALL_DIR}/.platform.json}"
    local json
    printf -v json '{"arch":"%s","gpu_driver":"%s","gpu_backend":"%s","gpu_memory":"%s","platform_tag":"%s","has_gpu":%s}\n' \
        "$HB_ARCH" "$HB_GPU_DRIVER" "$HB_GPU_BACKEND" "$HB_GPU_MEMORY" "$HB_PLATFORM_TAG" "$HAS_GPU"
    if [[ "$dest" == "-" ]]; then
        printf '%s' "$json"
        return 0
    fi
    printf '%s' "$json" > "$dest" 2>/dev/null || { log_warn "Could not write platform record to $dest"; return 1; }
    chmod 644 "$dest" 2>/dev/null || true
}

# Unattended first install of llama-server + whisper + OpenClaw.
# Writes ${INSTALL_DIR}/.ai_setup_state (running | failed; removed on success)
# and detaches via systemd so a SYCL build and model download outlive deploy
# and update. No-op unless ai_auto_install_eligible, unless the owner set
# ENABLE_OPENCLAW=false, and unless the stack is already installed or the
# transient unit is already in flight.
start_ai_auto_setup() {
    if ! ai_auto_install_eligible; then
        log_info "No first-class GPU (${HB_GPU_DRIVER:-none}/${HB_GPU_MEMORY:-none}) — AI stack not auto-installed."
        return 0
    fi
    if [[ "${ENABLE_OPENCLAW:-true}" == "false" ]]; then
        log_info "AI stack auto-setup is off (ENABLE_OPENCLAW=false)."
        return 0
    fi
    if ai_stack_installed; then
        log_info "AI stack already installed — skipping auto-setup."
        return 0
    fi
    local unit_state
    unit_state=$(systemctl is-active homebrain-ai-setup 2>/dev/null || true)
    if [[ "$unit_state" == "active" || "$unit_state" == "activating" ]]; then
        log_info "AI stack auto-setup already running."
        return 0
    fi

    # Platform default only when the owner has not chosen a model. An existing
    # AI_MODEL_ID is left alone; setup_llama_server moves retired models to the
    # platform default.
    if [[ -z "${AI_MODEL_ID:-}" ]]; then
        local models_file="$INSTALL_DIR/config/platform_models.json"
        if [[ -f "$models_file" ]] && command -v jq >/dev/null 2>&1; then
            local default_model
            default_model=$(jq -r --arg dtag "${HB_PLATFORM_TAG:-}-${HB_GPU_DRIVER:-none}" --arg tag "${HB_PLATFORM_TAG:-}" \
                '.platform_defaults[$dtag] // .platform_defaults[$tag] // (.models[] | select(.default == true) | .id) // empty' \
                "$models_file" | head -1)
            if [[ -n "$default_model" ]]; then
                log_info "Auto-selecting default model: $default_model"
                local m_file m_url m_min key val
                m_file=$(jq -r --arg id "$default_model" '.models[] | select(.id == $id) | .filename' "$models_file")
                m_url=$(jq -r --arg id "$default_model" '.models[] | select(.id == $id) | .url' "$models_file")
                m_min=$(jq -r --arg id "$default_model" '.models[] | select(.id == $id) | .min_size_bytes' "$models_file")
                for kv in "AI_MODEL_ID=$default_model" "AI_MODEL_FILENAME=$m_file" "AI_MODEL_URL=$m_url" \
                          "AI_MODEL_MIN_SIZE=$m_min"; do
                    key="${kv%%=*}" val="${kv#*=}"
                    if grep -q "^${key}=" "$ENV_FILE" 2>/dev/null; then
                        sed -i "s|^${key}=.*|${key}='${val}'|" "$ENV_FILE"
                    else
                        echo "${key}='${val}'" >> "$ENV_FILE"
                    fi
                done
            fi
        fi
    fi

    local state="${INSTALL_DIR}/.ai_setup_state"
    if ! printf 'running\n' > "$state"; then
        log_warn "Could not record AI setup state at ${state}."
        return 0
    fi
    local runner
    runner=$(mktemp /tmp/homebrain-ai-setup.XXXXXX)
    cat > "$runner" <<'EOF'
set -uo pipefail
state="${INSTALL_DIR}/.ai_setup_state"
log="${LOG_DIR}/main_setup.log"
printf 'running\n' > "$state"
if bash "${INSTALL_DIR}/scripts/utilities.sh" setup_ai >> "$log" 2>&1; then
    rm -f "$state"
else
    printf 'failed\n' > "$state"
fi
rm -f "$0"
EOF
    chmod 700 "$runner"
    # Type=simple: the process lifetime is the unit lifetime, so a oneAPI
    # unpack plus a llama.cpp build is not cut off by DefaultTimeoutStartSec.
    # --collect drops the transient unit when it exits; the state file is what
    # the dashboard reads after that.
    systemctl reset-failed homebrain-ai-setup 2>/dev/null || true
    if ! systemd-run --unit=homebrain-ai-setup --collect \
        --property=Type=simple \
        --property=TimeoutStartSec=infinity \
        --setenv="INSTALL_DIR=${INSTALL_DIR}" \
        --setenv="LOG_DIR=${LOG_DIR}" \
        --working-directory="${INSTALL_DIR}" \
        /bin/bash "$runner"; then
        printf 'failed\n' > "$state"
        rm -f "$runner"
        log_warn "Could not start AI stack auto-setup."
        return 0
    fi
    log_info "AI stack auto-setup started (homebrain-ai-setup)."
}

# --- GPU host hardening ---
# Dispatches on the detected driver. Everything in the amdgpu arm below used to
# run on any box that had a GPU at all, so an NVIDIA target would have had
# amdgpu kernel params written into its GRUB config and its initramfs rebuilt.
# The Vulkan runtime is a property of the backend, the power-management tweaks
# are a property of the driver; they are separated here for that reason.
harden_gpu() {
    # Resolve config/ relative to this file, not to the caller's SCRIPT_DIR —
    # provision.sh re-execs itself and SCRIPT_DIR has bitten us there before.
    local config_dir
    config_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")/../config" 2>/dev/null && pwd)" \
        || config_dir="${INSTALL_DIR}/config"

    if [[ "$HB_GPU_BACKEND" == "vulkan" ]]; then
        log_info "Installing Vulkan runtime (backend: vulkan, driver: ${HB_GPU_DRIVER})..."
        apt-get install -y -qq mesa-vulkan-drivers libvulkan1 vulkan-tools 2>/dev/null \
            || log_warn "Vulkan driver install failed. GPU inference may not work."
    fi

    case "$HB_GPU_DRIVER" in
        amdgpu) _harden_gpu_amdgpu "$config_dir" ;;
        nvidia) _harden_gpu_nvidia ;;
        xe)     _harden_gpu_xe ;;
        none)   log_info "No compute GPU detected — skipping GPU hardening." ;;
        *)      log_info "GPU driver '${HB_GPU_DRIVER}' needs no host hardening." ;;
    esac
}

# A discrete Arc with Resizable BAR off still probes, and its VRAM window stays
# 256 MB. Installing the agent on that window looks like success and then
# cannot load a model. An unreadable BAR is left alone.
_harden_gpu_xe() {
    local bar="${HB_GPU_BAR_BYTES:-0}"
    if [[ "$bar" -gt 0 && "$bar" -lt 4294967296 ]]; then
        die "Intel Arc VRAM window is $(( bar / 1048576 )) MB. Enable Above 4G Decoding and Resizable BAR, disable CSM, and reboot before provisioning."
    fi
    log_info "Intel Arc VRAM window: $(( bar / 1073741824 )) GiB. No AMD host hardening applied."
}

_harden_gpu_amdgpu() {
    local config_dir="$1"

    # Prevent AMD GPU runtime power management (keeps model in VRAM while idle)
    # Add amdgpu.runpm=0 and amdgpu.pg_mask=0 to GRUB if not already present
    if ! grep -q "amdgpu.runpm=0" /etc/default/grub 2>/dev/null; then
        sed -i 's/GRUB_CMDLINE_LINUX_DEFAULT="\(.*\)"/GRUB_CMDLINE_LINUX_DEFAULT="\1 amdgpu.runpm=0 amdgpu.pg_mask=0"/' /etc/default/grub
        update-grub 2>/dev/null || true
        log_info "Disabled AMD GPU runtime PM via kernel params (requires reboot to take effect)."
    elif ! grep -q "amdgpu.pg_mask=0" /etc/default/grub 2>/dev/null; then
        sed -i 's/amdgpu.runpm=0/amdgpu.runpm=0 amdgpu.pg_mask=0/' /etc/default/grub
        update-grub 2>/dev/null || true
        log_info "Added amdgpu.pg_mask=0 to kernel params."
    fi

    # Disable GPU runtime PM immediately via sysfs (takes effect now, no reboot needed)
    local ctrl gpu_pm_applied=false
    for ctrl in /sys/class/drm/card*/device/power/control; do
        if [[ -f "$ctrl" ]]; then
            echo "on" > "$ctrl" 2>/dev/null && gpu_pm_applied=true
        fi
    done
    if [[ "$gpu_pm_applied" == "true" ]]; then
        log_info "Disabled AMD GPU runtime power management (VRAM will stay loaded)."
    fi

    # Deploy udev rule for AMD GPU runtime PM (survives hotplug/driver reload)
    cp "${config_dir}/99-amdgpu-runpm.rules" /etc/udev/rules.d/
    udevadm control --reload-rules 2>/dev/null || true
    log_info "Deployed AMD GPU udev rule to /etc/udev/rules.d/"

    # Deploy modprobe config to mask VCN/JPEG IP blocks (Navi 44 init bug — see config file).
    # The driver was probing fine until linux-firmware 20250901 / kernel 6.17 exposed a
    # VCN ring-test timeout that takes the whole probe down. We don't need video decode,
    # so masking those blocks gets gfx + compute back online for llama.cpp.
    cp "${config_dir}/homebrain-amdgpu.conf" /etc/modprobe.d/
    update-initramfs -u 2>/dev/null || true
    log_info "Deployed amdgpu modprobe config (VCN/JPEG masked) to /etc/modprobe.d/"
}

# --- The agent's web browser (camofox) ---
# AI boxes run the agent's browser as a container built on the box from the
# pins in config/versions.json: camofox-browser driving Camoufox, a Firefox
# fork that sites treat as an ordinary browser. It replaced Chrome on the host,
# which ran as homebrain, a docker-group user: a browser exploit there was root.
CAMOFOX_IMAGE="homebrain-camofox"

camofox_installed() {
    docker image inspect "${CAMOFOX_IMAGE}:current" >/dev/null 2>&1
}

# One tag per set of pins and of our own files in the image: a change builds a
# new image, otherwise nothing is built. INSTALL_DIR, not SCRIPT_DIR: update.sh
# re-execs itself from a temp dir that holds only update.sh and common.sh.
camofox_tag() {
    local files
    files="$(cd "${INSTALL_DIR}/config/camofox" && find . -type f | LC_ALL=C sort | xargs cat | sha256sum | cut -c1-8)"
    jq -r --arg files "$files" \
        '.camofox | "\(.browser.version)-\(.camoufox.version)-\(.camoufox.release)-\($files)"' \
        "${INSTALL_DIR}/config/versions.json"
}

# The key the browser container requires on every request. Exported as well:
# load_env already exported the old empty value, and Compose prefers the shell
# environment over --env-file.
ensure_camofox_key() {
    [[ -n "${CAMOFOX_ACCESS_KEY:-}" ]] && return 0
    CAMOFOX_ACCESS_KEY="$(openssl rand -hex 32)"
    update_env_var "CAMOFOX_ACCESS_KEY" "$CAMOFOX_ACCESS_KEY"
    export CAMOFOX_ACCESS_KEY
    log_info "Generated CAMOFOX_ACCESS_KEY."
}

# Build the browser for the current pins if needed, then (re)start it. AI
# boxes only. Returns 1 on failure, and callers carry on: a box whose build
# failed keeps the browser it had.
ensure_camofox() {
    [[ "${HAS_GPU:-false}" == "true" ]] || return 0
    local versions="${INSTALL_DIR}/config/versions.json" arch tag
    case "$(uname -m)" in
        x86_64) arch=x86_64 ;;
        aarch64|arm64) arch=aarch64 ;;
        *) log_warn "No Camoufox build for $(uname -m); the agent has no web browser."; return 1 ;;
    esac
    tag="$(camofox_tag)"
    ensure_camofox_key
    if ! docker image inspect "${CAMOFOX_IMAGE}:${tag}" >/dev/null 2>&1; then
        log_info "Building the agent's web browser (camofox ${tag}), a few minutes..."
        # The Camoufox download is checked against the pinned sha256 inside the
        # build; a mismatch fails it here.
        if ! docker build --quiet \
                --build-arg CAMOFOX_REPO="$(jq -r .camofox.browser.repo "$versions")" \
                --build-arg CAMOFOX_COMMIT="$(jq -r .camofox.browser.commit "$versions")" \
                --build-arg CAMOUFOX_VERSION="$(jq -r .camofox.camoufox.version "$versions")" \
                --build-arg CAMOUFOX_RELEASE="$(jq -r .camofox.camoufox.release "$versions")" \
                --build-arg CAMOUFOX_URL="$(jq -r ".camofox.camoufox.${arch}.url" "$versions")" \
                --build-arg CAMOUFOX_SHA256="$(jq -r ".camofox.camoufox.${arch}.sha256" "$versions")" \
                -t "${CAMOFOX_IMAGE}:${tag}" "${INSTALL_DIR}/config/camofox" >/dev/null; then
            log_warn "Building the agent's web browser failed."
            return 1
        fi
        # The build cache is as large as the image again, and nothing else
        # removes it, so every pin change would leave ~3 GB behind. The box
        # runs the image; the cache only speeds up a rebuild.
        docker builder prune -af >/dev/null 2>&1 || true
    fi
    docker tag "${CAMOFOX_IMAGE}:${tag}" "${CAMOFOX_IMAGE}:current"
    if ! ( cd "${INSTALL_DIR}" && docker compose --env-file "$ENV_FILE" $(get_compose_args) up -d camofox ); then
        log_warn "The agent's web browser did not start."
        return 1
    fi
    local old
    for old in $(docker images "${CAMOFOX_IMAGE}" --format '{{.Tag}}'); do
        [[ "$old" == "current" || "$old" == "$tag" ]] && continue
        docker rmi "${CAMOFOX_IMAGE}:${old}" >/dev/null 2>&1 || true
    done
    log_info "The agent's web browser is running (camofox ${tag})."
    retire_headless_browser
}

# The Bitwarden CLI, with which the agent reads the vault (mcp-vault.py). The
# version in versions.json was tried with the Vaultwarden pinned next to it.
ensure_bw() {
    local versions="${INSTALL_DIR}/config/versions.json" want have
    want="$(jq -r .bitwarden_cli.version "$versions")"
    have="$(jq -r .version "$(npm root -g)/@bitwarden/cli/package.json" 2>/dev/null)"
    [[ "$have" == "$want" ]] && return 0
    if [[ "$(npm view "@bitwarden/cli@${want}" dist.integrity 2>/dev/null)" != "$(jq -r .bitwarden_cli.integrity "$versions")" ]]; then
        log_warn "The Bitwarden CLI ${want} is not the one HomeBrain was tested with."
        return 1
    fi
    npm install -g "@bitwarden/cli@${want}" --ignore-scripts --no-fund --no-audit >/dev/null 2>&1 || return 1
    log_info "Installed the Bitwarden CLI ${want}."
}

# Chrome or Chromium that HomeBrain installed on AI boxes for OpenClaw's own
# browser tool, before the agent's browser moved into a container.
retire_headless_browser() {
    local pkg found=()
    for pkg in google-chrome-stable chromium chromium-browser; do
        dpkg -s "$pkg" >/dev/null 2>&1 && found+=("$pkg")
    done
    [[ ${#found[@]} -gt 0 ]] || return 0
    wait_for_apt_lock
    if apt-get purge -y -qq "${found[@]}" >/dev/null 2>&1; then
        rm -f /etc/apt/sources.list.d/google-chrome.list
        log_info "Removed ${found[*]}: the agent's browser runs in its own container now."
    else
        log_warn "Could not remove ${found[*]}."
    fi
}

_harden_gpu_nvidia() {
    # Nothing invasive: the proprietary driver owns power management, and CUDA
    # needs no equivalent of the runpm/VCN workarounds. Verify and report only.
    if command -v nvidia-smi >/dev/null 2>&1; then
        log_info "NVIDIA GPU: $(nvidia-smi --query-gpu=name,driver_version --format=csv,noheader 2>/dev/null | head -1)"
    else
        log_warn "nvidia-smi not found. Install the NVIDIA driver stack — inference and GPU telemetry both need it."
    fi
    log_info "No host hardening applied for NVIDIA (driver stack owns power management)."
}

# --- User Management ---
# Ensure the homebrain system user exists and is in the required groups.
# Idempotent: a properly-built OS image already has this user, in which case
# this is a no-op. Generic Debian/Ubuntu installs (e.g. plain Raspberry Pi OS)
# do not, so create it here with sudo + a locked password (key-based login only).
ensure_homebrain_user() {
    if ! id -u "${HOMEBRAIN_USER}" >/dev/null 2>&1; then
        log_info "Creating system user '${HOMEBRAIN_USER}'..."
        useradd -m -s /bin/bash "${HOMEBRAIN_USER}"
        # Locked password: SSH key-based access only, but sudo via NOPASSWD is
        # NOT granted here — admin still drives privileged ops.
        passwd -l "${HOMEBRAIN_USER}" >/dev/null 2>&1 || true
        if getent group sudo >/dev/null 2>&1; then
            usermod -aG sudo "${HOMEBRAIN_USER}" 2>/dev/null || true
        fi
        mkdir -p "${HOMEBRAIN_HOME}/.ssh"
        chmod 700 "${HOMEBRAIN_HOME}/.ssh"
        chown -R "${HOMEBRAIN_USER}:${HOMEBRAIN_USER}" "${HOMEBRAIN_HOME}/.ssh"
    fi
    # On modern Ubuntu, useradd -m creates $HOME with mode 0700, which blocks
    # other UIDs (notably www-data UID 33 inside the Nextcloud container) from
    # traversing into bind-mounted subdirs like ${HOME}/nextcloud-data. 0755
    # exposes only directory traversal; .ssh stays 0700 by its own perms.
    chmod 0755 "${HOMEBRAIN_HOME}" 2>/dev/null || true
    for grp in docker render video; do
        if getent group "$grp" >/dev/null 2>&1; then
            usermod -aG "$grp" "${HOMEBRAIN_USER}" 2>/dev/null || true
        fi
    done
    ensure_homebrain_sudo
    ensure_mcp_audit_logs
}

# Passwordless sudo for the homebrain user.
#
# This looks like a widening and is not one. homebrain is in the `docker` group
# (above), and any docker group member can `docker run -v /:/host` — root, by a
# longer route. The account had a locked password and no sudoers rule, so the
# agent that HomeBrain's "you never need a shell" promise depends on could not
# run a privileged command at all, while still being one container away from
# root. That gap bought no safety and pushed the agent toward the escape hatch.
#
# Make it explicit instead. The real boundary is the Telegram allowFrom pairing
# and the loopback-bound gateway — see docs/plans/INBOUND_AGENT_CONTENT.md.
ensure_homebrain_sudo() {
    local dest="/etc/sudoers.d/homebrain"
    local tmp
    tmp="$(mktemp)" || return 0
    printf '%s ALL=(ALL) NOPASSWD:ALL\n' "${HOMEBRAIN_USER}" > "$tmp"
    # Never install an unvalidated sudoers fragment: a malformed file in
    # /etc/sudoers.d can lock every user out of sudo on the whole box.
    if visudo -c -f "$tmp" >/dev/null 2>&1; then
        install -m 0440 -o root -g root "$tmp" "$dest"
        log_info "Passwordless sudo enabled for ${HOMEBRAIN_USER}."
    else
        log_warn "Generated sudoers fragment failed validation — not installed."
    fi
    rm -f "$tmp"
}

# .env holds MASTER_PASSWORD, every service credential, the vault admin token
# and the off-site password. It must be root-only.
#
# On .58 it was found homebrain:homebrain 0600 — owned by the very account the
# agent runs as, so reading the master password needed nothing more than `cat`.
# No code path in the tree explains that, so assert the state rather than hunt
# the cause. This does not contain a root-equivalent agent; it restores the
# intended asymmetry and still stops a container escape landing as www-data.
harden_env_file() {
    [[ -f "$ENV_FILE" ]] || return 0
    chown root:root "$ENV_FILE" 2>/dev/null || true
    chmod 600 "$ENV_FILE" 2>/dev/null || true
}

# The MCP servers run as the agent user and append their audit trail here.
# /var/log/homebrain is root:root 0755, so without this every audit write fails
# — silently, because mcp_common.audit() swallows the error after also writing
# to stderr. The effect was that `vault.reveal`, the most sensitive call in the
# system and one INTEGRATIONS_PLAN describes as "every call audited", left
# nothing on disk.
#
# Pre-create the files owned by the agent rather than opening up the directory:
# appending needs write on the *file*, while unlinking or replacing it needs
# write on the *directory*. Keeping the directory root-owned means the agent can
# add to its own audit trail but cannot remove it.
#
# Keep the list in step with AUDIT_SERVERS in src/app.py: a server missing here
# has every audit write fail, and the Logs tab shows it as quiet.
ensure_mcp_audit_logs() {
    local server f
    mkdir -p "$LOG_DIR" 2>/dev/null || return 0
    for server in vault nextcloud homeassistant homebrain email browser; do
        f="${LOG_DIR}/mcp-${server}-audit.log"
        [[ -e "$f" ]] || : > "$f" 2>/dev/null || continue
        chown "${HOMEBRAIN_USER}:${HOMEBRAIN_USER}" "$f" 2>/dev/null || true
        chmod 640 "$f" 2>/dev/null || true
    done
}

# --- Environment Loading ---
# Export KEY=VALUE lines from a dotenv file without bash expansion.
# `source` under `set -u` dies on unquoted PHC hashes (`$argon2id$…`);
# Compose interpolates the same `$` as empty. Writers quote; this reader
# must still tolerate an unquoted write so the dashboard cannot 500 into
# "AI agent not installed".
export_env_file() {
    local file="$1"
    local line key val q enc rest out
    # $'\x27' is a single quote. enc is the four-char sequence '\'' that
    # update_env_var writes for an apostrophe. ${var//pat/repl} treats \
    # as a glob escape on bash 3.2, so this is a literal-prefix loop.
    q=$'\x27'
    enc=$'\x27\\\x27\x27'
    [[ -f "$file" ]] || return 1
    while IFS= read -r line || [[ -n "$line" ]]; do
        line="${line%$'\r'}"
        [[ -z "$line" || "$line" == \#* ]] && continue
        [[ "$line" != *=* ]] && continue
        key="${line%%=*}"
        val="${line#*=}"
        [[ "$key" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] || continue
        case "$val" in
            \'*\')
                val="${val#"$q"}"
                val="${val%"$q"}"
                out=
                while true; do
                    rest="${val#*"${enc}"}"
                    if [[ "$rest" == "$val" ]]; then
                        val="${out}${val}"
                        break
                    fi
                    out="${out}${val%"${enc}${rest}"}${q}"
                    val=$rest
                done
                ;;
            \"*\")
                val="${val#\"}"
                val="${val%\"}"
                ;;
            *)
                # Unquoted: a trailing " # comment" is not part of the value.
                # `source` used to drop it; this loop kept it, so the
                # template's BACKUP_OPENCLAW_WORKSPACE=true  # ... never
                # equalled "true" and every backup silently left the agent
                # workspace out.
                val="${val%%[[:space:]]#*}"
                val="${val%"${val##*[![:space:]]}"}"
                ;;
        esac
        printf -v "$key" '%s' "$val"
        export "$key"
    done < "$file"
}

load_env() {
    if [[ -f "$ENV_FILE" ]]; then
        export_env_file "$ENV_FILE" || die "Environment file ($ENV_FILE) not readable."
    else
        die "Environment file ($ENV_FILE) not found."
    fi
    # HAS_GPU is intentionally not persisted to .env (provision sets it in the
    # running shell only). The .env.template ships an empty HAS_GPU= line, which
    # the load above would happily clobber any detected value with. Re-detect
    # whenever it comes back empty so downstream gates (auto AI setup, backup
    # AI snapshots, llama updates) see the correct value.
    if [[ -z "${HAS_GPU:-}" ]]; then
        detect_gpu
    fi
}

# --- Resilience Helpers ---
check_internet() {
    # Some networks rate-limit ICMP to specific hosts (we've seen 8.8.8.8 silently
    # dropped while 1.1.1.1 succeeds), and root vs unprivileged ping take different
    # socket paths. Try a couple of hosts, then fall back to TCP/HTTPS to GitHub —
    # which is what we'll actually need for downloads anyway.
    ping -c 1 -W 2 1.1.1.1 >/dev/null 2>&1 \
        || ping -c 1 -W 2 8.8.8.8 >/dev/null 2>&1 \
        || curl -sf --max-time 5 -o /dev/null https://github.com
}

wait_for_time_sync() {
    # Robustness: Block setup until system time is valid (Year >= 2023)
    # Critical for SSL certificates, Oauth, and TOTP.
    if [[ $(date +%Y) -lt 2026 ]]; then
        log_info "System time invalid ($(date)). Waiting for NTP sync..."
        # Attempt to force systemd-timesyncd
        systemctl restart systemd-timesyncd || true
        
        local retries=0
        while [[ $(date +%Y) -lt 2026 ]]; do
            sleep 5
            ((retries++))
            if [[ $retries -gt 24 ]]; then log_warn "Time sync timed out. SSL/OAuth may fail."; break; fi
        done
        log_info "Time synchronized: $(date)"
    fi
}


# --- Configuration Helpers ---
update_env_var() {
    local key="$1"
    local value="$2"
    
    if [[ -f "$ENV_FILE" ]]; then
        # If key exists, replace it
        if grep -q "^${key}=" "$ENV_FILE"; then
            # Escape value for sed (basic safety for URLs/domains)
            local safe_val
            safe_val=$(printf '%s\n' "$value" | sed -e 's/[\/&]/\\&/g')
            sed -i "s|^${key}=.*|${key}='${safe_val}'|" "$ENV_FILE"
        else
            # If key missing, append it. Ensure the file ends with a newline
            # first — .env.template ships without a trailing \n on the last
            # entry, and `>>` does not prepend one, which merged consecutive
            # appends onto the previous line (e.g. HA_BASE_URL=VAULT_LAN_IP=…).
            [[ -s "$ENV_FILE" && "$(tail -c1 "$ENV_FILE")" != $'\n' ]] && echo "" >> "$ENV_FILE"
            echo "${key}='${value}'" >> "$ENV_FILE"
        fi
    else
        log_warn ".env file not found, creating new one."
        echo "${key}='${value}'" > "$ENV_FILE"
    fi
    # Every bash write path funnels through here, and the shell ones create the
    # file under the default umask (0644). Re-assert after each write.
    harden_env_file
}

# Read a single value out of .env. Deliberately takes the LAST match: the
# .env.template ships empty placeholders (HOMEBRAIN_SELF_NONCE=, etc.) that the
# dashboard later appends real values for, so a naive first-match grep returns
# the empty one. Surrounding quotes (update_env_var writes them) are stripped.
env_value() {
    local key="$1" v
    [[ -f "$ENV_FILE" ]] || return 0
    v="$(grep -E "^${key}=" "$ENV_FILE" 2>/dev/null | tail -n1)"
    v="${v#*=}"
    v="${v%\"}"; v="${v#\"}"
    v="${v%\'}"; v="${v#\'}"
    printf '%s' "$v"
}

# Re-pad a Fernet key that lost its trailing '='. url-safe base64 of 32 bytes
# is always 44 characters; `IFS='=' read` and some .env parsers eat the pad.
# Idempotent on a correct key. Empty stays empty.
pad_fernet_key() {
    local v="$1"
    [[ -n "$v" ]] || return 0
    local n=$(( ${#v} % 4 ))
    [[ "$n" -eq 0 ]] && { printf '%s' "$v"; return 0; }
    printf '%s' "$v"
    printf '%*s' $((4 - n)) '' | tr ' ' '='
}

# Merge an archive's portable instance secrets (instance_secrets.env, written
# by backup.sh) into .env. Used by restore.sh before any container starts.
#
# Splits each line on the FIRST '=' only. `IFS='=' read -r key value` looks
# equivalent, but it consumes a *trailing* '=' as a field delimiter — and a
# Fernet key is base64 of 32 bytes, so it always ends in exactly one. That cut
# HOMEBRAIN_EMAIL_KEY from 44 characters to 43 on every single restore. Fernet
# then rejects the key outright, which left every stored account token
# undecryptable: the block that exists to carry the key across a restore was
# destroying it instead. See scripts/tests/test_instance_secrets.sh.
merge_instance_secrets() {
    local src="$1" line key value
    [[ -f "$src" ]] || return 0
    while read -r line || [[ -n "$line" ]]; do
        [[ -z "$line" || "$line" == \#* || "$line" != *=* ]] && continue
        key="${line%%=*}"
        value="${line#*=}"
        [[ -n "$key" ]] || continue
        # Strip any surrounding quotes the value picked up on the way out.
        value="${value%\"}"; value="${value#\"}"
        value="${value%\'}"; value="${value#\'}"
        # A Fernet key is url-safe base64 of 32 bytes and always ends in '='.
        # Older restores ate that padding; an archive taken from such a box
        # still carries 43 characters. Re-pad on import so .env on disk is
        # usable without waiting for the manager to notice.
        if [[ "$key" == "HOMEBRAIN_EMAIL_KEY" ]]; then
            value="$(pad_fernet_key "$value")"
        fi
        update_env_var "$key" "$value"
        log_info "  imported ${key}"
    done < "$src"
}

# --- Self-MCP bearer token -------------------------------------------------
# The homebrain-self MCP server authenticates to the dashboard with a bearer
# token derived from the master password:
#
#     token = HMAC-SHA256(key=HOMEBRAIN_SELF_NONCE, msg=MASTER_PASSWORD)
#
# The dashboard recomputes it from .env on every request (src/integrations.py:
# _self_token) while the MCP server reads a cached copy from
# ~/.openclaw/homebrain.token. Any path that changes MASTER_PASSWORD or
# HOMEBRAIN_SELF_NONCE must refresh that file or every homebrain-self__* tool
# call starts 401ing — silently, because nothing else reads it.

# Pure derivation, kept separate so the unit test can pin it against the
# Python implementation without touching the filesystem.
derive_self_token() {
    local nonce="$1" password="$2"
    [[ -n "$nonce" && -n "$password" ]] || return 1
    printf '%s' "$password" \
        | openssl dgst -sha256 -hmac "$nonce" -r 2>/dev/null \
        | cut -d' ' -f1
}

# Re-derive ~/.openclaw/homebrain.token in place. Optional $1 overrides the
# password to derive from — the rotation script needs this because it calls us
# with the NEW password, which .env may not carry yet. Best-effort by design:
# a box with no OpenClaw has no self-MCP, and a failure here must never strand
# a rotation or a restore.
refresh_self_token() {
    local new_pass="${1:-}"
    local tok_dir="${HOMEBRAIN_HOME}/.openclaw"
    local tok_file="${SELF_TOKEN_FILE:-${tok_dir}/homebrain.token}"
    [[ -d "$tok_dir" ]] || return 0   # no OpenClaw on this box — nothing to do

    local mp nonce tok
    mp="${new_pass:-$(env_value MASTER_PASSWORD)}"
    nonce="$(env_value HOMEBRAIN_SELF_NONCE)"
    if [[ -z "$mp" || -z "$nonce" ]]; then
        log_warn "Self-MCP token not re-derived: MASTER_PASSWORD or HOMEBRAIN_SELF_NONCE missing."
        return 1
    fi
    if ! tok="$(derive_self_token "$nonce" "$mp")" || [[ -z "$tok" ]]; then
        log_warn "Self-MCP token derivation failed (openssl missing?) — agent self-tools may 401."
        return 1
    fi

    # Subshell so the restrictive umask cannot leak into the caller's shell.
    if ! ( umask 077; printf '%s\n' "$tok" > "$tok_file" ); then
        log_warn "Could not write ${tok_file} — agent self-tools may 401."
        return 1
    fi
    chmod 600 "$tok_file" 2>/dev/null || true
    chown "${HOMEBRAIN_USER}:${HOMEBRAIN_USER}" "$tok_file" 2>/dev/null || true
    log_info "Self-MCP bearer token re-derived."
}

# The Arc's idle power and its wedge fast path. Both are no-ops on a box
# without an Arc on xe, so they go everywhere: gpu_aspm.sh finds nothing to
# do, and the udev rule never sees a WEDGED event. Restart, not start, so an
# update runs a changed gpu_aspm.sh without a reboot.
install_gpu_power_units() {
    local rule=/etc/udev/rules.d/99-homebrain-gpu-wedged.rules
    local src="${INSTALL_DIR}/config/99-homebrain-gpu-wedged.rules"
    if [[ -f "$src" ]] && ! cmp -s "$src" "$rule"; then
        cp "$src" "$rule" && chmod 644 "$rule"
        udevadm control --reload-rules 2>/dev/null || true
    fi
    systemctl enable homebrain-gpu-aspm.service 2>/dev/null || true
    systemctl restart homebrain-gpu-aspm.service 2>/dev/null \
        || log_warn "Could not set the GPU's PCIe power saving."
}

# --- Docker Helpers ---
# Helper to get all active compose files
# Home Assistant's serial stick (Zigbee, Z-Wave), as the compose override. Not
# `devices:`: Docker refuses to start a container when a device listed there is
# missing, so an unplugged stick kept Home Assistant down and failed every
# update. A device node plus a cgroup rule gives the same access to that one
# port; while the stick is out, opening it fails and Home Assistant retries.
write_stick_override() {
    local dev="$1" num
    case "$dev" in
        /dev/ttyUSB0) num="188 0" ;;
        /dev/ttyACM0) num="166 0" ;;
        /dev/ttyAMA0) num="204 64" ;;
        *) return 1 ;;
    esac
    cat > "$OVERRIDE_FILE" <<EOF
services:
  homeassistant:
    device_cgroup_rules:
      - "c ${num/ /:} rw"
    entrypoint: ["/bin/sh", "-c", "[ -e $dev ] || mknod -m 660 $dev c $num; exec /init"]
EOF
}

# Boxes set up before that carry the `devices:` form. Only a file that is
# exactly what HomeBrain wrote: an owner may have added to theirs.
migrate_stick_override() {
    local dev
    for dev in /dev/ttyUSB0 /dev/ttyACM0 /dev/ttyAMA0; do
        if [[ "$(cat "$OVERRIDE_FILE" 2>/dev/null)" == $'services:\n  homeassistant:\n    devices:\n      - '"$dev:$dev" ]]; then
            write_stick_override "$dev"
            log_info "Home Assistant no longer needs $dev plugged in to start."
        fi
    done
}

get_compose_args() {
    local args="-f $COMPOSE_FILE"
    if [[ -f "$OVERRIDE_FILE" ]]; then
        args="$args -f $OVERRIDE_FILE"
    fi
    # The agent's browser is part of this box once its image exists. Here
    # rather than with the runtime profiles: every compose call goes through
    # this, so no `up --remove-orphans` path can stop it.
    if camofox_installed; then
        args="$args --profile camofox"
    fi
    echo "$args"
}

# Every image bump leaves the old tag on disk, and nothing removed them: a
# box had 10.8 GB of superseded Nextcloud, Home Assistant, MariaDB, Redis,
# Caddy and Vaultwarden images after a few releases. Remove an image only if
# its repository is one the compose file uses (any profile), its tag is not
# the one the compose file names, and no container, running or stopped, uses
# it. Images HomeBrain did not pull, such as a test container's, stay. The
# camofox repository keeps its own tags (ensure_camofox): its versioned tag
# is what tells an update the browser needs no rebuild. The tunnel clients'
# repositories are named here because the compose file stopped naming them
# when the tunnels were removed, so every tag of theirs is superseded.
prune_superseded_images() {
    local wanted ref id
    wanted="$(cd "${INSTALL_DIR}" && docker compose --env-file "$ENV_FILE" $(get_compose_args) \
        --profile '*' config --images 2>/dev/null)" || return 0
    [[ -n "$wanted" ]] || return 0
    local -A keep=() repos=() used=()
    while read -r ref; do
        [[ -n "$ref" ]] || continue
        keep["$ref"]=1
        repos["${ref%:*}"]=1
    done <<<"$wanted"
    unset 'repos[${CAMOFOX_IMAGE}]'
    repos[fosrl/newt]=1
    repos[cloudflare/cloudflared]=1
    while read -r id; do
        if [[ -n "$id" ]]; then used["$id"]=1; fi
    done < <(docker ps -aq --no-trunc | xargs -r docker inspect --format '{{.Image}}' 2>/dev/null)
    while read -r ref id; do
        [[ "$ref" == *"<none>"* ]] && continue
        [[ -n "${repos[${ref%:*}]:-}" && -z "${keep[$ref]:-}" && -z "${used[$id]:-}" ]] || continue
        if docker rmi "$ref" >/dev/null 2>&1; then
            log_info "Removed superseded image ${ref}."
        fi
    done < <(docker images --no-trunc --format '{{.Repository}}:{{.Tag}} {{.ID}}')
    # Untagged leftovers. Never one a container still uses.
    docker image prune -f >/dev/null 2>&1 || true
}

# Clear every trace of a partial first install — named volumes AND host bind
# mounts, together. Called by deploy.sh only when .setup_complete is absent.
#
# Both halves of Nextcloud's state must go together, or neither. config.php
# lives in the nextcloud_html VOLUME; user files live in the BIND MOUNT.
# Clearing only the bind mount — as deploy.sh used to — leaves a Nextcloud that
# still believes it is installed but whose data directory is empty. Every
# request then 503s with "Your data directory is invalid", and re-running
# deploy cannot repair it, because the next run wipes the directory again.
#
# That state is reachable on any box where the FIRST deploy installs Nextcloud
# and then fails for any reason — a slow machine missing the wait_for_healthy
# budget is enough — because .setup_complete is only written once deploy
# succeeds. Reproduced on an RPi4, where one health-check timeout turned every
# subsequent retry into a permanent 503.
#
# `down -v` rather than dropping just the html volume: Nextcloud's schema lives
# in the db volume, so re-installing against a surviving database fails on
# tables that already exist. Safe because deploy.sh is only ever invoked by the
# setup wizard and writes .setup_complete itself on success — no marker means
# no deploy has ever completed, so there is no claimed user data to lose.
#
# All but Caddy, which holds no user data. The wizard's browser is connected
# through it, and trusts the certificate authority kept in its volume.
clear_partial_install() {
    local nc_data_dir="${NEXTCLOUD_DATA_DIR:-/home/homebrain/nextcloud-data}"
    local vault_data_dir="${VAULT_DATA_DIR:-/home/homebrain/vault-data}"
    local d services

    log_info "Fresh install: clearing any partial state from an earlier attempt"
    # shellcheck disable=SC2046  # get_compose_args is intentionally word-split
    services=$(docker compose --env-file "$ENV_FILE" $(get_compose_args) config --services 2>/dev/null \
        | grep -vx caddy) || true
    # shellcheck disable=SC2046,SC2086
    docker compose --env-file "$ENV_FILE" $(get_compose_args) down -v --remove-orphans $services \
        >/dev/null 2>&1 || true

    for d in "$nc_data_dir" "$vault_data_dir"; do
        [[ -d "$d" ]] || continue
        [[ -n "$(ls -A "$d" 2>/dev/null)" ]] || continue
        log_info "Fresh install: clearing stale bind-mount data at $d"
        # Contents, not the directory itself. Removing a bind-mount source out
        # from under a running container severs the mount: the container keeps
        # the deleted inode and never sees the recreated directory, so no
        # host-side repair is visible until it is force-recreated. Keeping the
        # directory also preserves the ownership Nextcloud requires (33:33).
        # -mindepth 1 so dotfiles go too — .ncdata is the file whose absence
        # produces "Your data directory is invalid".
        find "$d" -mindepth 1 -delete 2>/dev/null || true
    done
}

# Hand the generated credentials over to the wizard, atomically.
#
# The wizard treats install_creds.json as "this box is ready, and the owner may
# now read their master password". deploy.sh used to promote it the moment IT
# finished — but on the restore path deploy.sh is only the first half, so the
# owner was handed credentials and a "Restore complete" screen while restore.sh
# was still writing their data.
#
# Promotion is therefore no longer deploy's to do unconditionally: on a restore
# it belongs to the end of the whole chain. One implementation, two callers.
promote_install_creds() {
    if [[ -f "$INSTALL_DIR/.install_creds_staging" ]]; then
        mv "$INSTALL_DIR/.install_creds_staging" "$INSTALL_DIR/install_creds.json"
    fi
    if [[ -f "$INSTALL_DIR/install_creds.json" ]]; then
        # Ensure ownership is root:root so the service can read it
        chown root:root "$INSTALL_DIR/install_creds.json"
        chmod 600 "$INSTALL_DIR/install_creds.json"
    fi
}

get_nc_cid() {
    docker compose $(get_compose_args) ps -a -q nextcloud 2>/dev/null || true
}

get_ha_cid() {
    docker compose $(get_compose_args) ps -a -q homeassistant 2>/dev/null || true
}

get_nc_db_cid() {
    docker compose $(get_compose_args) ps -a -q db 2>/dev/null || true
}

get_vault_cid() {
    docker compose $(get_compose_args) ps -a -q vaultwarden 2>/dev/null || true
}

is_stack_running() {
    local nc_cid=$(get_nc_cid)
    local ha_cid=$(get_ha_cid)
    # Returns true only if both Nextcloud and Home Assistant container IDs are found and are running
    [[ -n "$nc_cid" ]] && [[ $(docker inspect -f '{{.State.Running}}' "$nc_cid" 2>/dev/null) == "true" ]] && \
    [[ -n "$ha_cid" ]] && [[ $(docker inspect -f '{{.State.Running}}' "$ha_cid" 2>/dev/null) == "true" ]]
}

# SearXNG refuses to start with its default secret. Generate one per box.
# Exported as well: load_env already exported the old empty value, and
# Compose prefers the shell environment over --env-file.
ensure_searxng_secret() {
    [[ -n "${SEARXNG_SECRET:-}" ]] && return 0
    SEARXNG_SECRET="$(openssl rand -hex 32)"
    update_env_var "SEARXNG_SECRET" "$SEARXNG_SECRET"
    export SEARXNG_SECRET
    log_info "Generated SEARXNG_SECRET."
}

# Optional compose profiles whose containers are already running.
# `compose up --remove-orphans` without these stops those containers
# (proton-bridge is the one that bit).
get_runtime_profiles() {
    if docker ps --format '{{.Names}}' 2>/dev/null | grep -q 'proton-bridge'; then
        echo "--profile proton-bridge"
    fi
}

# Caddy (LAN HTTPS edge) now always runs — no profile gate.
# Kept as a stub so deploy.sh doesn't break.
get_vault_profiles() {
    echo ""
}

# Returns 0 (true) when running in local/LAN-only mode: no name on the
# owner's private network (MESH_DOMAIN, src/mesh.py), or remote access
# explicitly turned off.
is_local_mode() {
    [[ -z "${MESH_DOMAIN:-}" ]] && return 0
    [[ "${DEPLOYMENT_MODE:-remote}" == "local" ]] && return 0
    return 1
}

# Pangolin and Cloudflare tunnels were removed: remote access is the owner's
# private network (src/mesh.py). Drop what a box still holds of them: the keys
# in .env, and the tunnel pair and the retired registrar's secret in
# factory_config.txt, which only provision.sh rewrites. Their images go with
# prune_superseded_images. Idempotent; update.sh runs it.
retire_tunnel() {
    local factory="${INSTALL_DIR}/factory_config.txt"
    [[ -d /boot/firmware ]] && factory=/boot/firmware/factory_config.txt
    if [[ -f "$ENV_FILE" ]]; then
        sed -i -E '/^(PANGOLIN_ENDPOINT|PANGOLIN_DOMAIN|NEWT_ID|NEWT_SECRET|CF_TUNNEL_ID|CF_TOKEN_NC|CF_TOKEN_HA)=/d' "$ENV_FILE"
        harden_env_file
    fi
    if [[ -f "$factory" ]]; then
        sed -i -E '/^(NEWT|PANGOLIN|REGISTRAR)_[A-Z_]*=/d' "$factory"
    fi
}

wait_for_healthy() {
    local service_name="$1"
    local timeout_seconds="$2"
    local container_id

    log_info "Waiting for $service_name to become healthy..."
    
    # Retry finding container ID
    local retries=10
    while [[ $retries -gt 0 ]]; do
        container_id=$(docker compose $(get_compose_args) ps -q "$service_name" 2>/dev/null)
        if [[ -n "$container_id" ]]; then break; fi
        sleep 2
        ((retries--))
    done

    [[ -z "$container_id" ]] && return 1

    local end_time=$((SECONDS + timeout_seconds))
    while [ $SECONDS -lt $end_time ]; do
        local status
        status=$(docker inspect --format="{{if .State.Health}}{{.State.Health.Status}}{{end}}" "$container_id" 2>/dev/null || echo "unknown")
        if [ "$status" == "healthy" ]; then
            log_info "✅ $service_name is healthy."
            return 0
        fi
        sleep 3
    done
    # Warn, don't error: whether a service missing its window is fatal is the
    # caller's call, and several of them treat it as non-fatal and say so on
    # the next line. Announcing [ERROR] here regardless put a red line in the
    # first-boot log for an install that was completing normally. Callers that
    # do consider it fatal follow with die, which logs its own [ERROR].
    log_warn "$service_name did not report healthy within ${timeout_seconds}s."
    return 1
}

wait_for_apt_lock() {
    local lock_files=("/var/lib/dpkg/lock" "/var/lib/dpkg/lock-frontend" "/var/lib/apt/lists/lock")
    for lock in "${lock_files[@]}"; do
        while fuser "$lock" >/dev/null 2>&1; do
            log_info "Waiting for apt lock ($lock)..."
            sleep 3
        done
    done
}

# name_of <app> <home|short|port> — from config/names.json, the one list of the
# names and ports this box answers on (src/names.py explains the fields).
name_of() { jq -er ".$1.$2" "$INSTALL_DIR/config/names.json"; }

# Point the apps' home names at loopback so tools on this box
# (bw CLI, curl) resolve the names without waiting on mDNS. Phones get
# the LAN IP from the Avahi publisher, not from here.
#
# Dest is overridable so the unit test can point at a temp file.
ensure_lan_hosts() {
    local dest="${LAN_HOSTS_FILE:-/etc/hosts}"
    local begin="# BEGIN homebrain-lan"
    [[ -f "$dest" && -w "$dest" ]] || return 0
    local contents apps
    # Without the list, keep the block that is there.
    apps="$(name_of nextcloud home) $(name_of vault home) $(name_of homeassistant home)" || return 0
    contents=$(sed '/^# BEGIN homebrain-lan$/,/^# END homebrain-lan$/d' "$dest")
    printf '%s\n' "$contents" > "$dest"
    printf '\n%s\n127.0.0.1 %s\n%s\n' "$begin" "$apps" "# END homebrain-lan" >> "$dest"
    return 0
}

# Re-derive VAULT_LAN_IP from the current address.
#
# Caddy takes it as a TLS SAN ({$VAULT_LAN_IP} in config/Caddyfile) so a browser
# reaching the box by raw IP gets a valid cert (the dashboard — one service).
# It used to be written exactly once, at vault provisioning time, and never
# revisited — so a box that changed subnet (new router, or a bare-metal restore
# onto a different LAN) kept naming an address it no longer held, and LAN HTTPS
# by IP failed the handshake. Observed on a restored RPi5: .env said
# 192.168.1.105, the box was on 192.168.178.112.
#
# Also republishes the three mDNS aliases (same moment: the LAN IP changed)
# and heals a local-mode VAULT_DOMAIN left on the old :8443 URL.
#
# Always returns 0. A box whose network is not up yet must not abort the restore
# or update that called us.
refresh_vault_lan_ip() {
    ensure_lan_hosts
    # Local-mode vault URL: names, not ports. Heal boxes that still carry
    # https://homebrain.local:8443 from before LAN HTTPS.
    if is_local_mode; then
        case "${VAULT_DOMAIN:-}" in
            ''|https://homebrain.local:8443|https://homebrain.local|https://vault.homebrain.local)
                VAULT_DOMAIN="https://$(name_of vault home)"
                export VAULT_DOMAIN
                update_env_var "VAULT_DOMAIN" "$VAULT_DOMAIN"
                ;;
        esac
    fi
    local lan_ip
    lan_ip="$(hostname -I 2>/dev/null | awk '{print $1}')"
    [[ -n "$lan_ip" ]] || return 0
    if [[ "$lan_ip" == "${VAULT_LAN_IP:-}" ]]; then
        return 0
    fi
    update_env_var "VAULT_LAN_IP" "$lan_ip"
    export VAULT_LAN_IP="$lan_ip"
    log_info "LAN address for the box certificate is now ${lan_ip}."
    systemctl try-restart homebrain-mdns.service 2>/dev/null || true
    return 0
}

# Vaultwarden writes data/config.json whenever someone clicks Save in its admin
# panel, and that file beats the container's environment. It then pins the
# admin token and domain of the day it was saved: after a restore onto a new
# install, or a master password rotation, the dashboard's derived token gets
# 401 ("Vault admin rejected login") and links name the old domain.
# Drop the keys .env sets (the domain only when VAULT_DOMAIN is set, so an
# empty one does not fall back to localhost). Other keys stay.
# Restarts a running vaultwarden, which reads the file only at start.
strip_vault_config_overrides() {
    local cfg="${VAULT_DATA_DIR:-${HOMEBRAIN_HOME}/vault-data}/config.json"
    [[ -f "$cfg" ]] || return 0
    local keys=(admin_token)
    [[ -n "${VAULT_DOMAIN:-}" ]] && keys+=(domain)
    local changed
    changed="$(python3 -I - "$cfg" "${keys[@]}" <<'PY'
import json, os, sys
path, keys = sys.argv[1], sys.argv[2:]
with open(path) as f:
    cfg = json.load(f)
if not any(k in cfg for k in keys):
    sys.exit()
for k in keys:
    cfg.pop(k, None)
st = os.stat(path)
with open(path + ".tmp", "w") as f:
    json.dump(cfg, f, indent=2)
os.chown(path + ".tmp", st.st_uid, st.st_gid)
os.chmod(path + ".tmp", st.st_mode & 0o777)
os.replace(path + ".tmp", path)
print("yes")
PY
)" || { log_warn "Could not clean Vaultwarden config.json; the admin panel may reject the dashboard's token."; return 0; }
    [[ "$changed" == "yes" ]] || return 0
    log_info "Removed ${keys[*]} from Vaultwarden config.json (.env sets them)."
    local cid
    cid="$(get_vault_cid)"
    if [[ -n "$cid" ]] && [[ "$(docker inspect -f '{{.State.Running}}' "$cid" 2>/dev/null)" == "true" ]]; then
        docker restart "$cid" >/dev/null || log_warn "Vaultwarden restart failed; it still uses the old config.json values."
    fi
    return 0
}

# Remove the drop-in that delayed dockerd until an IPv4 default route existed.
# It was the wrong fix for the tunnel-down-after-reboot bug: a route can exist
# while /etc/resolv.conf still names a nameserver from a previous LAN, and the
# 60s ExecStartPre delayed every boot with no cable. The tunnel it was for is
# gone, so the wait buys nothing. Dest is overridable so a test can point at a
# temp dir instead of /etc.
remove_docker_wait_dropin() {
    local dest="${DOCKER_DROPIN_DIR:-/etc/systemd/system/docker.service.d}/homebrain-wait-default-route.conf"
    [[ -f "$dest" ]] || return 0
    rm -f "$dest"
    if [[ "$dest" == /etc/systemd/system/* ]]; then
        systemctl daemon-reload 2>/dev/null || true
    fi
    log_info "Removed the obsolete docker wait-for-default-route drop-in."
}

install_deps_enable_docker() {
    # Offline Fallback: If offline but docker exists, skip apt to prevent crash
    if ! check_internet; then
        if command -v docker >/dev/null; then
            log_warn "Offline mode detected. Skipping apt updates (Docker already installed)."
            remove_docker_wait_dropin
            return
        else
            log_warn "No internet and Docker not found. Proceeding with apt (may fail)..."
        fi
    fi

    # --- 0. Install Dependencies ---
    log_info "Installing dependencies"
    wait_for_apt_lock
    # Refresh the package lists BEFORE installing. A factory image that has sat
    # on a shelf carries apt lists old enough that Debian/Ubuntu have pruned the
    # exact .deb versions they name, and the install then dies on 404s — fatal
    # under `set -euo pipefail`, so provisioning never gets past this line.
    # Observed on the RPi4 test box (lists from March, glib2.0 404s, rc=100).
    apt-get update -qq
    # qrencode draws the phone-pairing code for Nextcloud's mobile apps.
    local common_pkgs="ca-certificates gnupg lsb-release cron gpg rsync python3-flask python3-dotenv python3-requests python3-websocket python3-pip python3-venv jq moreutils pwgen git parted argon2 smartmontools unattended-upgrades qrencode avahi-daemon avahi-utils libnss-mdns"
    apt-get install -y -qq $common_pkgs
    install_needrestart_guard || true

    # Docker setup
    if ! [ -f /etc/apt/keyrings/docker.gpg ]; then
        mkdir -p /etc/apt/keyrings
        local os_id
        os_id=$(. /etc/os-release && echo "$ID")  # "debian" or "ubuntu"
        curl -fsSL "https://download.docker.com/linux/${os_id}/gpg" | gpg --dearmor -o /etc/apt/keyrings/docker.gpg
        echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/${os_id} $(lsb_release -cs) stable" > /etc/apt/sources.list.d/docker.list
        apt-get update -y -qq
    fi
    
    apt-get install -y -qq docker-ce docker-ce-cli containerd.io docker-compose-plugin
    remove_docker_wait_dropin
    log_info "Starting docker service"
    systemctl enable --now docker
}

install_python_venv_deps(){
    # Install Python dependencies in venv
    VENV_DIR="$INSTALL_DIR/venv"
    
    # Optimization: If venv exists and seems valid, skip pip (Offline Safe)
    if [ -f "$VENV_DIR/bin/activate" ] && [ -d "$VENV_DIR/lib" ]; then
        if ! check_internet; then
            log_info "Offline: Using existing venv."
            return
        fi
    fi

    if [ ! -d "$VENV_DIR" ]; then
        echo "Creating virtualenv..."
        python3 -m venv "$VENV_DIR"
    fi
    
    # Use direct path to pip to avoid 'source' issues in strict mode (set -u)
    local venv_pip="$VENV_DIR/bin/pip"
    # Upgrade pip in venv
    "$venv_pip" install --upgrade pip
    
    # Install requirements (no conflicts)
    if [ -f "$INSTALL_DIR/requirements.txt" ]; then
        echo "Installing Python dependencies..."
        "$venv_pip" install -r "$INSTALL_DIR/requirements.txt"
    fi
}

# --- Maintenance Mode ---
set_maintenance_mode() {
    local mode="$1" # --on or --off
    local nc_cid
    nc_cid=$(get_nc_cid)
    
    if [[ -z "$nc_cid" ]]; then return 1; fi
    
    log_info "Setting Nextcloud maintenance mode: $mode"
    docker exec -u www-data "$nc_cid" php occ maintenance:mode "$mode" || true
}

# --- Home Assistant admin password -----------------------------------------
# HA_ADMIN_PASSWORD is not like the other passwords .env holds.
#
# MANAGER_PASSWORD, NEXTCLOUD_ADMIN_PASSWORD and MYSQL_ROOT_PASSWORD are
# credentials HomeBrain created and solely owns, so recording one is recording
# a fact. HA_ADMIN_PASSWORD is a *mirror* of a credential that lives in Home
# Assistant's own auth store — which the owner can change from HA's profile
# page at any time, and which on a migrated box predates HomeBrain entirely.
# Treating that mirror as authoritative is what produced #145 and #164: a
# rotation aimed at a user who did not exist, reported as done, for months.
#
# So who HomeBrain manages, and whether it owns the password on that account,
# are recorded in .env rather than assumed:
#
#   HA_ADMIN_USER        the account HomeBrain manages
#   HA_PASSWORD_MANAGED  true  — HomeBrain created it. The master password owns
#                                it, rotation and restore enforce it, and drift
#                                is a defect worth a red row.
#                        false — Home Assistant's own. HomeBrain never writes
#                                it and does not claim to know it.
#
# Neither signal the CLI gives back can be trusted, which is why every write
# below is proved by a real login:
#   * `-c /config` is NOT optional. The `auth` sub-parser owns that flag and
#     defaults to ~/.homeassistant, which does not exist in the container — so
#     without it the CLI edits an empty store and changes nothing.
#   * The CLI exits 0 either way. Missing the user prints "User not found" and
#     still returns success.

# The login name of Home Assistant's owner account, or "" if it cannot be read.
#
# Not "admin". A fresh install creates `admin` (utilities.sh), but a box whose
# Home Assistant predates HomeBrain — migrated from another system, or
# onboarded by hand — carries whatever name its owner chose. Used to fill in
# the record above on boxes provisioned before it existed, and to find the
# account when the owner asks HomeBrain to take over the password.
ha_owner_username() {
    local cid="$1"
    docker exec "$cid" python3 -c "
import json
d = json.load(open('/config/.storage/auth'))['data']
owners = [u['id'] for u in d['users'] if u.get('is_owner')]
print(next((c['data']['username'] for c in d['credentials']
            if c.get('auth_provider_type') == 'homeassistant'
            and c['user_id'] in owners), ''))" 2>/dev/null | tr -d '\r\n'
}

# The owner's time zone, as set in Home Assistant (Settings > System >
# General), or "" when HA is not running. The box itself runs on UTC. Never
# an error: with HA stopped, `docker exec` failing here ended setup_openclaw
# (set -e) right after the new OpenClaw was installed, before its config.
ha_time_zone() {
    local cid
    cid=$(get_ha_cid)
    [[ -n "$cid" ]] || return 0
    docker exec "$cid" python3 -c "
import json
print(json.load(open('/config/.storage/core.config'))['data'].get('time_zone') or '')" 2>/dev/null | tr -d '\r\n' || true
}

ha_login_works() {
    local pw="$1" user="$2" flow_id payload
    [[ -n "$user" ]] || return 1
    flow_id=$(curl -s --max-time 10 -H 'Content-Type: application/json' \
        -d '{"client_id":"http://127.0.0.1:8123/","handler":["homeassistant",null],"redirect_uri":"http://127.0.0.1:8123/"}' \
        "http://127.0.0.1:8123/auth/login_flow" 2>/dev/null | jq -r '.flow_id // empty' 2>/dev/null)
    [[ -n "$flow_id" ]] || return 1
    # jq builds the body so the password is JSON-escaped rather than pasted in.
    payload=$(jq -nc --arg u "$user" --arg p "$pw" \
        '{client_id:"http://127.0.0.1:8123/", username:$u, password:$p}') || return 1
    curl -s --max-time 10 -H 'Content-Type: application/json' -d "$payload" \
        "http://127.0.0.1:8123/auth/login_flow/${flow_id}" 2>/dev/null \
        | grep -q '"type": *"create_entry"'
}

ha_record_account() {
    # In-process too, not just on disk: load_env exported the old values, and a
    # caller that writes .env and then reads its own stale copy is the shape of
    # bug this file has been bitten by before.
    HA_ADMIN_USER="$1"
    HA_PASSWORD_MANAGED="$2"
    update_env_var "HA_ADMIN_USER" "$1"
    update_env_var "HA_PASSWORD_MANAGED" "$2"
}

# Loads the recorded account into HA_ACCOUNT_USER / HA_ACCOUNT_MANAGED,
# filling the record in on a box provisioned before those keys existed.
# Returns non-zero only when the account cannot be determined at all.
#
# The migration proves ownership rather than guessing at it for accounts
# HomeBrain did not create. HomeBrain onboards `admin`; that name is ours
# (see utilities.sh) and the master password owns it — including after a
# restore that replaced the auth store. Any other owner name is proved
# below: Home Assistant either already accepts the password on record, or
# it does not.
ha_load_account_record() {
    local cid="$1" owner
    HA_ACCOUNT_USER="${HA_ADMIN_USER:-}"
    HA_ACCOUNT_MANAGED="${HA_PASSWORD_MANAGED:-}"

    # The record describes an auth store, so it is only worth believing while
    # it still describes *this* one. Restoring a backup replaces the store
    # wholesale, and the wizard's off-site restore deploys as a fresh install
    # first — so the record says `admin` (just created here, in a regenerated
    # .env) while the store that landed on top belongs to whoever owned the
    # box the archive came from. Trusting it there aims the password change at
    # a user who no longer exists, `hass --script auth` exits 0 as ever, and
    # the restored box comes back on the archive's old Home Assistant password
    # — the exact failure the restore's password sync exists to prevent.
    owner="$(ha_owner_username "$cid")"
    [[ -n "$owner" ]] || return 1
    # HomeBrain onboards this account as `admin` (utilities.sh) and the master
    # password owns it. A restore lays the archive's auth store on top of a
    # freshly minted master, so a login probe with the new password always
    # fails and used to file the box as self-managed — after which rotation
    # also skipped HA, and the admin login stayed on the archive's password.
    # Other owner names are still proved below: those predate HomeBrain.
    if [[ "$owner" == "admin" ]]; then
        if ! ha_wait_auth_api; then
            log_warn "Home Assistant's auth API did not come up — not deciding who owns its password yet."
            return 1
        fi
        HA_ACCOUNT_USER="admin"
        HA_ACCOUNT_MANAGED="true"
        if [[ "${HA_ADMIN_USER:-}" != "admin" || "${HA_PASSWORD_MANAGED:-}" != "true" ]]; then
            ha_record_account "admin" "true"
        fi
        return 0
    fi
    if [[ -n "$HA_ACCOUNT_USER" && -n "$HA_ACCOUNT_MANAGED" && "$HA_ACCOUNT_USER" == "$owner" ]]; then
        return 0
    fi
    if [[ -n "$HA_ACCOUNT_USER" && "$HA_ACCOUNT_USER" != "$owner" ]]; then
        log_info "Home Assistant is now owned by '${owner}', not the recorded '${HA_ACCOUNT_USER}' — working out ownership again."
    fi

    # Re-proved from scratch for the account that actually owns the store now.
    # Inheriting the stale record's answer would carry a verdict about one
    # account over onto a different one.
    HA_ACCOUNT_USER="$owner"

    # The verdict is written down once and believed forever after, so it must
    # not be taken while Home Assistant is still coming up. restore.sh reaches
    # here right after `wait_for_healthy`, which returns before the auth API
    # answers — probing then would refuse every password and file a
    # HomeBrain-owned box as self-managed, quietly ending the password sync
    # that restore exists to perform.
    if ! ha_wait_auth_api; then
        log_warn "Home Assistant's auth API did not come up — not deciding who owns its password yet."
        return 1
    fi
    if ha_login_works "${HA_ADMIN_PASSWORD:-}" "$HA_ACCOUNT_USER"; then
        HA_ACCOUNT_MANAGED="true"
        log_info "Home Assistant account '${HA_ACCOUNT_USER}' accepts the recorded password — recording it as HomeBrain-managed."
    else
        HA_ACCOUNT_MANAGED="false"
        log_info "Home Assistant account '${HA_ACCOUNT_USER}' does not accept the recorded password — recording it as self-managed, and leaving it alone."
    fi
    ha_record_account "$HA_ACCOUNT_USER" "$HA_ACCOUNT_MANAGED"
}

# Wait until Home Assistant's auth API actually answers.
#
# `wait_for_healthy` is not enough: the container's health flips before the
# auth API is up. Anything that asks a login question in that window gets "no"
# and cannot tell it apart from a wrong password.
ha_wait_auth_api() {
    local _
    for _ in $(seq 1 30); do
        [[ "$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 \
            http://127.0.0.1:8123/auth/providers 2>/dev/null)" == "200" ]] && return 0
        sleep 2
    done
    return 1
}

# The write itself: change, restart, verify. HA caches the credential in
# memory, so the change only goes live after a restart, and only a login proves
# it went live at all. Holds no opinion about who may ask for it.
ha_set_password() {
    local cid="$1" user="$2" pw="$3"
    docker exec "$cid" hass --script auth -c /config \
        change_password "$user" "$pw" >/dev/null 2>&1 || return 1
    docker restart "$cid" >/dev/null 2>&1 || docker start "$cid" >/dev/null 2>&1 || return 1

    ha_wait_auth_api
    ha_login_works "$pw" "$user"
}

# Make Home Assistant accept $1 on the account HomeBrain manages, and prove it.
#
# The exit codes are distinct because the callers have to say different things,
# and "nothing was attempted" must never be reported as "your password was
# rejected" — that sentence sent the owner to fix a password that was fine.
#   0  changed and verified
#   1  Home Assistant refused it, or could not be reached
#   2  the account could not be determined — nothing was attempted
#   3  the password is not HomeBrain's to set — nothing was attempted
ha_sync_admin_password() {
    local pw="$1" cid
    cid="$(get_ha_cid 2>/dev/null || true)"
    [[ -n "$cid" ]] || return 1
    [[ "$(docker inspect -f '{{.State.Running}}' "$cid" 2>/dev/null)" == "true" ]] || return 1

    ha_load_account_record "$cid" || return 2
    [[ "$HA_ACCOUNT_MANAGED" == "true" ]] || return 3

    ha_set_password "$cid" "$HA_ACCOUNT_USER" "$pw"
}

# Take over Home Assistant's password: set it to $1 and record that HomeBrain
# manages it from now on.
#
# The deliberate act behind the dashboard's "Let HomeBrain manage this
# password". Everything else in this file refuses to touch a self-managed
# account; this is the one path that changes that answer, and it exists so the
# refusal is a decision the owner can reverse rather than a dead end.
ha_adopt_admin_password() {
    local pw="$1" cid user
    cid="$(get_ha_cid 2>/dev/null || true)"
    [[ -n "$cid" ]] || return 1
    [[ "$(docker inspect -f '{{.State.Running}}' "$cid" 2>/dev/null)" == "true" ]] || return 1

    user="$(ha_owner_username "$cid")"
    [[ -n "$user" ]] || return 2
    ha_set_password "$cid" "$user" "$pw" || return 1

    ha_record_account "$user" "true"
    update_env_var "HA_ADMIN_PASSWORD" "$pw"
}

# Makes Home Assistant trust the Docker subnet Caddy proxies from. HA 2026.8+
# keeps this in .storage/http and reads http: YAML only once, so a fresh
# install (HA starts before the subnet is known) or a restore onto another
# subnet must go through HA's API — see scripts/ha_trust_proxy.py.
configure_ha_proxy_settings() {
    local subnet="$1"
    local cid="$2"

    log_info "Configuring Home Assistant trusted proxies for subnet: $subnet"
    if ! docker exec "$cid" python3 -c "
import json, sys
d = json.load(open('/config/.storage/http'))['data']
c = d.get('stable', d)
sys.exit(0 if c.get('use_x_forwarded_for') and sys.argv[1] in c.get('trusted_proxies', []) else 1)" "$subnet" 2>/dev/null; then
        "$(backup_crypto_python)" "$INSTALL_DIR/scripts/ha_trust_proxy.py" "$subnet" || return 1
    fi
    # HomeBrain's old http: block is ignored now and only raises a repair in HA.
    docker exec "$cid" sed -i '/^http:/,/^[^ ]/{/^http:/d;/^ /d;/^$/d}' /config/configuration.yaml
}

configure_nc_ha_proxy_settings() {
    log_info "Configuring trusted proxies for Docker Subnet..."
    local nc_cid=$(get_nc_cid)
    local ha_cid=$(get_ha_cid)

    # This function is the only thing that teaches Nextcloud its public
    # hostname, and every one of its occ calls sits inside `if [[ -n
    # "$nc_cid" ]]`. With no container id it therefore configured nothing,
    # returned success, and left Nextcloud answering its away address with
    # "access through untrusted domain" — with nothing in the log to say so.
    # If we cannot find it, say which trusted domain did not get applied.
    if [[ -z "$nc_cid" ]]; then
        log_error "Nextcloud container not found — trusted domains and proxies NOT applied."
        log_error "Nextcloud will reject ${NEXTCLOUD_TRUSTED_DOMAINS:-its away address} as untrusted."
        return 1
    fi

    # Get Docker Bridge Subnet
    local subnet
    # Try to find the network used by nextcloud
    if [[ -n "$nc_cid" ]]; then
        local net_name=$(docker inspect "$nc_cid" --format='{{range $k, $v := .NetworkSettings.Networks}}{{$k}}{{end}}')
        if [[ -n "$net_name" ]]; then
            subnet=$(docker network inspect "$net_name" --format='{{(index .IPAM.Config 0).Subnet}}' 2>/dev/null || true)
        fi
    fi
    
    # Fallback default if detection fails
    if [[ -z "$subnet" ]]; then
        subnet="172.16.0.0/12"
    fi
    log_info "Detected Docker Subnet: $subnet"

    # Both entry points forward Host. Remove the old LAN-only override so
    # switching modes keeps LAN and public links on the requested hostname.
    # 1. Update Nextcloud Trusted Proxies
    if [[ -n "$nc_cid" ]]; then
        local nc_name box_name
        nc_name=$(name_of nextcloud home) || die "config/names.json does not name Nextcloud."
        box_name=$(name_of dashboard home) || die "config/names.json does not name the dashboard."
        docker exec --user www-data "$nc_cid" php occ config:system:delete overwritehost || die "Failed to clear overwritehost."
        if is_local_mode; then
            # Local mode: HTTPS names on 443, no ports. Pairing is
            # the home name for the life of that pairing.
            local lan_ip
            lan_ip=$(hostname -I 2>/dev/null | awk '{print $1}')
            docker exec --user www-data "$nc_cid" php occ config:system:set overwriteprotocol --value=https || die "Failed to set overwriteprotocol."
            docker exec --user www-data "$nc_cid" php occ config:system:set overwrite.cli.url --value="https://$nc_name" || true
            docker exec --user www-data "$nc_cid" php occ config:system:set trusted_domains 1 --value="localhost" || die "Failed to set trusted_domains localhost."
            docker exec --user www-data "$nc_cid" php occ config:system:set trusted_domains 2 --value="$nc_name" || die "Failed to set trusted_domains $nc_name."
            docker exec --user www-data "$nc_cid" php occ config:system:set trusted_domains 3 --value="$box_name" || die "Failed to set trusted_domains $box_name."
            if [[ -n "$lan_ip" ]]; then
                docker exec --user www-data "$nc_cid" php occ config:system:set trusted_domains 4 --value="$lan_ip" || die "Failed to set trusted_domains LAN IP."
            fi
            # If an explicit trusted domain was set anyway, honour it at slot 5
            if [[ -n "${NEXTCLOUD_TRUSTED_DOMAINS:-}" ]]; then
                docker exec --user www-data "$nc_cid" php occ config:system:set trusted_domains 5 --value="$NEXTCLOUD_TRUSTED_DOMAINS" || true
            fi
        else
            # Remote mode: HTTPS on the private network. LAN names still work
            # (Caddy + CA) but the Nextcloud app stores one URL — the away one.
            local lan_ip
            lan_ip=$(hostname -I 2>/dev/null | awk '{print $1}')
            docker exec --user www-data "$nc_cid" php occ config:system:set overwriteprotocol --value=https || die "Failed to set overwriteprotocol."
            docker exec --user www-data "$nc_cid" php occ config:system:set overwrite.cli.url --value="https://${NEXTCLOUD_TRUSTED_DOMAINS}" || true
            docker exec --user www-data "$nc_cid" php occ config:system:set trusted_domains 1 --value="$NEXTCLOUD_TRUSTED_DOMAINS" || die "Failed to set trusted_domains 1."
            docker exec --user www-data "$nc_cid" php occ config:system:set trusted_domains 2 --value="$nc_name" || true
            docker exec --user www-data "$nc_cid" php occ config:system:set trusted_domains 3 --value="$box_name" || true
            if [[ -n "$lan_ip" ]]; then
                docker exec --user www-data "$nc_cid" php occ config:system:set trusted_domains 4 --value="$lan_ip" || true
            fi
        fi
        docker exec --user www-data "$nc_cid" php occ config:system:set trusted_proxies 0 --value="$TRUSTED_PROXIES_0" || die "Failed to set trusted_proxies 0."
        docker exec --user www-data "$nc_cid" php occ config:system:set trusted_proxies 1 --value="$TRUSTED_PROXIES_1" || die "Failed to set trusted_proxies 1."
        # Use index 10 to avoid conflict with existing static ones
        docker exec --user www-data "$nc_cid" php occ config:system:set trusted_proxies 10 --value="$subnet" || die "Failed to set trusted_proxies 10."
        # Also ensure localhost is trusted
        docker exec --user www-data "$nc_cid" php occ config:system:set trusted_proxies 11 --value="127.0.0.1" || die "Failed to set trusted_proxies 11."
    fi

    # 2. Update Home Assistant Trusted Proxies
    if [[ -n "$ha_cid" ]]; then
        configure_ha_proxy_settings "$subnet" "$ha_cid" \
            || log_warn "Home Assistant does not trust $subnet yet; it will refuse requests through Caddy."
    fi
}

# nextcloud_step_through — Nextcloud upgrades one major at a time: the image
# will not start on data two majors behind, and occ only accepts the previous
# major. When the data is that far behind the pinned image (a box that missed a
# release, or an older backup being restored), run each major in between once,
# from the images in versions.json, the way the image's own entrypoint
# upgrades: copy that version's code in, then `occ upgrade`. The pinned image
# then does the last step itself. A no-op otherwise. Needs the DB up; stops
# Nextcloud.
nextcloud_step_through() {
    local want have cid vol data net m tag
    want=$(parse_nc_tag "$INSTALL_DIR/docker-compose.yml")
    want=${want%%.*}
    cid=$(get_nc_cid)
    [[ -n "$want" && -n "$cid" ]] || return 0
    vol=$(docker inspect "$cid" --format '{{ range .Mounts }}{{ if eq .Destination "/var/www/html" }}{{ .Name }}{{ end }}{{ end }}')
    data=$(docker inspect "$cid" --format '{{ range .Mounts }}{{ if eq .Destination "/var/www/html/data" }}{{ .Source }}{{ end }}{{ end }}')
    net=$(docker inspect "$cid" --format '{{ range $k, $v := .NetworkSettings.Networks }}{{ $k }}{{ end }}')
    have=$(docker run --rm -v "${vol}:/v:ro" alpine \
        sed -n "s/.*'version' => '\([0-9]*\)\..*/\1/p" /v/config/config.php 2>/dev/null || true)
    [[ -n "$have" ]] && ((have < want - 1)) || return 0
    docker stop "$cid" >/dev/null
    for ((m = have + 1; m < want; m++)); do
        tag=$(jq -r --arg m "$m" '.nextcloud.step_through[$m] // empty' "$INSTALL_DIR/config/versions.json")
        [[ -n "$tag" ]] || die "Nextcloud data is at ${have} and cannot reach ${want}: versions.json has no ${m} image to step through."
        log_info "Nextcloud data is at ${have}, the image at ${want}: upgrading through nextcloud:${tag}..."
        docker run --rm --quiet --network "$net" -v "${vol}:/var/www/html" -v "${data}:/var/www/html/data" \
            --entrypoint sh "nextcloud:${tag}" -c '
                set -e
                rsync -rlDog --chown www-data:www-data --delete --exclude-from=/upgrade.exclude /usr/src/nextcloud/ /var/www/html/
                rsync -rlDog --chown www-data:www-data --include /version.php --exclude "/*" /usr/src/nextcloud/ /var/www/html/
                su -p www-data -s /bin/sh -c "php /var/www/html/occ upgrade"
                su -p www-data -s /bin/sh -c "php /var/www/html/occ maintenance:mode --off"' \
            || die "Nextcloud did not upgrade to ${m}; it stays stopped. Check the output above."
        have=$m
    done
}

# nc_status_needs_upgrade — reads `occ status` output on stdin and returns 0
# (true) when a Nextcloud DB schema upgrade is pending. Pure/testable; the
# docker plumbing lives in reconcile_nextcloud below.
nc_status_needs_upgrade() {
    grep -qiE 'needsDbUpgrade:[[:space:]]*true'
}

# reconcile_nextcloud — run Nextcloud's pending DB schema migration if needed.
#
# A docker image bump only copies the new code into the html volume; the schema
# migration still has to run. The stock image entrypoint auto-runs `occ upgrade`
# on container (re)creation, but that is skipped when the image tag is unchanged
# (compose doesn't recreate the container) and can be left incomplete after a
# downgrade-recovery roll-forward. Either way Nextcloud is stranded on its
# "Please use the command line updater because updating via browser is disabled
# in config.php" page — the docker image disables the web updater on purpose.
#
# Running it here makes the appliance self-heal without the user ever needing a
# shell. Idempotent: a no-op (just an `occ status` probe) when nothing is pending.
reconcile_nextcloud() {
    local nc_cid
    nc_cid=$(get_nc_cid)
    if [[ -z "$nc_cid" ]]; then
        log_warn "Nextcloud container not found; skipping schema reconcile."
        return 0
    fi

    # occ is unavailable until the entrypoint finishes copying code on a fresh
    # image, so poll briefly for a usable status before deciding.
    local status="" tries=0
    while ((tries < 30)); do
        if status=$(docker exec -u www-data "$nc_cid" php occ status 2>/dev/null) && [[ -n "$status" ]]; then
            break
        fi
        status=""
        tries=$((tries + 1))
        sleep 2
    done

    if [[ -z "$status" ]]; then
        log_warn "Nextcloud occ not responsive; skipping schema reconcile."
        return 0
    fi

    # Run `occ upgrade` unconditionally (matching restore.sh): it is a fast no-op
    # when nothing is pending ("Nextcloud is already latest version"), so the
    # repair never depends on parsing the exact status field — whatever left the
    # instance needing a migration, this clears it. nc_status_needs_upgrade is
    # used only to phrase the log.
    if printf '%s' "$status" | nc_status_needs_upgrade; then
        log_info "Nextcloud reports a pending DB schema upgrade — running occ upgrade..."
    else
        log_info "Reconciling Nextcloud schema (occ upgrade; no-op if already current)..."
    fi
    docker exec -u www-data "$nc_cid" php occ upgrade \
        || log_warn "occ upgrade returned non-zero (often 'no upgrade required') — check Nextcloud logs."
    docker exec -u www-data "$nc_cid" php occ maintenance:mode --off >/dev/null 2>&1 || true
    log_info "Nextcloud schema reconcile complete."
}

configure_nextcloud_redis() {
    local nc_cid=$(get_nc_cid)
    
    if [[ -z "$nc_cid" ]]; then 
        log_warn "Nextcloud container not found. Skipping Redis config."
        return 1
    fi

    log_info "Configuring Redis for Nextcloud..."
    
    # We use '|| true' on some commands to prevent a hard failure if the config is already set,
    # though 'occ config:system:set' is generally idempotent.
    
    # 1. Configure Connection Details
    docker exec --user www-data "$nc_cid" php occ config:system:set redis host --value="redis" || return 1
    docker exec --user www-data "$nc_cid" php occ config:system:set redis port --value=6379 --type=integer
    
    # 2. Configure Caching Backends
    # Distributed cache (Redis)
    docker exec --user www-data "$nc_cid" php occ config:system:set memcache.distributed --value="\OC\Memcache\Redis"
    # Locking (Redis is much faster than DB locking)
    docker exec --user www-data "$nc_cid" php occ config:system:set memcache.locking --value="\OC\Memcache\Redis"
    # Local Cache (APCu is faster for local, but Redis is acceptable if APCu is missing. We prefer APCu)
    docker exec --user www-data "$nc_cid" php occ config:system:set memcache.local --value="\OC\Memcache\APCu"

    log_info "Redis configuration applied successfully."
}

# --- Backup storage ---------------------------------------------------------
# Make $BACKUP_MOUNTDIR usable, honouring the no-drive mode.
#
# BACKUP_INTERNAL=true means BACKUP_MOUNTDIR is a path on the root disk (the
# archives are the staging set for the off-site mirror, which is the actual
# protection there), so "not a mountpoint" is the normal state. Otherwise the
# mount check is mandatory: a USB drive that fell off must never silently
# degrade into filling the root disk.
#
# backup.sh and restore.sh both need this and used to carry separate copies.
# They drifted — restore.sh never learned about BACKUP_INTERNAL (added in
# #123), so no-drive boxes could back up and could never restore. One
# definition, two callers.
# Archives in $1 that the emergency prune may delete, oldest first.
#
# Deliberately excludes the newest archive, always. The prune runs *before*
# this backup exists, and this backup can still fail — a bad dump, or a failed
# verify, which deletes the new archive. Freeing space by deleting the only
# known-good copy leaves the user with less protection than they started with,
# so the last one is never a candidate. Empty output means "nothing may be
# pruned", which the caller must treat as a hard stop, not as "nothing found".
prunable_archives() {
    local dir="$1"
    find "$dir" -maxdepth 1 -type f \
        \( -name "homebrain_backup*.tar.gz*" -o -name "nextcloud_backup*.tar.gz*" \) \
        -printf "%T@ %p\n" 2>/dev/null \
        | sort -n | awk '{print $2}' | sed '$d'
}

# Is the backup drive actually mounted at $BACKUP_MOUNTDIR right now?
#
# Asked after the mount attempt as well as before it, because `mount` exiting 0
# does not mean anything got mounted. The fstab entry the dashboard writes
# carries `nofail` (app.py, both drive-setup paths), and `mount /mnt/backup`
# with a `nofail` entry whose device is gone exits **0** having mounted
# nothing. Measured on the test box: UUID absent, `mount` exit 0,
# `mountpoint` says no — and 244 MB of "backups" on the root disk, written
# over weeks by a guard that believed it had checked.
backup_drive_mounted() {
    mountpoint -q "$BACKUP_MOUNTDIR" 2>/dev/null
}

ensure_backup_dir() {
    if [[ "${BACKUP_INTERNAL:-false}" == "true" ]]; then
        mkdir -p "$BACKUP_MOUNTDIR" \
            || die "Cannot create backup directory $BACKUP_MOUNTDIR."
    elif ! backup_drive_mounted; then
        log_info "Attempting to mount $BACKUP_MOUNTDIR..."
        mount "$BACKUP_MOUNTDIR" 2>/dev/null
        backup_drive_mounted \
            || die "Failed to mount backup drive at $BACKUP_MOUNTDIR."
    fi
}

# Somewhere to put an archive we are bringing to the box ourselves, and export
# $BACKUP_MOUNTDIR pointing at it.
#
# ensure_backup_dir refuses when the drive is absent, and it is right to: a
# backup written to the root disk because the USB fell off is not a backup. An
# off-site restore is the mirror image — nothing is being written for
# safekeeping, an archive is being staged on its way in — and the box that
# needs it most is the replacement that has never had a backup drive at all.
# Insisting on the drive there fails the restore before the fetch starts, with
# "Failed to mount backup drive", in a flow whose whole premise is that the
# drive is gone.
#
# Prefer the configured location when it is really there, so an archive lands
# on the drive when there is one; fall back to the internal disk and say so.
ensure_staging_dir() {
    if [[ "${BACKUP_INTERNAL:-false}" != "true" ]] && ! backup_drive_mounted; then
        # A fresh replacement has no fstab entry. Keep the fallback reachable under set -e.
        mount "$BACKUP_MOUNTDIR" 2>/dev/null || true
        if ! backup_drive_mounted; then
            log_warn "No backup drive at $BACKUP_MOUNTDIR — staging the off-site archive on the internal disk."
            BACKUP_MOUNTDIR="$INTERNAL_BACKUP_DIR"
            BACKUP_INTERNAL=true
            export BACKUP_INTERNAL BACKUP_MOUNTDIR
            # Remember it. restore.sh's next backup would otherwise load_env
            # and look for /mnt/backup again — measured 2026-08-12 after a
            # wizard off-site restore. Only write when .env already exists:
            # tests and a probe must not create /opt/homebrain/.env.
            if [[ -f "$ENV_FILE" ]]; then
                update_env_var BACKUP_INTERNAL true
                update_env_var BACKUP_MOUNTDIR "$BACKUP_MOUNTDIR"
            fi
        fi
    fi
    mkdir -p "$BACKUP_MOUNTDIR" \
        || die "Cannot create staging directory $BACKUP_MOUNTDIR."
}

# --- Off-site backup copy ---------------------------------------------------
# One rclone remote named "offsite", defined entirely by the OFFSITE_* vars
# from .env — no rclone.conf to manage. Credentials travel via rclone's
# RCLONE_CONFIG_* environment variables (and stdin for `obscure`), never argv.

offsite_env() {
    case "${OFFSITE_TYPE:-}" in
        sftp)
            local host="${OFFSITE_HOST}" port=""
            if [[ "$host" == *:* ]]; then port="${host##*:}"; host="${host%%:*}"; fi
            export RCLONE_CONFIG_OFFSITE_TYPE=sftp
            export RCLONE_CONFIG_OFFSITE_HOST="$host"
            [[ -n "$port" ]] && export RCLONE_CONFIG_OFFSITE_PORT="$port"
            export RCLONE_CONFIG_OFFSITE_USER="${OFFSITE_USER}"
            RCLONE_CONFIG_OFFSITE_PASS=$(printf '%s' "${OFFSITE_PASS}" | rclone obscure -) || return 1
            export RCLONE_CONFIG_OFFSITE_PASS
            ;;
        webdav)
            export RCLONE_CONFIG_OFFSITE_TYPE=webdav
            export RCLONE_CONFIG_OFFSITE_URL="${OFFSITE_HOST}"
            # Nextcloud speaks chunked upload — required for multi-GB archives.
            if [[ "${OFFSITE_HOST}" == *remote.php* ]]; then
                export RCLONE_CONFIG_OFFSITE_VENDOR=nextcloud
            else
                export RCLONE_CONFIG_OFFSITE_VENDOR=other
            fi
            export RCLONE_CONFIG_OFFSITE_USER="${OFFSITE_USER}"
            RCLONE_CONFIG_OFFSITE_PASS=$(printf '%s' "${OFFSITE_PASS}" | rclone obscure -) || return 1
            export RCLONE_CONFIG_OFFSITE_PASS
            ;;
        s3)
            export RCLONE_CONFIG_OFFSITE_TYPE=s3
            export RCLONE_CONFIG_OFFSITE_PROVIDER=Other
            export RCLONE_CONFIG_OFFSITE_ENDPOINT="${OFFSITE_HOST}"
            export RCLONE_CONFIG_OFFSITE_ACCESS_KEY_ID="${OFFSITE_USER}"
            export RCLONE_CONFIG_OFFSITE_SECRET_ACCESS_KEY="${OFFSITE_PASS}"
            ;;
        *)
            log_warn "Unknown off-site type: '${OFFSITE_TYPE:-}'"
            return 1
            ;;
    esac
}

# How many full/data-only archives to keep on the remote. Independent of
# local BACKUP_RETENTION: an 80 GB archive costs a home uplink, so the
# dashboard default is smaller. Junk or missing values fall back to 3 —
# keep=0 would prune every remote copy.
offsite_keep() {
    local n="${OFFSITE_KEEP:-3}"
    if [[ "$n" =~ ^[1-8]$ ]]; then
        printf '%s\n' "$n"
    else
        printf '3\n'
    fi
}

# Mirror the local archive set to the remote.
#
# Full/data-only archives (multi-GB) are scoped to the newest OFFSITE_KEEP
# (default 3) before every copy. Local retention keeps more around for its
# own reasons — without this scoping, older local copies would get
# re-uploaded and immediately pruned again on every hourly resume tick,
# burning a home uplink on a transfer that is deleted the moment it lands.
#
# System snapshots (`backup.sh --strategy system`) are a local data/config
# restore point taken before an update migrates services forward. They do
# not contain the previous app tree, image pins, or deps, so they cannot
# roll back a release — restore uses whatever release is installed now.
# They also omit the user's files, so they are never copied off-site.
# Leftovers from older versions are deleted once a
# full archive is present locally — a full archive already contains
# everything the snapshot does. With no local full, leftovers stay: they
# may be the only copy of vault/config left anywhere.
offsite_sync() {
    command -v rclone >/dev/null || { log_warn "rclone is not installed."; return 1; }
    # At point of use, because that is the only place that reaches every box.
    # app.py calls ensure_rclone when off-site settings are SAVED, which a box
    # that already had off-site configured never does again — so the boxes most
    # in need of the chunking fix would be exactly the ones that never got it,
    # and their mirrors would go on failing with 413 forever. No-ops in
    # milliseconds once rclone is current.
    ensure_rclone "$(jq -r '.rclone.version // empty' \
        "${INSTALL_DIR}/config/versions.json" 2>/dev/null || echo "")" || true
    offsite_env || return 1
    local remote="offsite:${OFFSITE_PATH:-homebrain-backups}"

    # copy, NOT sync. sync mirrors deletions, so anything that removes a local
    # archive — a failed drive, ransomware, the emergency prune in backup.sh —
    # erased the off-site copy on the very next run. That is how a backup stops
    # being a backup: the one event the off-site copy exists for was also the
    # event that destroyed it. copy only ever adds.
    #
    # Leading / anchors the patterns to the drive's top level and --max-depth
    # stops recursion — same scope as local retention's `find -maxdepth 1`.
    # Without both, archives inside subdirectories would get mirrored too.
    # nextcloud_backup* is the legacy full-archive name, and backup.sh's local
    # retention counts it in the same keep-N pool as homebrain_backup* — so it
    # is a full backup here too. Leaving it out of this selection (and out of
    # the prune below, as an earlier revision did) copies legacy archives
    # off-site and then never prunes them: the remote grows without bound.
    local keep
    keep="$(offsite_keep)"
    # Newest N full archives, oldest-of-that-set first. System snapshots and
    # in-progress .part files are excluded by the name match (partials are
    # dotted: .homebrain_backup_….part).
    local -a to_copy=()
    while IFS= read -r name; do
        [[ -n "$name" ]] && to_copy+=("$name")
    done < <(find "$BACKUP_MOUNTDIR" -maxdepth 1 -type f \
        \( -name 'homebrain_backup*.tar.gz*' -o -name 'nextcloud_backup*.tar.gz*' \) \
        ! -name 'homebrain_backup_system_*' \
        -printf '%T@ %f\n' 2>/dev/null | sort -n | tail -n "$keep" | cut -d' ' -f2-)
    # Progress, because this is the longest-running operation the box performs:
    # an 80 GiB archive over a home uplink runs for hours. rclone's default
    # stats are logged at INFO and its default log level is NOTICE, so without
    # these three flags the whole upload writes nothing between "Mirroring
    # backups off-site..." and "Off-site mirror complete" — leaving no way to
    # tell a slow transfer from a wedged one, or to see WHICH archive is
    # moving, without inspecting rclone's argv on the live box.
    #
    # 1m, not 10m: these lines are the dashboard's only source of upload
    # progress (app.py:offsite_progress parses the last one), and a status
    # line that can sit ten minutes behind reads as a wedged transfer — the
    # exact thing the stats exist to rule out. An 8-hour upload writes ~480
    # lines at this interval; backup.log has no rotation, so do not tighten
    # this further without adding some.
    local -a progress=(--stats 1m --stats-one-line --stats-log-level NOTICE)

    # --no-update-modtime: without it, a file that is still sitting locally
    # gets its remote ModTime silently bumped to "now" on every sync even
    # though nothing was transferred (rclone's own behavior — tested live,
    # logged as "Updated modification time in destination"). Prune keys off
    # ModTime, so that refresh would permanently reset the age clock for as
    # long as local retention keeps the file around.
    #
    # Newest first, so a run that dies mid-upload has already landed the
    # archive restore would pick.
    local i
    for ((i = ${#to_copy[@]} - 1; i >= 0; i--)); do
        rclone copy "$BACKUP_MOUNTDIR" "$remote" --no-update-modtime \
            "${progress[@]}" \
            --max-depth 1 --include "/${to_copy[i]}" || return 1
    done

    # Gated on there BEING a local full archive. With none, the copy above was
    # a no-op and the newest remote archive is the only copy of the user's data
    # left anywhere — pruning then would delete good older archives at exactly
    # the moment the local drive is gone, i.e. a local failure propagating into
    # a remote deletion. That is the class of bug the copy-not-sync rule above
    # exists to prevent, and it must not sneak back in through retention.
    if [[ ${#to_copy[@]} -gt 0 ]]; then
        offsite_prune_full "$remote" "$keep"
        # A full archive already contains everything a system snapshot does,
        # so leftovers from when snapshots were mirrored can go. Never touch
        # anything on the remote that HomeBrain did not put there.
        rclone delete "$remote" \
            --max-depth 1 \
            --filter '+ /homebrain_backup_system_*.tar.gz*' \
            --filter '- *' 2>/dev/null \
            || log_warn "Could not remove off-site system snapshots (full copies are safe)."
    fi
}

# Delete every off-site full/data-only archive except the newest N (by remote
# ModTime). rclone has no "keep newest N" primitive, so this lists, sorts, and
# removes the rest one file at a time. System snapshots are excluded — they
# are not a full backup and must not win the "newest" comparison.
offsite_prune_full() {
    local remote="$1" keep="${2:-}" listing
    [[ "$keep" =~ ^[1-8]$ ]] || keep="$(offsite_keep)"
    # --filter, not --include/--exclude together: rclone's own warning calls
    # that combination "indeterminate" order, and it is not kidding — tested
    # live, it let a system snapshot's ModTime win the "newest" comparison
    # below and get the newest FULL archive deleted as superseded. --filter
    # rules apply in the given order with a first-match-wins.
    listing=$(rclone lsjson "$remote" --files-only --max-depth 1 \
        --filter '- /homebrain_backup_system_*.tar.gz*' \
        --filter '+ /homebrain_backup*.tar.gz*' \
        --filter '+ /nextcloud_backup*.tar.gz*' \
        --filter '- *' 2>/dev/null) || return 0
    jq -r --argjson k "$keep" 'sort_by(.ModTime) | reverse | .[$k:][].Path' \
        <<<"$listing" 2>/dev/null \
        | while IFS= read -r old; do
            [[ -n "$old" ]] || continue
            rclone deletefile "${remote}/${old}" \
                || log_warn "Could not prune superseded off-site archive: $old"
        done
}

# Install a chunk-capable rclone, replacing the distro package if needed.
#
# Ubuntu ships rclone 1.60.1 (2022), which has no Nextcloud chunked-upload
# support: it PUTs an archive as one request, and the receiving Nextcloud's
# Apache rejects anything past its body limit with "413 Request Entity Too
# Large". Small system snapshots (~68 MB) squeak through, multi-GB full
# archives never do — so the off-site copy silently ends up holding everything
# EXCEPT the user's files, which is the one thing it exists to hold.
# Nextcloud chunking landed in rclone 1.64.
#
# Installs to /usr/local/bin, which precedes /usr/bin in PATH, so the distro
# package can stay where it is.
#
# With a pin (versions.json passes one) anything but the pinned version is
# replaced. Against the 1.64 floor alone a box kept the rclone it first got,
# so raising the pin for a security fix never reached an installed box.
RCLONE_MIN_MAJOR=1
RCLONE_MIN_MINOR=64
ensure_rclone() {
    local want_ver="${1:-}"
    if command -v rclone >/dev/null 2>&1; then
        local cur major minor
        cur=$(rclone version 2>/dev/null | head -1 | grep -oE '[0-9]+\.[0-9]+(\.[0-9]+)?' | head -1)
        if [[ -n "$want_ver" ]]; then
            [[ "$cur" == "$want_ver" ]] && return 0
            log_info "rclone ${cur:-unknown} is not the pinned ${want_ver}; installing it."
        else
            major=$(cut -d. -f1 <<<"$cur"); minor=$(cut -d. -f2 <<<"$cur")
            if [[ -n "$cur" ]] && { [[ "$major" -gt "$RCLONE_MIN_MAJOR" ]] || \
                { [[ "$major" -eq "$RCLONE_MIN_MAJOR" ]] && [[ "$minor" -ge "$RCLONE_MIN_MINOR" ]]; }; }; then
                return 0
            fi
            log_warn "rclone ${cur:-unknown} cannot chunk uploads to Nextcloud (needs >= ${RCLONE_MIN_MAJOR}.${RCLONE_MIN_MINOR}); installing a current build."
        fi
    fi

    # Installing needs root. Bail before spending a download we cannot use —
    # this also keeps the function inert for unprivileged callers and tests.
    if [[ "${EUID:-$(id -u)}" -ne 0 ]]; then
        log_warn "rclone needs updating but this is not running as root — skipping."
        return 1
    fi

    local arch url tmp
    case "$(uname -m)" in
        x86_64)  arch=amd64 ;;
        aarch64) arch=arm64 ;;
        *) log_warn "No rclone build for $(uname -m)."; return 1 ;;
    esac
    if [[ -n "$want_ver" ]]; then
        url="https://downloads.rclone.org/v${want_ver}/rclone-v${want_ver}-linux-${arch}.zip"
    else
        url="https://downloads.rclone.org/rclone-current-linux-${arch}.zip"
    fi

    tmp=$(mktemp -d) || return 1
    if ! curl -fsSL --retry 3 -o "$tmp/rclone.zip" "$url"; then
        rm -rf "$tmp"; log_warn "Could not download rclone from $url"; return 1
    fi
    # python3 is always here; unzip is not on a fresh Ubuntu or Debian.
    if ! python3 -m zipfile -e "$tmp/rclone.zip" "$tmp"; then
        rm -rf "$tmp"; log_warn "Could not unpack the rclone download."; return 1
    fi
    local bin
    bin=$(find "$tmp" -type f -name rclone | head -1)
    if [[ -z "$bin" ]]; then
        rm -rf "$tmp"; log_warn "No rclone binary in the download."; return 1
    fi
    install -m 0755 -o root -g root "$bin" /usr/local/bin/rclone
    rm -rf "$tmp"
    hash -r 2>/dev/null || true
    log_info "Installed rclone $(/usr/local/bin/rclone version 2>/dev/null | head -1 | awk '{print $2}') to /usr/local/bin."
}

# ensure_tailscale [version] — the mesh VPN client behind Remote access
# (docs/plans/REMOTE_ACCESS.md). Host-level, not a container: it must survive
# `compose down`, and it owns a network interface.
#
# The pinned static build, not the vendor apt repo: an apt repo upgrades the
# client under us on the next unattended-upgrade, and every other moving part
# on this box is pinned in versions.json. Installing does not join anything —
# the box stays signed out until the owner connects it from the dashboard.
ensure_tailscale() {
    local want_ver="${1:-}" recovery_dir="${2:-}"
    if [[ -z "$want_ver" ]]; then
        log_warn "No tailscale version pinned in versions.json."
        return 1
    fi
    if command -v tailscale >/dev/null 2>&1 && command -v tailscaled >/dev/null 2>&1 \
        && [[ "$(tailscale version 2>/dev/null | head -1)" == "$want_ver" ]]; then
        if [[ -n "$recovery_dir" ]] && [[ "$(tailscaled --version | head -1)" == "$want_ver" ]]; then
            ln -s "$(command -v tailscale)" "$recovery_dir/tailscale"
            ln -s "$(command -v tailscaled)" "$recovery_dir/tailscaled"
            return
        fi
        if [[ -z "$recovery_dir" ]]; then
            # A running client keeps running if the filter fails here: cutting the
            # owner off mid-update is worse than the exposure it already had. Its
            # next start is filtered or does not happen.
            ensure_tailnet_firewall || log_warn "The private network filter could not be installed."
            systemctl enable --now tailscaled
            return $?
        fi
    fi
    if [[ "${EUID:-$(id -u)}" -ne 0 ]]; then
        log_warn "tailscale needs installing but this is not running as root — skipping."
        return 1
    fi

    local arch url tmp dir
    case "$(uname -m)" in
        x86_64)  arch=amd64 ;;
        aarch64) arch=arm64 ;;
        *) log_warn "No tailscale build for $(uname -m)."; return 1 ;;
    esac
    url="https://pkgs.tailscale.com/stable/tailscale_${want_ver}_${arch}.tgz"
    tmp=$(mktemp -d) || return 1
    if ! curl -fsSL --retry 3 -o "$tmp/ts.tgz" "$url"; then
        rm -rf "$tmp"; log_warn "Could not download tailscale from $url"; return 1
    fi
    if ! tar -xzf "$tmp/ts.tgz" -C "$tmp"; then
        rm -rf "$tmp"; log_warn "Could not unpack the tailscale download."; return 1
    fi
    dir="$tmp/tailscale_${want_ver}_${arch}"
    if [[ ! -x "$dir/tailscale" || ! -x "$dir/tailscaled" || ! -f "$dir/systemd/tailscaled.service" ]]; then
        rm -rf "$tmp"; log_warn "The tailscale download is missing a binary or its unit."; return 1
    fi
    # Recovery owns a temporary pair of binaries. Never start, restart or
    # configure the system daemon to download a backup.
    if [[ -n "$recovery_dir" ]]; then
        install -m 0700 "$dir/tailscale" "$dir/tailscaled" "$recovery_dir/" || return 1
        rm -rf "$tmp"
        return 0
    fi
    # The unit's ExecStart is /usr/sbin/tailscaled; keep the vendor layout.
    install -m 0755 -o root -g root "$dir/tailscale" /usr/bin/tailscale
    install -m 0755 -o root -g root "$dir/tailscaled" /usr/sbin/tailscaled
    install -m 0644 -o root -g root "$dir/systemd/tailscaled.service" /etc/systemd/system/tailscaled.service
    # Keep an existing defaults file: it may carry the owner's port choice.
    [[ -f /etc/default/tailscaled ]] \
        || install -m 0644 -o root -g root "$dir/systemd/tailscaled.defaults" /etc/default/tailscaled
    rm -rf "$tmp"
    hash -r 2>/dev/null || true
    systemctl daemon-reload
    if ! ensure_tailnet_firewall; then
        log_warn "The private network filter could not be installed; tailscaled stays stopped."
        return 1
    fi
    # restart, not start: on an upgrade the old daemon is still the one running.
    systemctl enable tailscaled >/dev/null 2>&1 || true
    if ! systemctl restart tailscaled; then
        log_warn "tailscaled did not start."
        return 1
    fi
    log_info "Installed tailscale $(tailscale version 2>/dev/null | head -1)."
}

# ensure_tailnet_firewall — tailscaled starts only behind the filter of
# scripts/tailnet_firewall.sh (its ExecStartPre), and a running one gets the
# filter now. Idempotent; run as root.
TAILNET_FIREWALL_DROPIN=/etc/systemd/system/tailscaled.service.d/homebrain-firewall.conf
ensure_tailnet_firewall() {
    local want
    want="[Service]
ExecStartPre=/bin/bash ${INSTALL_DIR}/scripts/tailnet_firewall.sh"
    if [[ "$(cat "$TAILNET_FIREWALL_DROPIN" 2>/dev/null)" != "$want" ]]; then
        mkdir -p "$(dirname "$TAILNET_FIREWALL_DROPIN")" || return 1
        printf '%s\n' "$want" > "$TAILNET_FIREWALL_DROPIN" || return 1
        systemctl daemon-reload
    fi
    bash "${INSTALL_DIR}/scripts/tailnet_firewall.sh"
}

# --- The box's place on the private network, carried in backups ------------
# tailscaled.state holds this box's device key and, with the lock on, its
# signing key. A restore that brings it back resumes as the SAME device: same
# name, still signed, no disablement secret needed. Without it a restored box
# joins as a stranger and a locked network refuses it.
#
# Two rules:
#   * Only into an encrypted archive. The file is the device.
#   * Never applied by restore itself. Two live boxes with one key knock each
#     other off the network, and restore cannot know whether the old box is
#     dead or sitting next to this one mid-migration. Restore stages the file;
#     the owner resumes from the Remote access card.
MESH_STATE_FILE="${MESH_STATE_FILE:-/var/lib/tailscale/tailscaled.state}"
MESH_IDENTITY_FILE="${MESH_IDENTITY_FILE:-/var/lib/homebrain/mesh_identity.state}"

# capture_mesh_identity <staging_dir> <encrypted:true|false>
capture_mesh_identity() {
    local staging="$1" encrypted="$2"
    local identity="$MESH_STATE_FILE"
    if [[ -s "$MESH_IDENTITY_FILE" ]]; then
        identity="$MESH_IDENTITY_FILE"
    else
        [[ -n "${MESH_DOMAIN:-}" && -s "$identity" ]] || return 0
    fi
    if [[ "$encrypted" != "true" ]]; then
        log_warn "Backup is not encrypted — leaving the private-network identity out of it."
        return 0
    fi
    install -m 0600 "$identity" "$staging/mesh_identity.state" \
        || { log_warn "Could not capture the private-network identity."; return 0; }
    log_info "Private-network identity captured for restore."
}

# stage_mesh_identity <extracted_dir> — called by restore.sh.
stage_mesh_identity() {
    local src="$1/mesh_identity.state"
    # A later restore must not offer an identity from an earlier archive.
    rm -f "$MESH_IDENTITY_FILE" || return 1
    [[ -s "$src" ]] || return 0
    # Restoring data onto a box that is still signed in: it already is itself.
    if command -v tailscale >/dev/null 2>&1 \
        && [[ "$(tailscale status --json 2>/dev/null | jq -r '.BackendState // empty' 2>/dev/null)" == "Running" ]]; then
        log_info "This box is already on the private network — not staging the identity from the backup."
        return 0
    fi
    mkdir -p "$(dirname "$MESH_IDENTITY_FILE")"
    install -m 0600 "$src" "$MESH_IDENTITY_FILE" \
        || { log_warn "Could not stage the private-network identity."; return 0; }
    log_info "Private-network identity staged. Resume it from Connectivity → Remote access."
}

# resume_mesh_identity — the owner said the old box is gone. Root only.
resume_mesh_identity() {
    [[ -s "$MESH_IDENTITY_FILE" ]] || { log_warn "No private-network identity is staged."; return 1; }
    command -v tailscaled >/dev/null 2>&1 || { log_warn "tailscale is not installed."; return 1; }
    systemctl stop tailscaled || return 1
    mkdir -p "$(dirname "$MESH_STATE_FILE")" || return 1
    # Whatever this box was before stays recoverable by hand.
    if [[ -f "$MESH_STATE_FILE" ]]; then
        cp -a "$MESH_STATE_FILE" "${MESH_STATE_FILE}.before-resume" || return 1
    fi
    if ! install -m 0600 "$MESH_IDENTITY_FILE" "$MESH_STATE_FILE"; then
        log_warn "Could not put the identity in place."
        systemctl start tailscaled || true
        return 1
    fi
    if ! systemctl start tailscaled; then
        log_warn "tailscaled did not start."
        return 1
    fi
    # One copy of the key on disk, not two.
    rm -f "$MESH_IDENTITY_FILE"
    log_info "Private-network identity resumed."
}

OFFSITE_STATE_FILE="/var/lib/homebrain/offsite.json"
OFFSITE_LOCK_FILE="/var/run/homebrain-offsite.lock"
# Holds the PID of the running mirror, for readers that want to report "a
# mirror is in progress" (the dashboard's Off-site status line).
#
# Deliberately NOT the lock file: probing that with a real flock means briefly
# holding it, and a mirror starting in that window sees it taken, logs "already
# running" and returns success — a silently skipped off-site copy caused by
# looking at it. This file is only ever written by the mirror and read by
# everyone else. Lives in /var/run (tmpfs), so a reboot mid-mirror clears it
# instead of leaving a permanent phantom "syncing".
OFFSITE_RUN_FILE="/var/run/homebrain-offsite.running"

# Run the mirror under the off-site lock and record the outcome.
#
# Shared by backup.sh (right after a backup) and homebrain-offsite.timer (on
# boot and hourly). Both need identical locking and identical state-writing —
# the health check reads that state file, so two copies of this logic would
# eventually disagree about whether the off-site copy is healthy.
#
# Returns non-zero only when a mirror ran and failed; a skip because another
# mirror holds the lock is success.
offsite_mirror() {
    mkdir -p /var/lib/homebrain
    exec 201>"$OFFSITE_LOCK_FILE"
    if ! flock -n 201; then
        log_info "An off-site mirror is already running — leaving it to finish."
        return 0
    fi
    log_info "Mirroring backups off-site (${OFFSITE_TYPE:-unset})..."
    printf '%d\n' "$$" > "$OFFSITE_RUN_FILE" 2>/dev/null || true
    if offsite_sync; then
        rm -f "$OFFSITE_RUN_FILE" 2>/dev/null || true
        offsite_state_write true
        log_info "Off-site mirror complete."
        if [[ "${OFFSITE_ONLY:-false}" == "true" ]]; then offsite_drop_local; fi
        return 0
    fi
    rm -f "$OFFSITE_RUN_FILE" 2>/dev/null || true
    offsite_state_write false
    log_warn "OFF-SITE COPY FAILED — the local backup is fine; check the off-site settings on the Backup page."
    return 1
}

# OFFSITE_ONLY: delete each local full archive that the remote holds under the
# same name with the same size. Anything the remote cannot confirm stays.
# Under the backup lock: restore.sh holds it while it reads an archive that it
# fetched into this same directory. A busy lock leaves the job to the next run.
offsite_drop_local() {
    local listing size name
    exec 202>"${HOMEBRAIN_BACKUP_LOCK:-/var/run/homebrain-backup.lock}"
    flock -n 202 || { exec 202>&-; return 0; }
    listing=$(offsite_list 2>/dev/null) || listing="[]"
    while read -r size name; do
        jq -e --arg n "$name" --argjson s "$size" \
            'any(.[]; .Name == $n and .Size == $s)' <<<"$listing" >/dev/null 2>&1 || continue
        rm -f -- "$BACKUP_MOUNTDIR/$name"
        log_info "Removed the local copy of $name: it is off-site."
    done < <(find "$BACKUP_MOUNTDIR" -maxdepth 1 -type f \
        \( -name 'homebrain_backup*.tar.gz*' -o -name 'nextcloud_backup*.tar.gz*' \) \
        ! -name 'homebrain_backup_system_*' -printf '%s %f\n')
    exec 202>&-
}

# What is actually sitting on the remote, as
# {"fulls":N,"snapshots":N,"bytes":N,"newest":ModTime of the newest full}
# — or empty when the remote cannot be listed.
#
# Counted here rather than in the dashboard because /api/backup/offsite/status
# is polled while the Backup page is open, and its whole contract is that it
# costs a file read: making it list the remote would put a WAN round trip
# behind every poll. A mirror run is the only moment the answer changes, so
# that is where it gets recorded.
offsite_inventory() {
    local listing
    listing=$(offsite_list 2>/dev/null) || return 1
    jq -c '{
        fulls:     ([.[] | select(.Name | contains("_system_") | not)] | length),
        snapshots: ([.[] | select(.Name | contains("_system_"))]       | length),
        bytes:     ([.[].Size] | add // 0),
        newest:    ([.[] | select(.Name | contains("_system_") | not) | .ModTime] | max)
    }' <<<"$listing" 2>/dev/null
}

# Record the outcome of a mirror, refreshing the remote inventory when the
# remote is reachable enough to answer.
#
# A failed mirror usually means the remote is unreachable, so the inventory
# call fails too — in that case the previous one is carried forward instead of
# being overwritten with nothing. "What we last saw off-site" stays on screen
# through an outage, which is when the owner most wants to know it.
offsite_state_write() {
    local ok="$1" inv
    inv=$(offsite_inventory) || inv=""
    if [[ -z "$inv" && -r "$OFFSITE_STATE_FILE" ]]; then
        inv=$(jq -c '.inventory // empty' "$OFFSITE_STATE_FILE" 2>/dev/null)
    fi
    printf '{"ts": %d, "ok": %s, "inventory": %s}\n' \
        "$(date +%s)" "$ok" "${inv:-null}" > "${OFFSITE_STATE_FILE}.tmp" \
        && mv "${OFFSITE_STATE_FILE}.tmp" "$OFFSITE_STATE_FILE"
}

# HomeBrain archives on the remote, as rclone lsjson (Name/Size/ModTime).
# The dashboard renders this alongside the local list so the off-site copy is
# visible — and therefore restorable — without a shell.
offsite_list() {
    command -v rclone >/dev/null || { log_warn "rclone is not installed."; return 1; }
    offsite_env || return 1
    rclone lsjson "offsite:${OFFSITE_PATH:-homebrain-backups}" \
        --files-only --max-depth 1 \
        --include '/homebrain_backup*.tar.gz*' \
        --include '/nextcloud_backup*.tar.gz*'
}

# Pull exactly one archive down into $2. $1 is a bare filename, never a path:
# the include pattern is anchored so a crafted value cannot widen this into
# "fetch the entire remote", and the caller (restore.sh) basenames it first.
offsite_fetch() {
    local name="$1" dest="$2"
    command -v rclone >/dev/null || { log_warn "rclone is not installed."; return 1; }
    offsite_env || return 1
    rclone copy "offsite:${OFFSITE_PATH:-homebrain-backups}" "$dest" \
        --max-depth 1 --include "/${name}"
}

# Size in bytes of one remote archive, or empty if it isn't there. Used to
# refuse a fetch that would not fit — filling the root disk of a box the owner
# cannot SSH into is exactly the failure this phase exists to prevent.
offsite_size() {
    local name="$1"
    command -v rclone >/dev/null || return 1
    offsite_env || return 1
    rclone size "offsite:${OFFSITE_PATH:-homebrain-backups}" \
        --max-depth 1 --include "/${name}" --json 2>/dev/null \
        | jq -r 'select(.count > 0) | .bytes' 2>/dev/null
}
