#!/bin/bash
set -euo pipefail

# Load Common Library
SCRIPT_DIR="$(dirname "$(readlink -f "$0")")"
source "$SCRIPT_DIR/common.sh"
if [[ -f "${HOMEBRAIN_STATE_DIR:-/var/lib/homebrain}/nighttime.json" ]]; then
    python3 "$INSTALL_DIR/src/nighttime.py" wait-recovery || die "Nighttime recovery is still pending."
fi
hold_power_lock

# --- Configuration ---
LOCK_FILE="${HOMEBRAIN_BACKUP_LOCK:-/var/run/homebrain-backup.lock}"
BACKUP_LOG_FILE="$LOG_DIR/backup.log"
STRATEGY="full"
SKIP_OFFSITE="false"

# Parse Args
while [[ $# -gt 0 ]]; do
  case $1 in
    --strategy)
      STRATEGY="$2"
      shift 2
      ;;
    --skip-offsite)
      SKIP_OFFSITE="true"
      shift
      ;;
    *)
      shift
      ;;
  esac
done

# Redirect output to log file if not running interactively
if [ -t 1 ]; then
    : # Running in terminal, allow stdout
else
    exec >> "$BACKUP_LOG_FILE" 2>&1
fi

load_env

# --- Validation ---
: "${BACKUP_RETENTION:?BACKUP_RETENTION not set}"
: "${NEXTCLOUD_DATA_DIR:?NEXTCLOUD_DATA_DIR not set}"

# --- Locking ---
exec 200>"$LOCK_FILE"
flock -n 200 || die "Backup is already running."

# --- Staging and Cleanup ---
# Determine staging location. Use backup drive to avoid filling OS disk, 
# but ensure we have a fallback or cleaner error if mount fails.
STAGING_BASE="$BACKUP_MOUNTDIR"

# The assistant is paused while its files are copied, not stopped: a stop cuts
# off the reply it is writing, maybe the one that started this backup.
# `suspend` waits until it is idle and then holds new messages in their queue.
# If nobody resumes it, the pause ends by itself after two minutes.
OPENCLAW_PAUSE=""
pause_openclaw() {
    local out
    command -v openclaw &>/dev/null || return 0
    run_as_admin systemctl --user is-active --quiet openclaw-gateway || return 0
    log_info "Pausing the assistant (waits up to 2 minutes for a running reply)..."
    out=$(run_as_admin timeout 180 openclaw gateway suspend --wait 120 --json 2>&1) || true
    OPENCLAW_PAUSE=$(sed -n 's/.*"suspensionId": *"\([^"]*\)".*/\1/p' <<< "$out")
    [[ -n "$OPENCLAW_PAUSE" ]] && return 0
    out=$(grep -o '"message": *"[^"]*"' <<< "$out" || tail -c 300 <<< "$out")
    log_warn "The assistant could not be paused, so its files are copied while it runs: $(tr '\n' ' ' <<< "$out")"
}
# Fails if the pause had already ended.
resume_openclaw() {
    [[ -n "$OPENCLAW_PAUSE" ]] || return 0
    local out
    out=$(run_as_admin timeout 60 openclaw gateway resume "$OPENCLAW_PAUSE" --json 2>&1) || true
    OPENCLAW_PAUSE=""
    [[ "$out" =~ \"resumed\":\ *true ]]
}

# TRAP to ensure cleanup and maintenance mode is turned off on exit/error
cleanup() {
    log_info "Cleaning up..."
    set_maintenance_mode "--off"
    # HA is stopped only for its own snapshot. If we died in that window,
    # bring it back even when Nextcloud is still up (is_stack_running is
    # false whenever HA is down, but be explicit about the container we
    # stopped rather than gating on the whole stack).
    if [[ -n "${HA_CID:-}" ]]; then
        docker start "$HA_CID" >/dev/null 2>&1 || true
    fi
    # Vault is stopped for its snapshot. A signal in the dump-and-rsync
    # window must not leave the password manager down.
    if [[ -n "${VAULT_CID:-}" ]]; then
        docker start "$VAULT_CID" >/dev/null 2>&1 || true
    fi
    resume_openclaw || true

    # Remove staging directory safely
    if [[ -n "${STAGING_DIR:-}" && -d "$STAGING_DIR" ]]; then
        rm -rf "$STAGING_DIR"
        log_info "Staging directory removed."
    fi
    # A partial archive from a run that died mid-write. On success it has
    # already been renamed to its published name, so this is a no-op then.
    if [[ -n "${ARCHIVE_TMP:-}" ]]; then rm -f "$ARCHIVE_TMP"; fi
    # The envelope working dir holds the master password, the DEK and the
    # recovery wrap key. A signal between sealing and verifying must not leave
    # those three sitting in /tmp.
    if [[ -n "${SEAL_DIR:-}" ]]; then rm -rf "$SEAL_DIR"; fi

    rm -f "$LOCK_FILE"  # Ensure lock release
    log_info "Backup cleanup complete."
}
trap cleanup EXIT INT TERM

# Strategies:
#   full      — everything: NC data + DB + config + apps, HA, vault, OpenClaw
#   data_only — NC data + HA config + vault (DB + data dir) (no NC DB, no NC config)
#   system    — everything EXCEPT NC data (DB dumps, configs, vault, OpenClaw).
#               Small + fast; used by update.sh as the pre-update snapshot.
case "$STRATEGY" in
    full|data_only|system) ;;
    *) die "Unknown backup strategy: $STRATEGY" ;;
esac

# --- Main Logic ---
log_info "=== Starting Backup [Strategy: $STRATEGY]: $(date) ==="

# 1. Mount Check (shared with restore.sh — see common.sh:ensure_backup_dir)
ensure_backup_dir

# Ensure backup dir is writable
if [ ! -w "$BACKUP_MOUNTDIR" ]; then
    die "Backup mount point is read-only or inaccessible."
fi

# Partial archives from a run that died mid-write. We hold the backup lock, so
# no live run can own one. They are invisible to retention by design (see
# ARCHIVE_TMP below) — which is exactly what would let them sit on the drive
# forever. Swept before the space check so the room comes back first.
rm -f "$BACKUP_MOUNTDIR"/.homebrain_backup*.part
# Same argument for a rewrap (phrase regenerate) killed mid-copy: .hbk1_*.tmp
# is a full-size archive that no retention pattern matches, so it would sit on
# the drive forever.
rm -f "$BACKUP_MOUNTDIR"/.hbk1_*.tmp
# And for staging trees from a run that lost power, where the cleanup trap
# never ran. Each is a full plaintext copy — files, database dumps, the vault
# dump, instance secrets — sitting next to the encrypted archives, and nothing
# else ever removes it. The name is this script's own mktemp template.
find "$BACKUP_MOUNTDIR" -maxdepth 1 -type d -name 'staging_??????' -exec rm -rf {} +

# 2. Check Service Health (Required to identify volumes)
HA_CID=$(get_ha_cid)
NC_CID=$(get_nc_cid)
DB_CID=$(get_nc_db_cid)

if [[ -z "$HA_CID" ]]; then log_warn "Home Assistant container not found. Skipping HA backup."; fi

# 3. Disk Space Check
log_info "[1/6] Checking for sufficient disk space..."
# Check DB connectivity for size estimation
wait_for_healthy "db" 60 || die "Database is not healthy, cannot perform backup."
DB_CID=$(docker compose $(get_compose_args) ps -q db)

if [[ "$STRATEGY" == "system" ]]; then
    ESTIMATED_DATA_KB=0  # system snapshots skip the NC data tree
else
    ESTIMATED_DATA_KB=$(du -sk "$NEXTCLOUD_DATA_DIR" | awk '{print $1}')
fi
# Dynamically estimate DB size
ESTIMATED_DB_KB=$(docker exec "$DB_CID" mariadb -u "$MYSQL_USER" -p"$MYSQL_PASSWORD" -e "SELECT ROUND(SUM(data_length + index_length) / 1024) AS size_kb FROM information_schema.tables WHERE table_schema='$MYSQL_DATABASE';" 2>/dev/null | tail -1 || echo "102400")
ESTIMATED_CONFIG_KB=51200  # Conservative for config (50MB)
ESTIMATED_UNCOMPRESSED_KB=$((ESTIMATED_DATA_KB + ESTIMATED_DB_KB + ESTIMATED_CONFIG_KB))
# Peak: ~2.0x for staging + archive (assuming no compression; adjust multiplier if needed)
ESTIMATED_PEAK_KB=$((ESTIMATED_UNCOMPRESSED_KB * 2))
AVAILABLE_KB=$(df --output=avail "$BACKUP_MOUNTDIR" | tail -n1)

log_info "[INFO] Estimated uncompressed: $((ESTIMATED_UNCOMPRESSED_KB / 1024)) MB, Peak: $((ESTIMATED_PEAK_KB / 1024)) MB, Available: $((AVAILABLE_KB / 1024)) MB"

# Emergency Cleanup Loop
# Continuously delete oldest backups if space is insufficient, even beyond retention policy.
while [ "$AVAILABLE_KB" -lt "$ESTIMATED_PEAK_KB" ]; do
    log_warn "Insufficient space (Avail: $((AVAILABLE_KB/1024)) MB, Need: $((ESTIMATED_PEAK_KB/1024)) MB). searching for old backups to purge..."
    
    # Candidates exclude the newest archive by construction — see
    # common.sh:prunable_archives. Empty means we may not free any more space.
    mapfile -t PRUNABLE < <(prunable_archives "$BACKUP_MOUNTDIR")

    if [[ "${#PRUNABLE[@]}" -eq 0 ]]; then
        die "CRITICAL: Space is insufficient and only one backup remains. Refusing to delete the last known-good archive — free space on $BACKUP_MOUNTDIR or fit a larger drive."
    fi

    OLDEST_BACKUP="${PRUNABLE[0]}"

    log_info "Emergency Prune: Deleting $OLDEST_BACKUP to free space."
    rm -f "$OLDEST_BACKUP"
    sync # Ensure free space is updated in kernel
    
    # Refresh available space
    AVAILABLE_KB=$(df --output=avail "$BACKUP_MOUNTDIR" | tail -n1)
done

# 4. Prepare Staging
DATE="$(date +'%Y-%m-%d_%H-%M-%S')"
SUFFIX=""
if [[ "$STRATEGY" == "data_only" ]]; then SUFFIX="_data_only"; fi
if [[ "$STRATEGY" == "system" ]]; then SUFFIX="_system"; fi
STAGING_DIR=$(mktemp -d -p "$STAGING_BASE" staging_XXXXXX)
ARCHIVE_PATH="$BACKUP_MOUNTDIR/homebrain_backup${SUFFIX}_${DATE}.tar.gz"

# Encryption: on unless explicitly disabled. The body is GPG-symmetric with a
# random DEK; an HBK1 header wraps that DEK under the master password and,
# when RECOVERY_BACKUP_KEY is set, the recovery phrase. Restore accepts either
# secret. Legacy .gpg files (no HBK1 header) still open with the master
# password that encrypted them.
ENCRYPT=false
if [[ "${BACKUP_ENCRYPT:-true}" != "false" ]] && [[ -n "${MASTER_PASSWORD:-}" ]]; then
    ENCRYPT=true
    ARCHIVE_PATH="${ARCHIVE_PATH}.gpg"
elif [[ "${BACKUP_ENCRYPT:-true}" != "false" ]]; then
    log_warn "MASTER_PASSWORD not set — backup will NOT be encrypted."
fi

# Build under a name nothing recognises as a backup, publish by rename once the
# archive is written AND verified.
#
# Three readers scan this drive on their own schedule and match on the final
# name: the off-site mirror (common.sh:offsite_sync, hourly), local retention,
# and the dashboard's backup list. Writing straight to that name published a
# file that was still growing — an 89 GB full takes ~30 minutes to write, so an
# hourly mirror lands inside that window most weeks, and rclone rightly refuses
# a source whose size changes underneath it ("can't copy - source file is being
# updated"). That recorded a real off-site failure, and alerted, for a backup
# that was in fact fine. The same window let the dashboard offer a half-written
# archive as restorable. A rename is atomic: those readers now only ever see a
# finished, verified archive.
ARCHIVE_TMP="${BACKUP_MOUNTDIR}/.$(basename "$ARCHIVE_PATH").part"

mkdir -p "$STAGING_DIR/nc_data" "$STAGING_DIR/nc_apps" "$STAGING_DIR/nc_db" "$STAGING_DIR/nc_config" "$STAGING_DIR/ha_config"

# ── Portable instance secrets ───────────────────────────────────────────────
# These .env entries are NOT per-install identity (MASTER_PASSWORD,
# VAULT_ADMIN_TOKEN/NONCE etc. stay with the box). They are
# derivation keys whose value the user-facing data is bound to:
#
#   HOMEBRAIN_EMAIL_KEY    Fernet key used to encrypt every multi-account
#                          token at rest (email, HA, NC). Restoring the
#                          *_accounts.json files without this key onto a
#                          fresh instance would leave the user with
#                          undecryptable garbage — they'd have to re-enter
#                          every IMAP password and re-issue every HA LLAT.
#                          The key itself derives from MASTER_PASSWORD via
#                          PBKDF2, but since each install has a different
#                          master pw, the cross-install Fernet key MUST be
#                          carried with the encrypted blobs.
#
#   HOMEBRAIN_SELF_NONCE   Per-install nonce for the self-MCP bearer token
#                          derivation. Restoring it keeps the bearer stable
#                          across the migration (no functional impact
#                          either way — the dashboard re-derives on start
#                          — but quieter logs).
#
# Format: shell-sourceable, NOT a complete .env (we strip everything else).
INSTANCE_SECRETS_FILE="$STAGING_DIR/instance_secrets.env"
{
    [[ -n "${HOMEBRAIN_EMAIL_KEY:-}" ]] && echo "HOMEBRAIN_EMAIL_KEY=$(pad_fernet_key "$HOMEBRAIN_EMAIL_KEY")"
    [[ -n "${HOMEBRAIN_SELF_NONCE:-}" ]] && echo "HOMEBRAIN_SELF_NONCE=${HOMEBRAIN_SELF_NONCE}"
} > "$INSTANCE_SECRETS_FILE"
if [[ -s "$INSTANCE_SECRETS_FILE" ]]; then
    chmod 600 "$INSTANCE_SECRETS_FILE"
    log_info "Portable instance secrets captured for cross-instance restore."
else
    rm -f "$INSTANCE_SECRETS_FILE"
fi

# The box's place on the owner's private network (common.sh).
capture_mesh_identity "$STAGING_DIR" "$ENCRYPT"
# ── OpenClaw Config & Workspace ─────────────────────────────────────────────
# Before Nextcloud's maintenance mode, so that waiting for a reply to finish
# does not keep everyone's files offline.
if [[ "${HAS_GPU:-false}" == "true" ]]; then
    OPENCLAW_DIR="${HOMEBRAIN_HOME}/.openclaw"
    pause_openclaw

    # Always back up config file
    if [[ -f "${OPENCLAW_DIR}/openclaw.json" ]]; then
        mkdir -p "${STAGING_DIR}/openclaw_config"
        cp "${OPENCLAW_DIR}/openclaw.json" "${STAGING_DIR}/openclaw_config/"
        log_info "OpenClaw config backed up."
    else
        log_warn "OpenClaw config not found at ${OPENCLAW_DIR}/openclaw.json — skipping."
    fi

    # Integration credentials (HA accounts, NC accounts, email accounts,
    # Self bearer token, vault session, pending consent state). Mode 0600,
    # owned by homebrain — preserve perms on restore. Legacy *.token files
    # (ha.token, nextcloud.token, homebrain.token) are included too so a
    # box that has not yet been migrated still backs up cleanly; the
    # dashboard's first integration_status() call after restore folds them
    # into the new accounts store and deletes them.
    if compgen -G "${OPENCLAW_DIR}/*.token" > /dev/null \
        || compgen -G "${OPENCLAW_DIR}/*_accounts.json" > /dev/null \
        || [[ -f "${OPENCLAW_DIR}/pending_actions.json" ]] \
        || [[ -f "${OPENCLAW_DIR}/ha_watchers.json" ]] \
        || [[ -f "${OPENCLAW_DIR}/ha_watch_pings.json" ]] \
        || [[ -f "${OPENCLAW_DIR}/email_channel.json" ]] \
        || [[ -f "${OPENCLAW_DIR}/vault.session" ]]; then
        mkdir -p "${STAGING_DIR}/openclaw_integrations"
        for f in ha.token nextcloud.token homebrain.token vault.session \
                 ha_accounts.json nc_accounts.json email_accounts.json \
                 email_channel.json \
                 ha_watchers.json ha_watch_pings.json pending_actions.json; do
            [[ -f "${OPENCLAW_DIR}/${f}" ]] && cp -a "${OPENCLAW_DIR}/${f}" "${STAGING_DIR}/openclaw_integrations/"
        done
        log_info "OpenClaw integration credentials backed up."
    fi

    # Per-integration audit logs — last 30 days only, capped to keep the
    # archive bounded. The full log lives at /var/log/homebrain/.
    if compgen -G "/var/log/homebrain/mcp-*-audit.log" > /dev/null; then
        mkdir -p "${STAGING_DIR}/mcp_audit"
        for src in /var/log/homebrain/mcp-*-audit.log; do
            # Keep only entries newer than 30 days; if jq isn't available
            # fall back to a tail of the last 5000 lines.
            base=$(basename "$src")
            if command -v jq >/dev/null 2>&1; then
                cutoff=$(date -u -d '30 days ago' +%Y-%m-%dT%H:%M:%SZ 2>/dev/null \
                         || date -u -v-30d +%Y-%m-%dT%H:%M:%SZ 2>/dev/null || echo "")
                if [[ -n "$cutoff" ]]; then
                    jq -c --arg c "$cutoff" 'select(.ts >= $c)' "$src" \
                        > "${STAGING_DIR}/mcp_audit/${base}" 2>/dev/null \
                        || tail -n 5000 "$src" > "${STAGING_DIR}/mcp_audit/${base}"
                else
                    tail -n 5000 "$src" > "${STAGING_DIR}/mcp_audit/${base}"
                fi
            else
                tail -n 5000 "$src" > "${STAGING_DIR}/mcp_audit/${base}"
            fi
        done
        log_info "MCP audit logs backed up."
    fi

    # Workspace backup (opt-out: default true)
    if [[ "${BACKUP_OPENCLAW_WORKSPACE:-true}" == "true" ]]; then
        if [[ -d "${OPENCLAW_DIR}/workspace" ]]; then
            WS_SIZE=$(du -sm "${OPENCLAW_DIR}/workspace" 2>/dev/null | cut -f1)
            WS_WARN_MB="${BACKUP_OPENCLAW_SIZE_WARN_MB:-500}"
            if [[ -n "${WS_SIZE}" && "${WS_SIZE}" -gt "${WS_WARN_MB}" ]]; then
                log_warn "OpenClaw workspace is ${WS_SIZE} MB (threshold: ${WS_WARN_MB} MB). Consider enabling BACKUP_OPENCLAW_EXCLUDE_CACHES=true."
            fi
            RSYNC_EXCLUDES=()
            if [[ "${BACKUP_OPENCLAW_EXCLUDE_CACHES:-false}" == "true" ]]; then
                RSYNC_EXCLUDES+=(--exclude="cache/" --exclude="*.tmp")
            fi
            mkdir -p "${STAGING_DIR}/openclaw_workspace"
            rsync -a --quiet "${RSYNC_EXCLUDES[@]}" \
                "${OPENCLAW_DIR}/workspace/" "${STAGING_DIR}/openclaw_workspace/"
            # The household members' agents (src/household_agents.py).
            for ws in "${OPENCLAW_DIR}"/workspace-member-*/; do
                [[ -d "$ws" ]] || continue
                mkdir -p "${STAGING_DIR}/openclaw_members"
                rsync -a --quiet "${RSYNC_EXCLUDES[@]}" "${ws%/}" "${STAGING_DIR}/openclaw_members/"
            done
            log_info "OpenClaw workspace backed up (${WS_SIZE:-unknown} MB)."
        else
            log_warn "OpenClaw workspace directory not found — skipping."
        fi
    fi

    resume_openclaw || log_warn "The assistant's pause ended before all its files were copied."
fi

# 5. Stop Services / Enable Maintenance Mode
log_info "Preparing services..."

set_maintenance_mode "--on"

# 6. Database Dump (full + system)
if [[ "$STRATEGY" != "data_only" && -n "$DB_CID" ]]; then
    log_info "Dumping Nextcloud Database..."

    # Health check first
    docker run --rm \
        --network container:"$DB_CID" \
        -e MYSQL_PWD="$MYSQL_PASSWORD" \
        mysql:8 \
        mysqladmin -h 127.0.0.1 -u "$MYSQL_USER" ping >/dev/null || die "Database is not responding."

# Then dump (clean output)
    docker run --rm \
        --network container:"$DB_CID" \
        -e MYSQL_PWD="$MYSQL_PASSWORD" \
        mysql:8 \
        mysqldump --column-statistics=0 -h 127.0.0.1 -u "$MYSQL_USER" "$MYSQL_DATABASE" \
        > "$STAGING_DIR/nc_db/nextcloud.sql" || die "Database dump failed."

    # Verify dump is not empty
    if [ ! -s "$STAGING_DIR/nc_db/nextcloud.sql" ]; then
        die "Database dump created but file is empty. Backup aborted."
    fi
fi

# 6.5 Nextcloud Apps (full + system - To backup installed apps like Passwords)
if [[ "$STRATEGY" != "data_only" && -n "$NC_CID" ]]; then
    log_info "Syncing Nextcloud Custom User Apps..."

    # 1. Identify the volume mounted at /var/www/html
    NC_VOL=$(docker inspect "$NC_CID" --format '{{ range .Mounts }}{{ if eq .Destination "/var/www/html" }}{{ .Name }}{{ end }}{{ end }}')
    
    # 2. Backup only /custom_apps
    # We mount the whole html volume to /volume, then copy /volume/custom_apps
    docker run --rm -v "${NC_VOL}:/volume:ro" -v "$STAGING_DIR/nc_apps":/backup alpine \
        sh -c "if [ -d /volume/custom_apps ]; then cp -a /volume/custom_apps/. /backup/; fi" || die "NC Apps backup failed."
fi

# 7. Nextcloud Data (Rsync host path — skipped for system snapshots)
# The "replica" account holds another HomeBrain's off-site archives — backing
# those up again would double every backup with data the other box already owns.
if [[ "$STRATEGY" != "system" ]]; then
    log_info "Syncing Nextcloud Data..."
    rsync -a --delete --exclude=/replica/ "$NEXTCLOUD_DATA_DIR"/ "$STAGING_DIR/nc_data/" || die "NC Data Sync failed."
else
    rmdir "$STAGING_DIR/nc_data" 2>/dev/null || true
fi

# 8. Nextcloud Config (Helper Container - full + system)
if [[ "$STRATEGY" != "data_only" && -n "$NC_CID" ]]; then
    log_info "Syncing Nextcloud Config..."
    NC_VOL=$(docker inspect "$NC_CID" --format '{{ range .Mounts }}{{ if eq .Destination "/var/www/html" }}{{ .Name }}{{ end }}{{ end }}')
    docker run --rm -v "${NC_VOL}:/volume:ro" -v "$STAGING_DIR/nc_config":/backup alpine \
        sh -c "cp -a /volume/config/. /backup/" || die "NC Config backup failed."
fi

# 9. Home Assistant Config (Helper Container - All Strategies)
# Stop only for this copy. Holding HA down across the Nextcloud rsync (the old
# order) left it stopped for minutes, and a rotation's detached backup made
# that look like "change password and Home Assistant dies".
if [[ -n "$HA_CID" ]]; then
    log_info "Stopping Home Assistant for a consistent snapshot..."
    docker stop "$HA_CID"
    log_info "Syncing Home Assistant Config..."
    # We use --volumes-from because HA uses a named volume, not a bind mount.
    # The container is stopped; the volume is still mountable from its ID.
    if ! docker run --rm --volumes-from "$HA_CID" \
        -v "$STAGING_DIR/ha_config":/backup \
        alpine sh -c "cp -a /config/. /backup/"; then
        docker start "$HA_CID" >/dev/null 2>&1 || true
        die "HA Config backup failed."
    fi
    log_info "Restarting Home Assistant..."
    docker start "$HA_CID" || log_warn "Failed to restart Home Assistant — start it from the dashboard if it stays down."
fi

# Serialize only the vault/escrow snapshot, not the long Nextcloud copy,
# compression, verification or off-site upload. Refresh credentials after waiting.
mkdir -p "${HOMEBRAIN_STATE_DIR:-/var/lib/homebrain}"
exec 198>"${HOMEBRAIN_STATE_DIR:-/var/lib/homebrain}/accounts.lock"
flock 198 || die "Could not lock the vault snapshot."
export HOMEBRAIN_ACCOUNTS_LOCKED=1
load_env

# Owner linkage and any sealed rotation checkpoint travel with the vault snapshot.
"$(backup_crypto_python)" "$INSTALL_DIR/src/owner_vault.py" snapshot --directory "$STAGING_DIR" \
    || die "Could not capture owner vault linkage."

# Member vault-recovery escrow: ciphertext plus the wrap key that sealed it.
# The wrap file is 0600 and lives in staging only until tar+gpg; cleanup
# removes staging on every path, including signals.
ESCROW_SRC="/var/lib/homebrain/member_escrow.json"
if [[ -f "$ESCROW_SRC" && -n "${RECOVERY_BACKUP_KEY:-}" ]]; then
    cp "$ESCROW_SRC" "$STAGING_DIR/member_escrow.json" || die "Could not capture member vault escrow."
    chmod 600 "$STAGING_DIR/member_escrow.json"
    printf '%s' "$RECOVERY_BACKUP_KEY" > "$STAGING_DIR/member_escrow.wrap" \
        || die "Could not capture member vault escrow wrap key."
    chmod 600 "$STAGING_DIR/member_escrow.wrap"
    log_info "Member vault escrow captured for restore."
fi

# ── Vault (Vaultwarden) ─────────────────────────────────────────────────────
# Backup the vault DB + data dir. The rsa_key.* files inside the data dir are
# critical — losing them invalidates every active Bitwarden client session.
VAULT_CID=$(get_vault_cid 2>/dev/null || true)
if [[ "${VAULT_ENABLED:-true}" == "true" ]] && [[ -n "$VAULT_CID" ]]; then
    log_info "Stopping Vaultwarden for consistent backup..."
    docker stop "$VAULT_CID" >/dev/null 2>&1 || log_warn "Failed to stop vaultwarden (continuing)."

    if [[ -n "$DB_CID" ]] && [[ -n "${VAULT_DB_NAME:-}" ]] && [[ -n "${VAULT_DB_USER:-}" ]] && [[ -n "${VAULT_DB_PASSWORD:-}" ]]; then
        mkdir -p "$STAGING_DIR/vault_db"
        docker run --rm \
            --network container:"$DB_CID" \
            -e MYSQL_PWD="$VAULT_DB_PASSWORD" \
            mysql:8 \
            mysqldump --column-statistics=0 -h 127.0.0.1 -u "$VAULT_DB_USER" "$VAULT_DB_NAME" \
            > "$STAGING_DIR/vault_db/vaultwarden.sql" 2>/dev/null \
            || die "Vault DB dump failed."
        if [[ ! -s "$STAGING_DIR/vault_db/vaultwarden.sql" ]]; then
            die "Vault DB dump created but file is empty. Backup aborted."
        fi
    fi

    VAULT_DATA="${VAULT_DATA_DIR:-${HOMEBRAIN_HOME}/vault-data}"
    if [[ -d "$VAULT_DATA" ]]; then
        mkdir -p "$STAGING_DIR/vault_data"
        rsync -a "$VAULT_DATA"/ "$STAGING_DIR/vault_data/" || die "Vault data rsync failed."
        if [[ ! -f "$STAGING_DIR/vault_data/rsa_key.pem" ]] && [[ ! -f "$STAGING_DIR/vault_data/rsa_key.pkcs8.der" ]]; then
            log_warn "Vault rsa_key not present in archive — sessions may need re-login after restore."
        fi
    fi

    log_info "Restarting Vaultwarden..."
    docker start "$VAULT_CID" >/dev/null 2>&1 || log_warn "Failed to restart vaultwarden — start manually if needed."
fi

flock -u 198
exec 198>&-
unset HOMEBRAIN_ACCOUNTS_LOCKED

# 10. Restart Services
log_info "Resuming services..."
# `|| log_warn`: under set -e a Home Assistant that cannot start (its Zigbee
# stick is unplugged, so Docker refuses the device mapping) ended the backup
# here, after everything had been staged and before anything was archived.
if [[ -n "$HA_CID" ]]; then
    docker start "$HA_CID" || log_warn "Home Assistant did not restart — the backup continues."
fi
set_maintenance_mode "--off"

# 11. Compress (+ encrypt)
if [[ "$ENCRYPT" == "true" ]]; then
    log_info "Compressing + encrypting archive (AES256, HBK1 envelope)..."
    SEAL_DIR=$(mktemp -d)
    chmod 700 "$SEAL_DIR"
    MASTER_FILE="$SEAL_DIR/master"
    DEK_FILE="$SEAL_DIR/dek"
    HEADER_FILE="$SEAL_DIR/header"
    printf '%s' "$MASTER_PASSWORD" > "$MASTER_FILE"
    chmod 600 "$MASTER_FILE"
    SEAL_ARGS=(--master-file "$MASTER_FILE" --dek-file "$DEK_FILE" --header-file "$HEADER_FILE")
    if [[ -n "${RECOVERY_BACKUP_KEY:-}" && -n "${RECOVERY_BACKUP_SALT:-}" ]]; then
        printf '%s' "$RECOVERY_BACKUP_KEY" > "$SEAL_DIR/rk"
        printf '%s' "$RECOVERY_BACKUP_SALT" > "$SEAL_DIR/rs"
        chmod 600 "$SEAL_DIR/rk" "$SEAL_DIR/rs"
        SEAL_ARGS+=(--recovery-key-file "$SEAL_DIR/rk" --recovery-salt-file "$SEAL_DIR/rs")
    fi
    HB_PYTHON="$(backup_crypto_python)"
    "$HB_PYTHON" "$BACKUP_CRYPTO" seal "${SEAL_ARGS[@]}" \
        || die "Archive envelope seal failed — not publishing an unwrapped file."
    # Header first, then the GPG body streamed straight onto the end of it. The
    # archive is written ONCE, on the backup drive. Staging the body in $TMPDIR
    # and concatenating afterwards would put a second full-size copy on the OS
    # disk — which the space check above never measures (it only looks at
    # $BACKUP_MOUNTDIR) and which STAGING_BASE exists specifically to avoid.
    cat "$HEADER_FILE" > "$ARCHIVE_TMP" || die "Could not start the encrypted archive."
    tar -C "$STAGING_DIR" -cz . | gpg --batch --yes --symmetric \
        --cipher-algo AES256 --s2k-mode 3 --s2k-digest-algo SHA512 \
        --s2k-count 65011712 --compress-algo none \
        --passphrase-fd 3 3< "$DEK_FILE" >> "$ARCHIVE_TMP" \
        || die "Compression/encryption failed."
else
    log_info "Compressing archive (unencrypted — BACKUP_ENCRYPT=false)..."
    tar -C "$STAGING_DIR" -czf "$ARCHIVE_TMP" . || die "Compression failed."
fi
sync

# 12. Verify — read the whole archive back through the full decrypt/decompress
# pipeline. Catches truncated writes and bad sectors while the staging data
# still exists. Skippable for huge archives via BACKUP_VERIFY=false.
if [[ "${BACKUP_VERIFY:-true}" != "false" ]]; then
    log_info "Verifying archive integrity..."
    if [[ "$ENCRYPT" == "true" ]]; then
        # Read back the file we are about to publish, not a temp copy of the
        # body: catching truncated writes and bad sectors on the drive is the
        # entire point of this step.
        "$HB_PYTHON" "$BACKUP_CRYPTO" copy-body --archive "$ARCHIVE_TMP" \
            | gpg --batch --quiet --decrypt --passphrase-fd 3 3< "$DEK_FILE" \
            | tar -tz > /dev/null \
            || { rm -f "$ARCHIVE_TMP"; die "Archive verification FAILED — bad archive deleted."; }
    else
        tar -tzf "$ARCHIVE_TMP" > /dev/null \
            || { rm -f "$ARCHIVE_TMP"; die "Archive verification FAILED — bad archive deleted."; }
    fi
    log_info "Archive verified."
fi
# Shred the envelope secrets now rather than at exit: the off-site mirror below
# can run for hours, and the DEK opens the archive it is uploading.
if [[ -n "${SEAL_DIR:-}" ]]; then rm -rf "$SEAL_DIR"; SEAL_DIR=""; fi

# Publish. Before this rename the archive exists under no name the mirror,
# retention or the dashboard will match; after it, it is complete by
# construction. Deliberately after verification — a corrupt archive is deleted
# above and never becomes visible at all, where previously the mirror could
# already have started uploading one.
mv -f "$ARCHIVE_TMP" "$ARCHIVE_PATH" || die "Could not publish the finished archive."

# 13. Retention
log_info "Applying retention (Keep: $BACKUP_RETENTION)..."

# List all naming schemas (plain + .gpg), sort by time (newest first), skip
# first N, delete rest. Pre-update system snapshots are counted separately
# (keep 2) so update churn can never push real backups out of retention.
find "$BACKUP_MOUNTDIR" -maxdepth 1 -type f \( -name "homebrain_backup*.tar.gz*" -o -name "nextcloud_backup*.tar.gz*" \) ! -name "homebrain_backup_system_*" -printf "%T@ %p\n" | \
    sort -rn | \
    awk -v keep="$BACKUP_RETENTION" 'NR > keep {print $2}' | \
    xargs -r rm --

find "$BACKUP_MOUNTDIR" -maxdepth 1 -type f -name "homebrain_backup_system_*.tar.gz*" -printf "%T@ %p\n" | \
    sort -rn | \
    awk 'NR > 2 {print $2}' | \
    xargs -r rm --

log_info "=== Backup Complete: $ARCHIVE_PATH ==="

# 14. Off-site mirror (optional). Deliberately AFTER the Complete marker: the
# local backup is done, and a slow WAN upload must not make this run look
# failed or stuck to the health check. Failure is non-fatal — it is recorded
# in a state file the health check reads, and warned about here.
# --skip-offsite exists for callers that hold the box hostage while this
# script runs — update.sh's pre-update snapshot would otherwise block the
# whole update behind a multi-hour WAN mirror. The scheduled backup mirrors.
if [[ "${OFFSITE_ENABLED:-false}" == "true" && "$SKIP_OFFSITE" != "true" ]]; then
    # Release the BACKUP lock before uploading. The local backup is finished;
    # everything below is a WAN transfer that can run for tens of hours on a
    # home uplink with multi-GB archives. Holding the backup lock for that long
    # blocks the next scheduled backup and makes update.sh's pre-update
    # snapshot fail — which is why --skip-offsite had to exist at all.
    # offsite_mirror takes its own lock, so two mirrors still cannot overlap.
    flock -u 200 2>/dev/null || true
    offsite_mirror || true
fi
# Lock file removed by trap
