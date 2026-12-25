#!/bin/bash
set -euo pipefail

# =============================================================================
# HomeBrain Nuclear Reset (Factory Wipe)
# =============================================================================
# This script performs a complete, irreversible factory reset of the device.
# It is ONLY ever invoked by the HomeBrain manager after strict confirmation.
#
# What it does:
#   - Stops all services cleanly
#   - Destroys ALL Docker named volumes
#   - Wipes all user data (Nextcloud, HA, Vault, OpenClaw workspace, tokens, etc.)
#   - Removes the AI services, so the setup wizard installs them again
#   - Optionally wipes AI models (default) and/or AI runtime binaries
#   - Deletes the logs of the previous owner
#   - Deletes .env, .secret_key, and all setup markers
#   - Reboots the device back into the first-boot setup wizard, which mints the
#     new master password and recovery phrase (see app.py:start_setup)
#
# What it NEVER touches:
#   - /mnt/backup and its fstab entry
#   - Factory config (FACTORY_PASSWORD)
#   - The /opt/homebrain application code itself
#   - GPU hardening (udev, modprobe, kernel params)
#
# Safety:
#   - Must be run as root
#   - Uses a lock file
#   - Is designed to be re-runnable after power loss (best-effort idempotency)
#   - Writes progress to the standard task status file
#
# =============================================================================

SCRIPT_DIR="$(dirname "$(readlink -f "$0")")"
source "$SCRIPT_DIR/common.sh"
hold_power_lock

# Load .env to get correct data paths (NEXTCLOUD_DATA_DIR, VAULT_DATA_DIR, etc.)
# On re-run after power loss .env may already be deleted — that's fine, defaults apply.
# Do not `source` the file: unquoted `$argon2id$…` aborts under set -u.
if [[ -f "$ENV_FILE" ]]; then
    export_env_file "$ENV_FILE" || true
fi

LOCK_FILE="/var/run/homebrain-nuclear-reset.lock"
STATUS_FILE="/tmp/homebrain_task_status.json"
LOG_FILE="$LOG_DIR/nuclear_reset.log"

# --- Helpers -----------------------------------------------------------

log() {
    echo "[NUCLEAR] $1" | tee -a "$LOG_FILE" >&2
}

write_status() {
    local status="$1"
    local message="$2"
    cat > "$STATUS_FILE" <<EOF
{"status": "$status", "message": "$message", "log_type": "setup"}
EOF
    chmod 644 "$STATUS_FILE" 2>/dev/null || true
}

die() {
    log "FATAL: $1"
    write_status "error" "Nuclear reset failed: $1"
    rm -f "$LOCK_FILE"
    exit 1
}

# --- Argument Parsing (from manager) -----------------------------------

WIPE_AI_MODELS="${1:-true}"
WIPE_AI_RUNTIME="${2:-false}"

# --- Pre-flight --------------------------------------------------------

if [[ $EUID -ne 0 ]]; then
    die "Must be run as root"
fi

exec 200>"$LOCK_FILE"
flock -n 200 || die "Another nuclear reset is already running."

mkdir -p "$LOG_DIR"
echo "=== NUCLEAR RESET STARTED $(date -Iseconds) ===" > "$LOG_FILE"
log "Wipe AI models: $WIPE_AI_MODELS | Wipe AI runtime: $WIPE_AI_RUNTIME"

# The wizard this reset reboots into is opened with the factory password and
# nothing else. A box that has lost it (updates before 5772121 deleted
# factory_config.txt on x86) would wipe itself into a login nobody can pass.
# Mint one, keep it where provision.sh keeps it, and say it wherever the owner
# can still read it: the reset log and the final status message.
FACTORY_CONFIG="/opt/homebrain/factory_config.txt"
[[ -d /boot/firmware ]] && FACTORY_CONFIG="/boot/firmware/factory_config.txt"
NEW_FACTORY_PASS=""
if ! grep -q '^FACTORY_PASSWORD=.' "$FACTORY_CONFIG" 2>/dev/null; then
    # `|| true`: head closes the pipe early and pipefail would report tr's SIGPIPE.
    NEW_FACTORY_PASS="$(tr -dc 'A-Za-z0-9' </dev/urandom | head -c 16 || true)"
    [[ ${#NEW_FACTORY_PASS} -eq 16 ]] || die "Could not generate a factory password."
    [[ -f "$FACTORY_CONFIG" ]] && sed -i '/^FACTORY_PASSWORD=/d' "$FACTORY_CONFIG"
    echo "FACTORY_PASSWORD=${NEW_FACTORY_PASS}" >> "$FACTORY_CONFIG"
    chmod 600 "$FACTORY_CONFIG"
    log "No factory password on this box. GENERATED FACTORY PASSWORD: ${NEW_FACTORY_PASS}"
    log "Record it — it opens the setup wizard after the reboot."
fi

write_status "running" "Nuclear reset in progress — stopping services..."

# --- 1. Clean shutdown -------------------------------------------------

# Whatever still runs writes its files back after the wipe below.
log "Stopping AI setup, watchers and media jobs..."
systemctl stop homebrain-ai-setup homebrain-ha-watch homebrain-email-watch \
    homebrain-media homebrain-picture homebrain-video 2>/dev/null || true

# The gateway is a user unit: without the runtime dir systemctl cannot reach it.
# Left enabled, it starts after the reboot and writes a stub openclaw.json,
# which the next AI setup would keep instead of seeding our own.
log "Stopping OpenClaw daemon (if running)..."
sudo -u homebrain XDG_RUNTIME_DIR="/run/user/$(id -u homebrain)" \
    systemctl --user disable --now openclaw-gateway 2>/dev/null || true
pkill -x "openclaw" 2>/dev/null || true

log "Stopping llama-server and whisper-server..."
systemctl stop llama-server whisper-server whisper-proxy 2>/dev/null || true
systemctl disable llama-server whisper-server whisper-proxy 2>/dev/null || true

# --- 2. Tear the whole project down, volumes and all -------------------

write_status "running" "Nuclear reset in progress — destroying volumes..."

# Profile-gated services (proton-bridge, camofox) are invisible to a plain
# `down`: Compose only acts on profiles that are currently active. A factory
# wipe has to mean nothing survives, so ask Compose for every profile it knows
# about and take the entire project down in one pass.
compose_args=(-f "$COMPOSE_FILE")
[[ -f "$ENV_FILE" ]] && compose_args+=(--env-file "$ENV_FILE")
while read -r profile; do
    [[ -n "$profile" ]] && compose_args+=(--profile "$profile")
done < <(docker compose -f "$COMPOSE_FILE" config --profiles 2>/dev/null || true)

log "Stopping Docker stack (all profiles) and destroying volumes..."
docker compose "${compose_args[@]}" down -v --remove-orphans 2>/dev/null || true

# A container whose service was renamed or dropped from the compose file is not
# reachable through `down` at any profile setting. This project's service list
# has churned across releases, so sweep anything still carrying the project
# label — a factory wipe has to mean nothing survives.
project="${COMPOSE_PROJECT_NAME:-$(basename "$(dirname "$COMPOSE_FILE")")}"
leftover=$(docker ps -aq --filter "label=com.docker.compose.project=${project}" 2>/dev/null || true)
if [[ -n "$leftover" ]]; then
    log "Removing $(echo "$leftover" | wc -l) leftover container(s) from project '${project}'..."
    echo "$leftover" | xargs docker rm -f 2>/dev/null || true
fi

# The private network (src/mesh.py) is a host service, so nothing above
# touches it. Left signed in, a wiped box would still publish whatever comes
# up on its ports — to the owner's network, and to the internet where a public
# address was on.
if command -v tailscale >/dev/null 2>&1; then
    log "Signing out of the private network..."
    tailscale serve reset 2>/dev/null || true
    tailscale logout 2>/dev/null || true
fi

# --- 3. Wipe host user data (the nuclear part) -------------------------

write_status "running" "Nuclear reset in progress — wiping user data..."

log "Wiping Nextcloud data..."
NC_DATA="${NEXTCLOUD_DATA_DIR:-/home/homebrain/nextcloud-data}"
rm -rf -- "$NC_DATA" 2>/dev/null || true

# A files drive is not preserved the way the backup drive is: its contents were
# just destroyed, so keeping the mount keeps nothing. Leaving the fstab entry
# behind gives a "factory" box a drive mounted at a path the fresh .env does
# not reference — an orphan the owner has no way to interpret. Unmount it and
# forget it; Storage will offer the bare drive again.
if mountpoint -q "$NC_DATA"; then
    log "Releasing files drive at $NC_DATA"
    umount "$NC_DATA" 2>/dev/null || umount -l "$NC_DATA" 2>/dev/null || true
    sed -i "\|[[:space:]]${NC_DATA}[[:space:]]|d" /etc/fstab
fi

log "Wiping Vault data..."
rm -rf -- "${VAULT_DATA_DIR:-/home/homebrain/vault-data}" 2>/dev/null || true

# .update-captures: copies of its database and credentials that OpenClaw keeps
# beside its folder when it migrates. llama-prompt-cache: past conversations.
log "Wiping OpenClaw workspace, tokens, MCP state, and cached conversations..."
HB_HOME="${HOMEBRAIN_HOME:-/home/homebrain}"
rm -rf -- "$HB_HOME/.openclaw" "$HB_HOME/.openclaw.update-captures" \
    "$HB_HOME/ai-runtime/llama-prompt-cache" 2>/dev/null || true

log "Wiping generated pictures and videos..."
find "$HB_HOME/pictures" "$HB_HOME/videos" "$HB_HOME/ComfyUI/output" \
    -mindepth 1 -delete 2>/dev/null || true
rm -f -- "$HB_HOME/picture-comfy.log" "$HB_HOME/video-comfy.log" 2>/dev/null || true

# ai_stack_installed (common.sh) takes the openclaw command plus the llama unit
# for a working install, and the wizard then skips the AI. Remove both, and the
# units that belong to them; the setup writes them again.
log "Removing the AI services..."
rm -rf /etc/systemd/system/{llama-server,whisper-server,whisper-proxy}.service{,.d}
rm -rf -- "$HB_HOME"/.config/systemd/user/openclaw-gateway.service*
npm uninstall -g openclaw >/dev/null 2>&1 || true
systemctl daemon-reload 2>/dev/null || true

if [[ "$WIPE_AI_MODELS" == "true" ]]; then
    log "Wiping AI models (as requested)..."
    rm -rf -- "${HOMEBRAIN_HOME:-/home/homebrain}/models" 2>/dev/null || true
else
    log "Preserving AI models (user opted out)."
fi

if [[ "$WIPE_AI_RUNTIME" == "true" ]]; then
    log "Wiping AI runtime binaries (as requested)..."
    rm -rf -- "${HOMEBRAIN_HOME:-/home/homebrain}/ai-runtime" 2>/dev/null || true
else
    log "Preserving AI runtime binaries (default)."
fi

# --- 4. Erase all runtime configuration & markers ----------------------

write_status "running" "Nuclear reset in progress — erasing configuration..."

log "Removing .env, .secret_key, and all setup state..."
if [[ -f "${HOMEBRAIN_STATE_DIR:-/var/lib/homebrain}/nighttime.json" ]]; then
    python3 "$INSTALL_DIR/src/nighttime.py" reset || die "Could not clear nighttime wake settings."
fi
rm -f "$ENV_FILE" 2>/dev/null || true
rm -f "$INSTALL_DIR/.secret_key" 2>/dev/null || true
rm -f "$INSTALL_DIR/.setup_complete" 2>/dev/null || true
rm -f "$INSTALL_DIR/.setup_started" 2>/dev/null || true
rm -f "$INSTALL_DIR/install_creds.json" 2>/dev/null || true
rm -f "$INSTALL_DIR/.install_creds_staging" 2>/dev/null || true
rm -f "$INSTALL_DIR/.first_boot_update_done" 2>/dev/null || true
rm -f "$INSTALL_DIR/.ai_setup_state" 2>/dev/null || true
rm -f "$INSTALL_DIR/docker-compose.override.yml" 2>/dev/null || true
# Survived a reset and made the next fresh install describe itself as a restore
# in the wizard, naming an archive from the box that no longer exists.
rm -f "$INSTALL_DIR/.restoring" 2>/dev/null || true
rm -f /var/lib/homebrain/member_escrow.json 2>/dev/null || true
rm -f /var/lib/homebrain/member_escrow.wrap 2>/dev/null || true
rm -f "${HOMEBRAIN_STATE_DIR:-/var/lib/homebrain}"/briefing{,_state}.json
rm -f /var/lib/homebrain/activation.json 2>/dev/null || true
rm -f /var/lib/homebrain/mesh_identity.state 2>/dev/null || true
rm -f /var/lib/homebrain/mesh_denied.json 2>/dev/null || true
rm -f /var/lib/tailscale/tailscaled.state.before-resume 2>/dev/null || true
# The rest of the state folder: media jobs with their prompts, watcher and
# health state, the owner's vault record. Locks may be held, gpu-recover.* is
# about the hardware, and the other two are written fresh by this script.
find /var/lib/homebrain -mindepth 1 -maxdepth 1 ! -name '*.lock' ! -name 'gpu-recover.*' \
    ! -name nighttime.json ! -name backup_epoch.json -exec rm -rf {} + 2>/dev/null || true

# The audit logs record what the assistant did for the owner, and its journal
# (copied to syslog) the rest. This reset's own log stays. The pause lets the
# rotated journal files age past the 1 s that --vacuum-time keeps.
log "Deleting logs..."
find "$LOG_DIR" -type f ! -name "$(basename "$LOG_FILE")" -delete 2>/dev/null || true
rm -f /var/log/syslog* 2>/dev/null || true
journalctl --rotate 2>/dev/null || true
sleep 2
journalctl --vacuum-time=1s 2>/dev/null || true

log "Removing backup cron..."
rm -f /etc/cron.d/homebrain-backup 2>/dev/null || true

# Caddy is the only door to the wizard: gunicorn on :8000 answers loopback and
# the Docker bridge only (manager_firewall.sh), and the `down` above took Caddy
# with everything else. Without this the box reboots into a setup wizard that
# nothing on the LAN can reach. Same bring-up as provision.sh.
log "Restarting the LAN edge so the setup wizard is reachable..."
_lan_ip="$(hostname -I 2>/dev/null | awk '{print $1}')"
( cd "$INSTALL_DIR" && VAULT_LAN_IP="${_lan_ip:-127.0.0.2}" \
    docker compose -f "$COMPOSE_FILE" up -d --no-deps caddy ) 2>/dev/null \
    || log "WARNING: Caddy did not start — the wizard will not be reachable on the LAN."

# --- 5. Final cleanup & reboot -----------------------------------------
#
# Deliberately no credentials are minted here. This script used to generate a
# password and write install_creds.json "for the standard handover flow", but
# nothing downstream ever consumed it: .env is deleted just above, so that
# password was applied to no service, and no recovery phrase existed alongside
# it. index() shows the handover page whenever install_creds.json is present,
# so the operator was handed a master password that unlocked nothing and — once
# the .txt download shipped — could save it to disk as a recovery sheet. Worse,
# cleanup_credentials() refuses to clear that page until cloud registration
# completes, wedging a freshly wiped box on a screen full of fiction.
#
# The setup wizard is the single place that mints a master password and its
# recovery phrase (app.py:start_setup) and applies them to every service. With
# .env and .setup_complete gone, the reboot below lands on exactly that wizard.

# Every archive on this box was encrypted with the master password that was in
# use when it was made, and the wizard is about to mint a brand-new one. That
# is the same boundary rotate_master_password.sh records, and for the same
# reason: without it the dashboard lists pre-reset archives as though the
# current password opens them, and the owner discovers otherwise in a
# passphrase prompt with nothing to type. The archives themselves are kept —
# restoring one is the whole point of surviving a reset.
mkdir -p /var/lib/homebrain
EPOCH_FILE="/var/lib/homebrain/backup_epoch.json"
printf '{"ts": %d, "rotated_at": "%s"}\n' \
    "$(date +%s)" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" > "${EPOCH_FILE}.tmp" \
    && mv "${EPOCH_FILE}.tmp" "$EPOCH_FILE"
log "Backup epoch recorded — existing archives need the pre-reset password."

if [[ -n "$NEW_FACTORY_PASS" ]]; then
    write_status "success" "Nuclear reset complete. Rebooting now. Log in to the setup wizard with this new factory password: ${NEW_FACTORY_PASS}"
else
    write_status "success" "Nuclear reset complete. Rebooting now..."
fi

log "Syncing disks..."
sync

log "=== NUCLEAR RESET COMPLETE — REBOOTING IN 5 SECONDS ==="
sleep 5

rm -f "$LOCK_FILE"

reboot
