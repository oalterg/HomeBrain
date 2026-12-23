#!/bin/bash
set -euo pipefail

# Load Common Library
SCRIPT_DIR="$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")"
source "$SCRIPT_DIR/common.sh"

# --- Version Management ---

load_versions() {
    local versions_file="${SCRIPT_DIR}/../config/versions.json"
    if ! command -v jq >/dev/null 2>&1; then
        log_info "Installing jq..."
        export DEBIAN_FRONTEND=noninteractive
        apt-get install -y jq -qq
    fi
    [[ -f "$versions_file" ]] || die "versions.json not found at $versions_file"
    LLAMA_TAG=$(jq -r '.llama_cpp.tag' "$versions_file")
    WHISPER_GIT_REF=$(jq -r '.whisper_cpp.git_ref // "master"' "$versions_file")
    OPENCLAW_VERSION=$(jq -r '.openclaw.version' "$versions_file")
    SEARXNG_PLUGIN_VERSION=$(jq -r '.openclaw.searxng_plugin // empty' "$versions_file")
    export LLAMA_TAG WHISPER_GIT_REF OPENCLAW_VERSION SEARXNG_PLUGIN_VERSION
}

# How llama.cpp is obtained on this platform. Echoes
# "prebuilt<TAB><url><TAB><ref>" or "source<TAB><cmake_flags><TAB><ref>";
# returns 1 when the platform is unsupported. A source recipe may pin its own
# git_ref (the SYCL build tracks llama.cpp master); otherwise the ref is the
# shared llama_cpp.tag.
#
# Order: the exact platform tag's prebuilt asset, then its source recipe, then
# the Vulkan build for this architecture as a universal fallback — NVIDIA ships
# a Vulkan ICD too, so a CUDA box with no recipe still gets a working binary
# rather than a failed provision.
_resolve_llama_source() {
    local versions_file="${SCRIPT_DIR}/../config/versions.json"
    local url flags ref
    url=$(jq -r --arg t "$HB_PLATFORM_TAG" '.llama_cpp.assets[$t] // empty' "$versions_file" 2>/dev/null)
    if [[ -n "$url" ]]; then
        printf 'prebuilt\t%s\t%s\n' "$url" "$LLAMA_TAG"
        return 0
    fi
    flags=$(jq -r --arg t "$HB_PLATFORM_TAG" '.llama_cpp.source_build[$t].cmake_flags // empty' "$versions_file" 2>/dev/null)
    if [[ -n "$flags" ]]; then
        ref=$(llama_source_build_id "$versions_file" "$HB_PLATFORM_TAG") || return 1
        [[ -n "$ref" ]] || ref="$LLAMA_TAG"
        printf 'source\t%s\t%s\n' "$flags" "$ref"
        return 0
    fi
    url=$(jq -r --arg t "${HB_ARCH}-vulkan" '.llama_cpp.assets[$t] // empty' "$versions_file" 2>/dev/null)
    if [[ -n "$url" ]]; then
        log_warn "No llama.cpp build pinned for '${HB_PLATFORM_TAG}'; using the ${HB_ARCH}-vulkan build instead. Inference will work but will not use the ${HB_GPU_BACKEND} backend."
        printf 'prebuilt\t%s\t%s\n' "$url" "$LLAMA_TAG"
        return 0
    fi
    return 1
}

get_installed_versions_file() {
    echo "/opt/homebrain/.installed_versions.json"
}

update_installed_version() {
    local key="$1" value="$2"
    local file
    file=$(get_installed_versions_file)
    [[ -f "$file" ]] || echo '{}' > "$file"
    local tmp
    tmp=$(mktemp)
    jq --arg val "$value" "$key = \$val" "$file" > "$tmp" && mv "$tmp" "$file"
}

# Global Config
VSFTPD_CONF="/etc/vsftpd.conf"
FTP_PASSWD_FILE="/etc/vsftpd/ftppasswd"
USER_CONFIG_DIR="/etc/vsftpd/user_conf"
# Boot config path detection (filesystem-based)
if [[ -d "/boot/firmware" ]]; then
    BOOT_CONFIG="/boot/firmware/config.txt"
else
    BOOT_CONFIG=""
fi
WATCHDOG_CONF="/etc/watchdog.conf"
NC_CRON_FILE="/etc/cron.d/nextcloud-cron"

# --- Helper: Configure Watchdog (Pi 5 only) ---
configure_watchdog() {
    if [[ ! -f "$BOOT_CONFIG" ]]; then
        log_info "Watchdog configuration is Pi-specific. Skipping on non-Pi platform."
        return 0
    fi

    local action="$1" # enable | disable

    if [[ "$action" == "enable" ]]; then
        log_info "Enabling System Watchdog..."
        
        # 1. Boot Config (Idempotent)
        if ! grep -q "^dtparam=watchdog=on" "$BOOT_CONFIG"; then
            # Ensure we don't append to a line without newline
            sed -i '$a dtparam=watchdog=on' "$BOOT_CONFIG"
            log_info "Added dtparam=watchdog=on to config.txt"
        fi

        # 2. Install Package
        if ! dpkg -s watchdog >/dev/null 2>&1; then
            export DEBIAN_FRONTEND=noninteractive
            apt-get update -qq && apt-get install -y -qq watchdog
        fi

        # 3. Configure Service
        if [[ -f "$WATCHDOG_CONF" ]]; then
            sed -i 's/^#watchdog-device/watchdog-device/' "$WATCHDOG_CONF"
            sed -i 's/^#max-load-1/max-load-1/' "$WATCHDOG_CONF"
            # Ensure critical settings
            if ! grep -q "watchdog-timeout" "$WATCHDOG_CONF"; then
                echo "watchdog-timeout = 15" >> "$WATCHDOG_CONF"
            fi
        fi

        # 4. Enable Service
        systemctl enable --now watchdog
        log_info "Watchdog enabled and started."

    elif [[ "$action" == "disable" ]]; then
        log_info "Disabling System Watchdog..."
        systemctl disable --now watchdog
        # We generally leave the boot config alone to avoid reboot friction, 
        # but stopping the service is sufficient.
    fi
}

# --- Helper: Configure Nextcloud Cron ---
configure_nc_cron() {
    local nc_cid=$(get_nc_cid)
    if [[ -z "$nc_cid" ]]; then die "Nextcloud container not running."; fi

    log_info "Configuring Nextcloud system cron..."
    
    # 1. Set mode in Nextcloud
    docker exec -u www-data "$nc_cid" php occ background:cron || true

    # 2. Write System Cron file
    # Uses dynamic container ID lookup inside the cron command for robustness across restarts
    cat > "$NC_CRON_FILE" <<EOF
# Generated by HomeBrain Manager
*/5 * * * * root docker exec -u www-data \$(docker compose -f $COMPOSE_FILE ps -q nextcloud) php cron.php > /dev/null 2>&1
EOF
    chmod 644 "$NC_CRON_FILE"
    systemctl restart cron
    
    log_info "Nextcloud cron configured."
}

# --- Helper: Configure PCIe Speed (Pi 5 only) ---
configure_pci_speed() {
    if [[ ! -f "$BOOT_CONFIG" ]]; then
        log_info "PCIe configuration is Pi-specific. Skipping on non-Pi platform."
        return 0
    fi

    local speed="$1" # gen2 | gen3

    if [[ "$speed" == "gen3" ]]; then
        log_info "Enabling PCIe Gen 3.0 speeds..."
        if ! grep -q "^dtparam=pciex1_gen=3" "$BOOT_CONFIG"; then
             sed -i '$a dtparam=pciex1_gen=3' "$BOOT_CONFIG"
             log_info "Gen 3 enabled. Reboot required."
        fi
    else
        log_info "Reverting to PCIe Gen 2.0 (Default)..."
        sed -i '/^dtparam=pciex1_gen=3/d' "$BOOT_CONFIG"
    fi
}

# --- Status Checks (JSON Output) ---
get_system_config_status() {
    load_env

    # Watchdog & PCIe (Pi-only)
    local wd_status="unsupported"
    local pci_status="unsupported"
    if [[ -f "$BOOT_CONFIG" ]]; then
        wd_status="disabled"
        if systemctl is-active --quiet watchdog; then wd_status="enabled"; fi
        pci_status="gen2"
        if grep -q "^dtparam=pciex1_gen=3" "$BOOT_CONFIG" 2>/dev/null; then pci_status="gen3"; fi
    fi

    # NC Cron
    local cron_status="unknown"
    local nc_cid=$(get_nc_cid)
    if [[ -n "$nc_cid" ]]; then
        cron_status=$(docker exec -u www-data "$nc_cid" php occ config:app:get core backgroundjobs_mode 2>/dev/null || echo "unknown")
    fi

    # llama-server (inference engine) — platform-aware binary path
    local llama_status="not_installed"
    local llama_bin
    llama_bin=$(get_llama_bin_path)
    if [[ -f "$llama_bin" ]]; then
        if systemctl is-active --quiet llama-server 2>/dev/null; then
            if curl -sf --max-time 3 http://127.0.0.1:8001/health >/dev/null 2>&1; then
                llama_status="running"
            else
                llama_status="starting"
            fi
        else
            llama_status="disabled"
        fi
    fi

    # OpenClaw AI (system service managed by openclaw daemon).
    # Avoid invoking the openclaw CLI here — it spawns Node (~1.5 s per call)
    # and `gateway status` reports unit-registered state, not actual process
    # health. The setup_openclaw verify loop (PR #24) already settled on the
    # cheap, accurate signal: systemd unit is-active + TCP port bound.
    local ai_status="not_installed"
    if command -v openclaw >/dev/null 2>&1; then
        ai_status="disabled"
        if run_as_admin systemctl --user is-active --quiet openclaw-gateway 2>/dev/null; then
            if (exec 3<>/dev/tcp/127.0.0.1/${OPENCLAW_PORT:-18789}) 2>/dev/null; then
                exec 3<&- 3>&-
                ai_status="running"
            else
                ai_status="starting"
            fi
        fi
    fi

    # whisper-server + proxy (speech-to-text)
    local whisper_status="not_installed"
    if [[ -x "${HOMEBRAIN_HOME}/ai-runtime/whisper-server/whisper-server" ]]; then
        if systemctl is-active --quiet whisper-server 2>/dev/null \
           && systemctl is-active --quiet whisper-proxy 2>/dev/null; then
            whisper_status="running"
        else
            whisper_status="stopped"
        fi
    fi

    # Unattended setup has neither binary for a long time. The state file is
    # the signal until setup_ai finishes and removes it. A failure only
    # relabels a component that is still absent, so a llama unit that did
    # come up stays "disabled" or "running" while OpenClaw shows failed.
    local ai_setup_state=""
    if [[ -f "${INSTALL_DIR}/.ai_setup_state" ]]; then
        ai_setup_state=$(tr -d '[:space:]' < "${INSTALL_DIR}/.ai_setup_state" 2>/dev/null || true)
    fi
    case "$ai_setup_state" in
        running)
            llama_status="installing"
            ai_status="installing"
            ;;
        failed)
            if [[ "$llama_status" == "not_installed" ]]; then llama_status="failed"; fi
            if [[ "$ai_status" == "not_installed" ]]; then ai_status="failed"; fi
            ;;
    esac

    # SSH over the private network: a developer option, only where the client
    # is installed (scripts/tailnet_firewall.sh reads the same key).
    local remote_ssh="unsupported"
    if command -v tailscale >/dev/null 2>&1; then
        remote_ssh="disabled"
        if [[ "${REMOTE_SSH:-}" == "true" ]]; then remote_ssh="enabled"; fi
    fi

    local current_model="${AI_MODEL_ID:-}"
    echo "{\"watchdog\": \"$wd_status\", \"pci\": \"$pci_status\", \"cron\": \"$cron_status\", \"remote_ssh\": \"$remote_ssh\", \"llama_server\": \"$llama_status\", \"openclaw\": \"$ai_status\", \"whisper\": \"$whisper_status\", \"ai_model_id\": \"$current_model\"}"
}

# --- Helper: Install Dependencies ---
ensure_ftp_dependencies() {
    if ! command -v vsftpd >/dev/null 2>&1; then
        # Offline check: Cannot install if offline
        if ! check_internet; then
             die "VSFTPD not found and no internet connection. Cannot install FTP dependencies."
        fi
        
        log_info "Installing VSFTPD and utilities..."
        export DEBIAN_FRONTEND=noninteractive
        
        # Resilience: Wait for lock
        wait_for_apt_lock

        apt-get update -qq
        apt-get install -y -qq vsftpd libpam-pwdfile apache2-utils inotify-tools
    fi
}

# --- Helper: Configure VSFTPD ---
configure_vsftpd() {
    load_env
    
    # Backup original if not done
    if [ ! -f "${VSFTPD_CONF}.bak" ]; then
        cp "$VSFTPD_CONF" "${VSFTPD_CONF}.bak"
    fi

    # Write Config (Hardened)
    cat > "$VSFTPD_CONF" <<EOF
listen=YES
listen_ipv6=NO
local_enable=YES
write_enable=YES
local_umask=022
chroot_local_user=YES
allow_writeable_chroot=YES
guest_enable=YES
guest_username=www-data
virtual_use_local_privs=YES
user_sub_token=\$USER
local_root=${NEXTCLOUD_DATA_DIR}/\$USER/files/uploads
user_config_dir=${USER_CONFIG_DIR}
pam_service_name=vsftpd.virtual
pasv_min_port=40000
pasv_max_port=50000
EOF

    # Configure PAM
    if ! grep -q "pam_pwdfile.so" /etc/pam.d/vsftpd.virtual 2>/dev/null; then
        cat > /etc/pam.d/vsftpd.virtual <<EOF
auth    required pam_pwdfile.so pwdfile ${FTP_PASSWD_FILE}
account required pam_permit.so
EOF
    fi

    mkdir -p "$USER_CONFIG_DIR"

    # During login vsftpd chdir()s into the guest user's home dir (www-data → /var/www)
    # BEFORE applying local_root, and a failed chdir there is fatal. On a Docker-only
    # host there is no host Apache, so /var/www never gets created and every login dies
    # with "500 OOPS: cannot change directory:/var/www" — which cameras (e.g. Reolink)
    # surface as a generic "FTP error 19". Ensure the guest home exists so login can
    # proceed far enough to honour the per-user local_root.
    mkdir -p /var/www
}

# --- Helper: Open/close firewall for FTP (only when ufw is active) ---
# vsftpd needs the control port (21) plus the passive data range advertised in
# the config (pasv_min_port..pasv_max_port). provision.sh opens the web ports but
# not these, so on any box with ufw active the camera's data channel silently
# fails. Open them lazily when FTP is actually configured.
_ftp_firewall() {
    local action="$1" # allow | delete
    command -v ufw >/dev/null 2>&1 || return 0
    ufw status 2>/dev/null | grep -q "Status: active" || return 0
    if [ "$action" = "allow" ]; then
        ufw allow 21/tcp comment 'HomeBrain FTP control' >/dev/null 2>&1 || true
        ufw allow 40000:50000/tcp comment 'HomeBrain FTP passive' >/dev/null 2>&1 || true
        log_info "Opened firewall for FTP (21/tcp + 40000-50000/tcp)."
    else
        ufw delete allow 21/tcp >/dev/null 2>&1 || true
        ufw delete allow 40000:50000/tcp >/dev/null 2>&1 || true
        log_info "Closed FTP firewall ports (no FTP users remain)."
    fi
}

# --- Helper: Write an FTP user into the password file ---
# pam_pwdfile authenticates against crypt(3) hashes. Prefer bcrypt ($2y$) — it is
# crypt-compatible on modern glibc/libxcrypt and far stronger than the legacy DES
# crypt (-d) this previously used (DES silently truncates passwords to 8 chars).
# Fall back to DES only if this htpasswd build lacks bcrypt support.
_ftp_write_user() {
    local user="$1" pass="$2"
    local algo="-B"
    if ! htpasswd -nbB _probe _probe >/dev/null 2>&1; then
        algo="-d"
        log_warn "htpasswd lacks bcrypt support; falling back to DES crypt."
    fi
    if [ ! -f "$FTP_PASSWD_FILE" ]; then
        htpasswd -b "$algo" -c "$FTP_PASSWD_FILE" "$user" "$pass"
    else
        htpasswd -b "$algo" "$FTP_PASSWD_FILE" "$user" "$pass"
    fi
    chmod 600 "$FTP_PASSWD_FILE"
}

# --- Helper: Self-test a freshly configured FTP user ---
# Performs a real loopback login + passive STOR with the user's own credentials,
# exactly as a camera would. This catches misconfigurations (missing guest home,
# bad chroot, incompatible password hash, wrong perms) that leave vsftpd "active"
# but unusable — the failure mode that surfaced on cameras as "FTP error 19".
_ftp_selftest() {
    local user="$1" pass="$2" upload_dir="$3"
    command -v curl >/dev/null 2>&1 || { log_warn "curl missing; skipping FTP self-test."; return 0; }
    local tmp marker="/.homebrain_selftest"
    tmp=$(mktemp)
    echo "homebrain-ftp-selftest" > "$tmp"
    local rc=0
    # -f makes curl return non-zero on any FTP error (login/chroot/STOR failure).
    if ! curl -fsS --connect-timeout 10 --ftp-pasv -T "$tmp" \
            "ftp://${user}:${pass}@127.0.0.1${marker}" >/dev/null 2>&1; then
        rc=1
    fi
    rm -f "$tmp" "${upload_dir}${marker}"
    return $rc
}

# --- Action: Setup FTP User ---
setup_ftp_user() {
    local nc_user="$1"
    local ftp_user="$2"
    local ftp_pass="$3"

    load_env
    ensure_ftp_dependencies
    configure_vsftpd

    # 1. Verify Nextcloud User
    local nc_cid=$(get_nc_cid)
    if [[ -z "$nc_cid" ]]; then die "Nextcloud container is not running."; fi
    
    if ! docker exec -u www-data "$nc_cid" php occ user:info "$nc_user" >/dev/null 2>&1; then
        die "Nextcloud user '$nc_user' does not exist."
    fi

    # 2. Create Upload Directory
    local upload_dir="${NEXTCLOUD_DATA_DIR}/${nc_user}/files/uploads"
    if [ ! -d "$upload_dir" ]; then
        log_info "Creating upload directory: $upload_dir"
        mkdir -p "$upload_dir"
        chown -R www-data:www-data "$upload_dir"
    fi

    # 3. Add/Update Virtual FTP User (bcrypt-hashed, see _ftp_write_user)
    _ftp_write_user "$ftp_user" "$ftp_pass"

    # 4. Map FTP User to NC User Directory
    # We store the NC user in a comment for the API to read back later
    echo "# NC_USER=${nc_user}" > "${USER_CONFIG_DIR}/${ftp_user}"
    echo "local_root=${NEXTCLOUD_DATA_DIR}/${nc_user}/files/uploads" >> "${USER_CONFIG_DIR}/${ftp_user}"

    # 5. Setup Watcher Service (inotify)
    local service_name="nextcloud-ftp-sync@${nc_user}"
    local watcher_script="/usr/local/bin/nextcloud-ftp-sync.sh"
    
    # Create robust watcher script
    cat > "$watcher_script" <<EOF
#!/bin/bash
NC_USER="\$1"
WATCH_DIR="${NEXTCLOUD_DATA_DIR}/\$NC_USER/files/uploads"
# Wait for Docker
until docker info >/dev/null 2>&1; do sleep 5; done

while true; do
  # Wait for file events
  inotifywait -e close_write,moved_to,create -r "\$WATCH_DIR"
  
  # Trigger Scan (debounce slightly)
  sleep 2
  NC_CID=\$(docker compose -f "${COMPOSE_FILE}" ps -q nextcloud 2>/dev/null)
  if [[ -n "\$NC_CID" ]]; then
      echo "Scanning files for \$NC_USER..."
      docker exec -u www-data "\$NC_CID" php occ files:scan --path="/\$NC_USER/files/uploads"
  fi
done
EOF
    chmod +x "$watcher_script"

    # Create/Enable Systemd Service template
    if [ ! -f /etc/systemd/system/nextcloud-ftp-sync@.service ]; then
        cat > /etc/systemd/system/nextcloud-ftp-sync@.service <<EOF
[Unit]
Description=Nextcloud FTP Sync Watcher for %i
After=docker.service

[Service]
ExecStart=$watcher_script %i
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF
        systemctl daemon-reload
    fi

    systemctl enable --now "$service_name"
    systemctl restart vsftpd

    # 6. Open firewall (no-op unless ufw is active)
    _ftp_firewall allow

    # 7. Verify the user can actually log in and upload — fail loudly if not, so
    # the dashboard reports a real error instead of a misleading "active" state.
    if _ftp_selftest "$ftp_user" "$ftp_pass" "$upload_dir"; then
        log_info "FTP self-test passed: login + passive upload OK for '$ftp_user'."
    else
        die "FTP self-test FAILED for '$ftp_user': vsftpd is running but rejected a real upload. Check that '$upload_dir' exists and is owned by www-data, and see /var/log/vsftpd.log."
    fi

    log_info "FTP User '$ftp_user' mapped to Nextcloud user '$nc_user' successfully."
}

# --- Action: Delete FTP User ---
delete_ftp_user() {
    local ftp_user="$1"
    
    if [ -f "$FTP_PASSWD_FILE" ]; then
        htpasswd -D "$FTP_PASSWD_FILE" "$ftp_user"
    fi
    
    if [ -f "${USER_CONFIG_DIR}/${ftp_user}" ]; then
        rm "${USER_CONFIG_DIR}/${ftp_user}"
    fi
    
    # Note: We do NOT stop the sync service because multiple FTP users might map to the same NC user.
    # Service cleanup is left manual or handled by a deeper logic if needed.

    systemctl restart vsftpd

    # Close the FTP firewall ports once the last user is gone.
    if [ ! -d "$USER_CONFIG_DIR" ] || [ -z "$(ls -A "$USER_CONFIG_DIR" 2>/dev/null)" ]; then
        _ftp_firewall delete
    fi

    log_info "FTP User '$ftp_user' deleted."
}

# --- Network: static-IP pinning (camera-friendly stable address) -------------
# Cameras can't resolve mDNS (.local), and consumer routers (e.g. the stock
# Starlink router) often can't reserve DHCP leases, so the box's address can
# drift and break a camera that was pointed at the old IP. These actions let the
# dashboard pin a fixed address with a confirm-or-revert safety guard: the change
# is applied to the *running device only* (not yet saved), then automatically
# rolled back unless the dashboard — reachable only at the NEW address — confirms
# within a time window. This makes a remote/headless reconfigure safe: a wrong
# address self-heals back to DHCP instead of bricking access to the box.
NET_PENDING_FILE="/run/homebrain-net-pending"
NET_CONFIRM_SENTINEL="/run/homebrain-net-confirmed"

_net_primary_iface() {
    ip route show default 2>/dev/null | awk '/default/ {print $5; exit}' || true
}

_net_active_con() {
    local iface="$1"
    nmcli -t -f NAME,DEVICE connection show --active 2>/dev/null \
        | awk -F: -v i="$iface" '$2==i{print $1; exit}' || true
}

_net_suggest_static() {
    # Suggest a free address low in the subnet — below the range home routers
    # typically hand out via DHCP, minimising the chance of a future collision.
    local base="$1" cur="$2" o
    for o in 10 11 12 15 20 5 8 25 30; do
        [ "$o" = "$cur" ] && continue
        if ! ping -c1 -W1 "${base}.${o}" >/dev/null 2>&1; then
            echo "${base}.${o}"; return 0
        fi
    done
    echo ""
}

network_info() {
    local iface addr ip4 prefix gw dns con method base cur suggest
    iface=$(_net_primary_iface)
    if [ -z "$iface" ]; then echo '{"error":"no default interface"}'; return 0; fi
    addr=$(ip -4 -o addr show dev "$iface" scope global 2>/dev/null | awk '{print $4; exit}' || true)
    ip4=${addr%/*}; prefix=${addr#*/}
    gw=$(ip route show default 2>/dev/null | awk '/default/ {print $3; exit}' || true)
    dns=$(nmcli -g IP4.DNS device show "$iface" 2>/dev/null | head -1 || true)
    [ -z "$dns" ] && dns="$gw"
    con=$(_net_active_con "$iface")
    method=$(nmcli -g ipv4.method connection show "$con" 2>/dev/null || true)
    base=${ip4%.*}; cur=${ip4##*.}
    suggest=$(_net_suggest_static "$base" "$cur")
    local pending="false"
    [ -f "$NET_PENDING_FILE" ] && pending="true"
    printf '{"iface":"%s","method":"%s","ip":"%s","prefix":"%s","gateway":"%s","dns":"%s","suggested":"%s","hostname":"%s","pending":%s}\n' \
        "$iface" "${method:-auto}" "$ip4" "${prefix:-24}" "$gw" "$dns" "$suggest" "$(hostname)" "$pending"
}

network_pin() {
    local ip="$1" prefix="$2" gw="$3" dns="${4:-}" revert="${5:-180}"
    [ -n "$ip" ] && [ -n "$prefix" ] && [ -n "$gw" ] || die "network_pin: ip, prefix and gateway are required"
    local iface con
    iface=$(_net_primary_iface)
    [ -z "$iface" ] && die "No primary network interface found"
    con=$(_net_active_con "$iface")
    [ -z "$con" ] && die "No active NetworkManager connection on $iface"
    [ -z "$dns" ] && dns="$gw"

    rm -f "$NET_CONFIRM_SENTINEL"
    # Stash desired config so 'network_confirm' can persist it without re-passing args.
    printf '%s\n%s\n%s\n%s\n%s\n' "$con" "$ip" "$prefix" "$gw" "$dns" > "$NET_PENDING_FILE"
    chmod 600 "$NET_PENDING_FILE"

    # Detached applier (survives the dropped HTTP/SSH connection and a manager
    # restart): apply to the running device only, then roll back to the saved
    # DHCP profile via 'device reapply' unless confirmed in time.
    local applier; applier=$(mktemp /run/homebrain-netapply.XXXXXX)
    cat > "$applier" <<APPLY
#!/bin/bash
sleep 2
nmcli device modify "$iface" ipv4.method manual ipv4.addresses "$ip/$prefix" ipv4.gateway "$gw" ipv4.dns "$dns" >/dev/null 2>&1
sleep $revert
if [ ! -f "$NET_CONFIRM_SENTINEL" ]; then
    nmcli device reapply "$iface" >/dev/null 2>&1
fi
rm -f "$applier"
APPLY
    chmod +x "$applier"
    setsid bash "$applier" </dev/null >/dev/null 2>&1 &
    log_info "Static IP $ip/$prefix scheduled on $iface (auto-revert in ${revert}s unless confirmed)."
    echo "applying"
}

network_confirm() {
    [ -f "$NET_PENDING_FILE" ] || die "No pending network change to confirm"
    local con ip prefix gw dns
    { read -r con; read -r ip; read -r prefix; read -r gw; read -r dns; } < "$NET_PENDING_FILE"
    touch "$NET_CONFIRM_SENTINEL"
    nmcli connection modify "$con" ipv4.method manual ipv4.addresses "$ip/$prefix" \
        ipv4.gateway "$gw" ipv4.dns "$dns" ipv4.may-fail no
    nmcli connection up "$con" >/dev/null 2>&1 || true
    rm -f "$NET_PENDING_FILE"
    log_info "Static IP $ip/$prefix confirmed and persisted on '$con'."
    echo "confirmed"
}

network_dhcp() {
    local iface con
    iface=$(_net_primary_iface)
    con=$(_net_active_con "$iface")
    [ -z "$con" ] && die "No active NetworkManager connection"
    touch "$NET_CONFIRM_SENTINEL"   # cancel any in-flight revert guard
    nmcli connection modify "$con" ipv4.method auto ipv4.addresses "" ipv4.gateway "" ipv4.dns ""
    nmcli connection up "$con" >/dev/null 2>&1 || true
    rm -f "$NET_PENDING_FILE"
    log_info "Reverted '$con' to automatic addressing (DHCP)."
    echo "dhcp"
}

create_ha_admin() {
    local HA_PASSWORD="$1"
    if [ -z "$HA_PASSWORD" ]; then
        die "HA_PASSWORD not provided to utility."
    fi

    # Use the built-in health check helper first
    # This ensures the container is actually running before we spam the API
    wait_for_healthy "homeassistant" 120 || { log_error "HA container not healthy"; return 1; }

    log_info "Creating Home Assistant Admin Account..."
    local HA_URL="http://127.0.0.1:8123"
    local CLIENT_ID="$HA_URL/"  # Use actual HA URL for client_id (per docs/examples)

    # 1. Wait for API readiness (container health != API ready)
    local retries=60  # Wait up to ~2min
    local api_ready=false
    local status
    while [[ $retries -gt 0 ]]; do
        status=$(curl -s -o /dev/null -w "%{http_code}" --max-time 10 "$HA_URL/api/onboarding")
        if [[ "$status" == "200" ]]; then
            api_ready=true
            break
        fi
        sleep 2
        ((retries--))
    done

    if [ "$api_ready" = false ]; then
        log_warn "Home Assistant onboarding API did not become ready after 2min. Account creation skipped."
        return 1
    fi

    # 2. Check if onboarding is still needed (robust jq parsing)
    local onboarding_status=$(curl -s --max-time 10 "$HA_URL/api/onboarding")
    log_info "Onboarding status response: $onboarding_status"
    local user_done
    user_done=$(echo "$onboarding_status" | jq '.[] | select(.step == "user") | .done // false' 2>/dev/null) || user_done="false"
    if [[ "$user_done" == "true" ]]; then
        log_info "Home Assistant user onboarding already complete. Skipping account creation."
        return 0
    fi

    # 3. Create user account
    log_info "Creating 'admin' user..."
    local output=$(curl -s -w "\n%{http_code}" -X POST --max-time 10 \
        -H "Content-Type: application/json" \
        -d "{\"name\": \"Admin\", \"username\": \"admin\", \"password\": \"$HA_PASSWORD\", \"language\": \"en\", \"client_id\": \"$CLIENT_ID\"}" \
        "$HA_URL/api/onboarding/users")
    local response=$(echo "$output" | head -n -1)
    local http_code=$(echo "$output" | tail -n1)
    
    log_info "User creation raw response: $response (HTTP: $http_code)"

    if [[ $http_code -ne 200 && $http_code -ne 201 ]]; then
        log_warn "User creation failed with HTTP $http_code. Response: $response"
        return 1
    fi

    # Parse auth_code (used in modern HA)
    local auth_code=$(echo "$response" | jq -r '.auth_code // empty')
    if [[ -z "$auth_code" ]]; then
        log_warn "Failed to create HA user. API did not return an auth_code. Raw response: $response"
        return 1
    fi

    # 4. Exchange auth_code for access_token (required for further onboarding)
    local token_output=$(curl -s -w "\n%{http_code}" -X POST --max-time 10 \
        -H "Content-Type: application/x-www-form-urlencoded" \
        -d "grant_type=authorization_code&code=$auth_code&client_id=$CLIENT_ID" \
        "$HA_URL/auth/token")
    local token_response=$(echo "$token_output" | head -n -1)
    local token_http_code=$(echo "$token_output" | tail -n1)
    
    if [[ $token_http_code -ne 200 ]]; then
        log_warn "Token exchange failed with HTTP $token_http_code. Response: $token_response"
        return 1
    fi
    
    local access_token=$(echo "$token_response" | jq -r '.access_token // empty')
    if [[ -z "$access_token" ]]; then
        log_warn "Failed to exchange auth_code for access_token. Raw response: $token_response"
        return 1
    fi

    # 5. Complete core_config onboarding step (minimal required post-user)
    local core_output=$(curl -s -w "\n%{http_code}" -X POST --max-time 10 \
        -H "Authorization: Bearer $access_token" \
        -H "Content-Type: application/json" \
        -d "{}" \
        "$HA_URL/api/onboarding/core_config")
    local core_response=$(echo "$core_output" | head -n -1)
    local core_http_code=$(echo "$core_output" | tail -n1)
    
    if [[ $core_http_code -ne 200 ]]; then
        log_warn "Core config failed with HTTP $core_http_code. Response: $core_response"
        return 1
    fi
    
    if [[ -z "$core_response" || "$core_response" != "{}" ]]; then  # Empty {} indicates success
        log_warn "Failed to complete core_config. Raw response: $core_response"
        return 1
    fi

    # 6. Verify overall onboarding (optional hardening: re-check status)
    onboarding_status=$(curl -s --max-time 10 "$HA_URL/api/onboarding")
    log_info "Post-onboarding status response: $onboarding_status"
    user_done=$(echo "$onboarding_status" | jq '.[] | select(.step == "user") | .done // false' 2>/dev/null) || user_done="false"
    local core_done=$(echo "$onboarding_status" | jq '.[] | select(.step == "core_config") | .done // false' 2>/dev/null) || core_done="false"
    if [[ "$user_done" != "true" || "$core_done" != "true" ]]; then
        log_warn "Onboarding verification failed post-creation. User done: $user_done, Core done: $core_done"
        return 1
    fi

    # HomeBrain created this account, so HomeBrain owns its password. Recorded
    # here, at the one moment the answer is known for certain, rather than
    # re-derived later from whoever happens to own the auth store — on a box
    # whose Home Assistant we did *not* create, that derivation is a guess, and
    # acting on it rotates a stranger's password (see common.sh).
    ha_record_account "admin" "true"

    log_info "Home Assistant admin user created and minimal onboarding completed successfully."
    return 0
}

# --- Helper: Setup llama-server (llama.cpp inference engine) ---

# Get the llama-server binary path for the current platform
get_llama_bin_path() {
    echo "${HOMEBRAIN_HOME}/ai-runtime/llama-server/llama-server"
}

# Install the pinned llama.cpp release for this platform.
#
# This used to be two functions: install_llamacpp honoured the pin but always
# downloaded the x86_64 asset, while install_llama_prebuilt mapped the
# architecture but fetched whatever release was `latest`. A fresh provision and
# an update therefore installed different builds. One function now honours both.
#
#   install_llamacpp [force]   force=true reinstalls even when already at the pin
install_llamacpp() {
    local force="${1:-false}"
    load_versions
    local bin_path
    bin_path=$(get_llama_bin_path)
    local install_dir
    install_dir=$(dirname "$bin_path")
    local installed_file
    installed_file=$(get_installed_versions_file)

    local installed_tag=""
    if [[ -f "$installed_file" ]]; then
        installed_tag=$(jq -r '.llama_cpp.tag // empty' "$installed_file" 2>/dev/null || echo "")
    fi

    # Always (re)apply the driver drop-in so existing devices pick it up on the
    # first dashboard update after this change, even when the binary itself is
    # already current and the install short-circuits below.
    _install_llama_radv_dropin
    _install_sycl_runtime
    [[ "${HB_GPU_BACKEND:-}" != "sycl" ]] || _install_arc_firmware

    local resolved kind payload ref
    resolved=$(_resolve_llama_source) \
        || die "No llama.cpp build available for platform '${HB_PLATFORM_TAG}'. Add an entry under llama_cpp.assets or llama_cpp.source_build in config/versions.json."
    kind="${resolved%%$'\t'*}"
    ref="${resolved##*$'\t'}"
    payload="${resolved#*$'\t'}"
    payload="${payload%$'\t'*}"

    if [[ "$force" != "true" ]] && [[ "$installed_tag" == "$ref" ]] && [[ -x "$bin_path" ]]; then
        log_info "llama.cpp already at ${ref}, skipping."
        return 0
    fi

    log_info "Installing llama.cpp ${ref} for ${HB_PLATFORM_TAG} (${kind})..."
    mkdir -p "$install_dir"

    if [[ "$kind" == "source" ]]; then
        _build_llamacpp_from_source "$ref" "$payload" "$install_dir"
    else
        local tmp_archive
        tmp_archive=$(mktemp /tmp/llama-XXXXXX.tar.gz)
        curl -fsSL --retry 3 -o "$tmp_archive" "$payload" \
            || die "Failed to download llama.cpp ${ref} from ${payload}"
        # Extract all files flat into install_dir so binary and .so backends are co-located
        tar -xzf "$tmp_archive" --strip-components=1 -C "$install_dir"
        rm -f "$tmp_archive"
    fi

    [[ -f "$bin_path" ]] || die "llama-server binary not found after install at $bin_path"
    [[ -x "$bin_path" ]] || chmod +x "$bin_path"

    update_installed_version '.llama_cpp.tag' "$ref"
    log_info "Installed llama.cpp ${ref} at ${bin_path}"
}

# Build llama-server from source at a pinned tag. Needed where upstream ships no
# Linux binary for the backend we want — which is every CUDA target: the release
# page has Windows CUDA zips only. Same shape as install_whisper_server.
#
# The tag is a build id from llama_source_build_id: a ref, plus "+p<hash>" when
# the recipe lists patches. Those are applied in order to a clean checkout, so a
# change upstream has not merged yet can ship pinned to the commit it was tested on.
_build_llamacpp_from_source() {
    local build_id="$1" cmake_flags="$2" install_dir="$3"
    local tag="${build_id%%+p*}"
    local src_dir="/tmp/llama.cpp-src"
    local versions_file="${SCRIPT_DIR}/../config/versions.json"
    local -a patches=()
    local p
    while IFS= read -r p; do
        [[ -n "$p" ]] && patches+=("$p")
    done < <(jq -r --arg t "${HB_PLATFORM_TAG:-}" \
        '.llama_cpp.source_build[$t].patches // [] | .[]' "$versions_file" 2>/dev/null)

    if [[ "$HB_GPU_BACKEND" == "cuda" ]] && ! command -v nvcc >/dev/null 2>&1; then
        die "A CUDA build was requested but nvcc is not on PATH. Install the CUDA toolkit (13.x or newer for Blackwell/sm_121) and re-run."
    fi

    log_info "Installing build dependencies for llama.cpp..."
    wait_for_apt_lock
    export DEBIAN_FRONTEND=noninteractive
    apt-get update -qq
    apt-get install -y -qq build-essential cmake git libcurl4-openssl-dev \
        || log_warn "Build dependency install returned non-zero; the build may fail."

    if [[ -d "$src_dir/.git" ]]; then
        log_info "Updating existing llama.cpp source to ${tag}..."
        # A previous build may have left patched or patch-added files behind.
        git -C "$src_dir" reset -q --hard \
            || die "Failed to reset the previous llama.cpp source build"
        git -C "$src_dir" clean -qfdx \
            || die "Failed to clean the previous llama.cpp source build"
        git -C "$src_dir" fetch --depth 1 origin "$tag" \
            || die "Failed to fetch llama.cpp at ${tag}"
        git -C "$src_dir" checkout -q --detach FETCH_HEAD \
            || die "Failed to check out llama.cpp at ${tag}"
    elif [[ "$tag" =~ ^[0-9a-f]{40}$ ]]; then
        rm -rf "$src_dir"
        log_info "Fetching llama.cpp commit ${tag}..."
        git init -q "$src_dir"
        git -C "$src_dir" remote add origin https://github.com/ggml-org/llama.cpp.git
        git -C "$src_dir" fetch --depth 1 origin "$tag" \
            || die "Failed to fetch llama.cpp at ${tag}"
        git -C "$src_dir" checkout -q --detach FETCH_HEAD \
            || die "Failed to check out llama.cpp at ${tag}"
    else
        rm -rf "$src_dir"
        log_info "Cloning llama.cpp at ${tag}..."
        git clone --depth 1 --branch "$tag" \
            https://github.com/ggml-org/llama.cpp.git "$src_dir" \
            || die "Failed to clone llama.cpp at ${tag}"
    fi

    for p in ${patches[@]+"${patches[@]}"}; do
        log_info "Applying llama.cpp patch ${p}..."
        git -C "$src_dir" apply --whitespace=nowarn "${SCRIPT_DIR}/../${p}" \
            || die "llama.cpp patch ${p} does not apply to ${tag}"
    done

    # Subshell so the build never leaks its working directory back to the
    # caller. `die` inside one would only exit the subshell, so every step
    # signals with `exit` and the single die is out here where it can stop us.
    log_info "Building llama-server (${cmake_flags})..."
    (
        if [[ "${HB_GPU_BACKEND:-}" == "sycl" ]]; then
            # setvars.sh reads OCL_ICD_FILENAMES, which is unset here.
            set +u
            # shellcheck disable=SC1091
            source "$(jq -r '.llama_cpp.source_build["x86_64-sycl"].oneapi.setvars' \
                "${SCRIPT_DIR}/../config/versions.json")" >/dev/null
        fi
        cd "$src_dir" || exit 1
        rm -rf build
        # shellcheck disable=SC2086  # cmake_flags is a deliberate flag list from versions.json
        cmake -B build $cmake_flags || exit 1
        cmake --build build --target llama-server -j"$(nproc)" || exit 1
    ) || die "llama-server build failed at ${build_id}; see the cmake output above."

    # Co-locate the binary with its ggml backend .so files, matching the layout
    # the prebuilt tarballs produce (the unit sets LD_LIBRARY_PATH to this dir).
    cp -a "$src_dir/build/bin/." "$install_dir/" \
        || die "Could not install build output to $install_dir"
    log_info "Built llama-server from source at ${build_id}."
}

# Apply RADV_PERFTEST=rm_kq=1 via systemd drop-in. b8996+ on RADV/GFX1200
# regresses prompt-processing -7.9% without this; with it, +8% on Q4_K_M.
# Idempotent: overwrite each upgrade; daemon-reload picks up changes for
# the next restart performed by the caller (update.sh).
_install_llama_radv_dropin() {
    # RADV is Mesa's AMD Vulkan driver. On anything else this is a dead env var,
    # and writing it would just be one more AMD assumption left lying around.
    [[ "${HB_GPU_DRIVER:-none}" == "amdgpu" ]] || return 0
    local dropin_dir="/etc/systemd/system/llama-server.service.d"
    local dropin_file="${dropin_dir}/10-radv-perftest.conf"
    mkdir -p "$dropin_dir"
    cat > "$dropin_file" <<'EOF'
[Service]
Environment="RADV_PERFTEST=rm_kq=1"
EOF
    chmod 644 "$dropin_file"
    systemctl daemon-reload 2>/dev/null || true
}

# oneAPI compiler plus a side-by-side Level Zero. Ubuntu's libze-intel-gpu
# aborts on the B60, and compute-runtime 26.35 aborts unless the preemption
# surface is forced. The debs are unpacked under neo_prefix and never
# dpkg-installed, so Mesa's Vulkan stack is left on the distro packages.
_install_sycl_runtime() {
    local dropin_dir="/etc/systemd/system/llama-server.service.d"
    local dropin_file="${dropin_dir}/10-sycl.conf"
    if [[ "${HB_GPU_BACKEND:-}" != "sycl" ]]; then
        if [[ -f "$dropin_file" ]]; then
            rm -f "$dropin_file"
            systemctl daemon-reload 2>/dev/null || true
        fi
        return 0
    fi

    local versions_file="${SCRIPT_DIR}/../config/versions.json"
    local spec='.llama_cpp.source_build["x86_64-sycl"]'
    local pkg icpx key_url repo prefix
    pkg=$(jq -r "${spec}.oneapi.package" "$versions_file")
    icpx=$(jq -r "${spec}.oneapi.icpx" "$versions_file")
    key_url=$(jq -r "${spec}.oneapi.key_url" "$versions_file")
    repo=$(jq -r "${spec}.oneapi.repo" "$versions_file")
    prefix=$(jq -r "${spec}.neo_prefix" "$versions_file")

    if [[ ! -x "$icpx" ]]; then
        log_info "Installing Intel oneAPI (${pkg})..."
        wait_for_apt_lock
        export DEBIAN_FRONTEND=noninteractive
        if ! command -v gpg >/dev/null 2>&1; then
            apt-get update -qq
            apt-get install -y -qq gnupg ca-certificates curl
        fi
        if [[ ! -f /usr/share/keyrings/oneapi-archive-keyring.gpg ]]; then
            curl -fsSL "$key_url" | gpg --dearmor -o /usr/share/keyrings/oneapi-archive-keyring.gpg \
                || die "Failed to install the Intel apt key"
        fi
        if [[ ! -f /etc/apt/sources.list.d/oneAPI.list ]]; then
            printf '%s\n' "$repo" > /etc/apt/sources.list.d/oneAPI.list
        fi
        apt-get update -qq
        apt-get install -y "$pkg" || die "Failed to install ${pkg}"
    fi
    [[ -x "$icpx" ]] || die "oneAPI installed but ${icpx} is missing"

    local ze="${prefix}/usr/lib/x86_64-linux-gnu/libze_intel_gpu.so.1"
    local igc="${prefix}/usr/local/lib/libigc.so.2"
    local ocl="${prefix}/usr/lib/x86_64-linux-gnu/intel-opencl/libigdrcl.so"
    if [[ ! -e "$ze" || ! -e "$igc" || ! -e "$ocl" ]]; then
        log_info "Unpacking Intel Level Zero into ${prefix}..."
        local tmp url base
        tmp=$(mktemp -d)
        while IFS= read -r url; do
            [[ -n "$url" ]] || continue
            base=$(basename "$url")
            curl -fsSL --retry 3 -o "$tmp/$base" "$url" || die "Failed to download ${url}"
            dpkg-deb -x "$tmp/$base" "$prefix" || die "Failed to unpack ${base}"
        done < <(jq -r "${spec}.neo_debs[]" "$versions_file")
        rm -rf "$tmp"
    fi
    [[ -e "$ze" && -e "$igc" && -e "$ocl" ]] || die "Intel runtime unpack did not produce ${ze}, ${igc} and ${ocl}"

    local libs workdir key val
    libs=$(jq -r "${spec}.runtime_libs | join(\":\")" "$versions_file")
    workdir=$(dirname "$(get_llama_bin_path)")
    mkdir -p "$dropin_dir"
    {
        echo '[Service]'
        echo "Environment=\"LD_LIBRARY_PATH=${libs}:${workdir}\""
        # oneDNN's SYCL kernels look up the GPU through OpenCL. The ICD loader
        # otherwise binds the CPU runtime and SDPA falls back.
        echo "Environment=\"OCL_ICD_FILENAMES=${prefix}/usr/lib/x86_64-linux-gnu/intel-opencl/libigdrcl.so\""
        while IFS=$'\t' read -r key val; do
            [[ -n "$key" ]] || continue
            echo "Environment=\"${key}=${val}\""
        done < <(jq -r "${spec}.env | to_entries[] | [.key, .value] | @tsv" "$versions_file")
    } > "$dropin_file"
    chmod 644 "$dropin_file"
    systemctl daemon-reload 2>/dev/null || true
    log_info "SYCL runtime ready (${prefix})."
}

# GuC firmware for the Arc, newer than the distro's. Ubuntu 26.04 ships GuC
# 70.58.0, whose crash on the first job after a long idle wedged the B60 on
# .69 (docs/BENCHMARKS.md, 2026-11-20). The kernel looks in
# /lib/firmware/updates before the distro's copy, and no package writes
# there, so a linux-firmware upgrade cannot silently roll this back. xe loads
# it when it next probes the card: the next boot, or a rebind. A failed
# download keeps the firmware the system has.
_install_arc_firmware() {
    local versions_file="${SCRIPT_DIR}/../config/versions.json"
    local n i path url sha version dest tmp changed=0
    n=$(jq -r '.arc_firmware.files // [] | length' "$versions_file" 2>/dev/null || echo 0)
    for ((i = 0; i < n; i++)); do
        path=$(jq -r ".arc_firmware.files[$i].path" "$versions_file")
        url=$(jq -r ".arc_firmware.files[$i].url" "$versions_file")
        sha=$(jq -r ".arc_firmware.files[$i].sha256" "$versions_file")
        version=$(jq -r ".arc_firmware.files[$i].version" "$versions_file")
        dest="/lib/firmware/updates/${path}"
        if [[ -f "$dest" && "$(sha256sum "$dest" | cut -d' ' -f1)" == "$sha" ]]; then
            continue
        fi
        tmp=$(mktemp)
        if ! curl -fsSL --retry 3 -o "$tmp" "$url" \
            || [[ "$(sha256sum "$tmp" | cut -d' ' -f1)" != "$sha" ]]; then
            rm -f "$tmp"
            log_warn "Could not fetch GPU firmware ${path} ${version}; keeping the system's."
            continue
        fi
        mkdir -p "$(dirname "$dest")"
        install -m 644 "$tmp" "$dest"
        rm -f "$tmp"
        log_info "Installed GPU firmware ${path} ${version}."
        changed=1
    done
    [[ "$changed" == 1 ]] || return 0
    # An xe in the initramfs loads its firmware from there.
    if lsinitramfs "/boot/initrd.img-$(uname -r)" 2>/dev/null | grep -q 'firmware/xe/'; then
        update-initramfs -u >/dev/null 2>&1 || log_warn "Could not refresh the initramfs."
    fi
    touch /var/run/reboot-required
    log_info "The new GPU firmware loads at the next restart."
}

# oneAPI's setvars.sh is what makes Level Zero visible. A unit that only sets
# LD_LIBRARY_PATH and ONEAPI_DEVICE_SELECTOR still exits with "No device of
# requested type available" on the B60. The launcher sources setvars, then
# puts the side-by-side Level Zero ahead of Ubuntu's libze. OCL_ICD_FILENAMES
# is set after setvars so oneDNN sees the Arc OpenCL driver, not the CPU ICD
# setvars selects when the variable is empty.
_write_sycl_launcher() {
    local bin_path="$1"
    local work_dir launcher env_sh versions_file spec setvars prefix key val env_lines
    work_dir=$(dirname "$bin_path")
    launcher="${work_dir}/llama-sycl-server.sh"
    env_sh="${work_dir}/sycl-env.sh"
    versions_file="${SCRIPT_DIR}/../config/versions.json"
    spec='.llama_cpp.source_build["x86_64-sycl"]'
    setvars=$(jq -r "${spec}.oneapi.setvars" "$versions_file")
    prefix=$(jq -r "${spec}.neo_prefix" "$versions_file")
    mkdir -p "$work_dir"
    env_lines=$(
        echo '#!/bin/bash'
        echo 'set +u'
        echo "source \"${setvars}\" >/dev/null"
        echo "export LD_LIBRARY_PATH=\"${prefix}/usr/local/lib:${prefix}/usr/lib/x86_64-linux-gnu:\${LD_LIBRARY_PATH:-}\""
        while IFS=$'\t' read -r key val; do
            [[ -n "$key" ]] || continue
            printf 'export %s=%q\n' "$key" "$val"
        done < <(jq -r "${spec}.env | to_entries[] | [.key, .value] | @tsv" "$versions_file")
        printf 'export OCL_ICD_FILENAMES=%q\n' \
            "${prefix}/usr/lib/x86_64-linux-gnu/intel-opencl/libigdrcl.so"
    )
    { printf '%s\n' "$env_lines"; printf 'exec %q "$@"\n' "$bin_path"; } > "$launcher"
    chmod 755 "$launcher"
    # The same environment for any command, so gpu_keepalive.sh reaches the
    # GPU through llama-server's driver.
    { printf '%s\n' "$env_lines"; echo 'exec "$@"'; } > "$env_sh"
    chmod 755 "$env_sh"
    printf '%s\n' "$launcher"
}

# _llama_prompt_cache_flags <work_dir> <extra_flags>: echoes extra_flags, plus
# the disk prompt cache when the llama-server in work_dir has it (patch 0034,
# llama.cpp #32303). The server writes its cached prompts to the directory when
# it stops and loads one back when a new request starts with it, so the first
# message after a restart or the night does not read the whole conversation
# again: on the B60 a 48K-token conversation took 46 s cold and 5 s from disk.
# The flag text lives in libllama-common. A binary without it (a release build,
# or an older one a failed rebuild left in place) gets nothing, because
# llama-server refuses to start with a flag it does not know.
# 16 GiB holds about 16 long Qwen4 conversations (945 MiB at 48K tokens).
# The files hold the prompts in plain text, so only the service user reads them.
# Backups do not include ai-runtime/. _write_llama_prompt_cache_dropin keeps
# the directory to the current build and unit, and to the last 7 days.
_llama_prompt_cache_dir() {
    printf '%s' "${HOMEBRAIN_HOME}/ai-runtime/llama-prompt-cache"
}
_llama_prompt_cache_flags() {
    local work_dir="$1" extra_flags="$2"
    local cache_dir
    cache_dir=$(_llama_prompt_cache_dir)
    printf '%s' "$extra_flags"
    case " $extra_flags " in *" --cache-disk "*) return 0 ;; esac
    grep -q -a -F -e '--cache-disk-max-size' "$work_dir"/libllama-common.so* 2>/dev/null || return 0
    install -d -m 700 -o "$HOMEBRAIN_USER" -g "$(id -gn "$HOMEBRAIN_USER")" "$cache_dir" 2>/dev/null || return 0
    printf ' --cache-disk %s --cache-disk-max-size 16384' "$cache_dir"
}

# _write_llama_prompt_cache_dropin <service_file> <extra_flags> <work_dir>:
# while the unit uses our prompt cache directory, a drop-in empties it at the
# first start after llama is rebuilt or its unit changes, and removes files
# older than 7 days at every start. The id the server writes into each file
# covers the model, mmproj and KV layout, but not the llama build or the --ple
# table, so a file written by an older build would otherwise come back until
# the size limit reaches it. The age limit keeps a deleted conversation from
# staying on disk for weeks. The check runs before the server starts, after the
# old server's last save at its stop, so that save is cleared too. The stamp is
# the installed build id, the unit and the SYCL launcher. The leading "-" lets
# llama start even if the check fails.
_write_llama_prompt_cache_dropin() {
    local service_file="$1" extra_flags="$2" work_dir="$3"
    local dropin="/etc/systemd/system/llama-server.service.d/20-prompt-cache.conf"
    local cache_dir stamp
    cache_dir=$(_llama_prompt_cache_dir)
    case " $extra_flags " in
        *" --cache-disk ${cache_dir} "*) ;;
        *) rm -f "$dropin"; return 0 ;;
    esac
    stamp=$( { jq -r '.llama_cpp.tag // empty' "$(get_installed_versions_file)" 2>/dev/null || true
               cat "$service_file"
               cat "$work_dir/llama-sycl-server.sh" 2>/dev/null || true; } | cksum | cut -d' ' -f1 )
    mkdir -p "$(dirname "$dropin")"
    # $$ is a literal $ for systemd.
    cat > "$dropin" <<EOF
# Written by generate_llama_service. Empties the disk prompt cache after a new
# llama build or unit, and removes prompt files older than 7 days.
[Service]
ExecStartPre=-/bin/sh -c 'd="\$\$0"; [ "\$\$(cat "\$\$d/.stamp" 2>/dev/null)" = "\$\$1" ] || { rm -f "\$\$d"/*.cache "\$\$d"/*.cache.tmp; echo "\$\$1" > "\$\$d/.stamp"; echo "prompt cache: new llama build or unit, emptied"; }; find "\$\$d" -maxdepth 1 -name "*.cache" -mmin +10080 -print -delete' ${cache_dir} ${stamp}
EOF
    chmod 644 "$dropin"
}

# Generate the systemd service file at runtime from model/platform config.
# Uses config/llama-server.service as the canonical template so the GPU-wait
# ExecStartPre and dependency ordering are always in sync with the committed file.
generate_llama_service() {
    local bin_path="$1" model_path="$2" ctx_size="$3" extra_flags="$4"
    local service_dest="/etc/systemd/system/llama-server.service"
    local template="${SCRIPT_DIR}/../config/llama-server.service"
    local work_dir exec_bin
    work_dir=$(dirname "$bin_path")
    exec_bin="$bin_path"
    if [[ "${HB_GPU_BACKEND:-}" == "sycl" ]]; then
        exec_bin=$(_write_sycl_launcher "$bin_path")
    fi
    extra_flags=$(_llama_prompt_cache_flags "$work_dir" "$extra_flags")

    [[ -f "$template" ]] || die "llama-server service template not found at $template"

    sed \
        -e "s|__WORKDIR__|${work_dir}|g" \
        -e "s|__LLAMA_BIN__|${exec_bin}|g" \
        -e "s|__LLAMA_MODEL__|${model_path}|g" \
        -e "s|__CTX_SIZE__|${ctx_size}|g" \
        -e "s@__EXTRA_FLAGS__@${extra_flags}@g" \
        -e "s|__HOMEBRAIN_USER__|${HOMEBRAIN_USER}|g" \
        "$template" > "$service_dest"
    # RADV_PERFTEST is an AMD Vulkan knob. The template carries it because the
    # RX 9060 XT needs it; an Arc box must not inherit it.
    if [[ "${HB_GPU_DRIVER:-none}" != "amdgpu" ]]; then
        grep -v 'RADV_PERFTEST' "$service_dest" > "${service_dest}.tmp" \
            && mv "${service_dest}.tmp" "$service_dest"
    fi
    chmod 644 "$service_dest"
    _write_llama_prompt_cache_dropin "$service_dest" "$extra_flags" "$work_dir"
}

# Download model file with resume support
download_model() {
    local MODEL_NAME="$1" MODEL_URL="$2" MODEL_PATH="$3" MIN_SIZE="$4"

    log_info "Downloading model: ${MODEL_NAME}..."

    # Pre-flight disk space check
    local avail_kb
    avail_kb=$(df --output=avail /home | tail -1 | tr -d ' ')
    local need_kb=$(( MIN_SIZE / 1024 + 5000000 ))  # model size + 5 GB headroom
    if [[ "$avail_kb" -lt "$need_kb" ]]; then
        die "Insufficient disk space: $(( avail_kb / 1048576 )) GB available, need at least $(( need_kb / 1048576 )) GB."
    fi

    if [[ -f "$MODEL_PATH" ]]; then
        local size
        size=$(stat --format=%s "$MODEL_PATH" 2>/dev/null || echo 0)
        if [[ "$size" -gt "$MIN_SIZE" ]]; then
            log_info "Model already downloaded ($(( size / 1073741824 )) GB). Skipping."
            return 0
        else
            # Keep the partial file — wget --continue below will resume from this offset
            # rather than re-downloading the whole 25-30 GB. Deleting here turned an
            # interrupted install into hours of repeat work.
            log_warn "Model file is below MIN_SIZE (${size} bytes). Resuming with wget --continue..."
        fi
    fi

    log_info "Downloading $(( MIN_SIZE / 1073741824 )) GB+ model. This will take a while..."
    sudo -u "${HOMEBRAIN_USER}" wget --continue --progress=dot:giga \
        -O "$MODEL_PATH" "$MODEL_URL" \
        || die "Model download failed. Re-run to resume (wget supports resume)."

    local size
    size=$(stat --format=%s "$MODEL_PATH" 2>/dev/null || echo 0)
    if [[ "$size" -lt "$MIN_SIZE" ]]; then
        die "Downloaded model is too small (${size} bytes). File may be truncated or URL may be wrong."
    fi
    log_info "Model downloaded: $(( size / 1073741824 )) GB"
}

# The timer unit is installed by provision/update. Enable it once llama exists
# so a HomeCloud box, which never has that unit, does not grow a no-op timer.
enable_gpu_recover_timer() {
    [[ -f /etc/systemd/system/homebrain-gpu-recover.timer ]] || return 0
    command -v fuser >/dev/null 2>&1 || apt-get install -y -qq psmisc \
        || log_warn "GPU recovery needs psmisc (fuser)."
    systemctl enable --now homebrain-gpu-recover.timer 2>/dev/null || \
        log_warn "Failed to enable GPU recovery timer."
    [[ -f /etc/systemd/system/homebrain-gpu-keepalive.timer ]] || return 0
    systemctl enable --now homebrain-gpu-keepalive.timer 2>/dev/null || \
        log_warn "Failed to enable the GPU keep-alive timer."
}

# Main setup orchestrator
setup_llama_server() {
    log_info "=== Setting up llama-server ==="
    load_env

    # Read model config from .env (set by dashboard model selector)
    local MODEL_NAME="${AI_MODEL_FILENAME:-}"
    local MODEL_URL="${AI_MODEL_URL:-}"
    local MODELS_FILE="${SCRIPT_DIR}/../config/platform_models.json"

    # Unsloth withdrew Qwen3.8-27B-IQ4_XS.gguf on 2026-08-19 (404) and replaced
    # it with Dynamic V3 UD-IQ4_XS at the same bit-width. Rewrite .env onto the
    # new catalog id so the next download does not chase a dead URL.
    if [[ "${AI_MODEL_ID:-}" == "Qwen3.8-27B-IQ4_XS" ]] && [[ -f "$MODELS_FILE" ]]; then
        local _new_id="Qwen3.8-27B-UD-IQ4_XS"
        local _nf _nu _nm
        _nf=$(jq -r --arg id "$_new_id" '.models[] | select(.id == $id) | .filename // empty' "$MODELS_FILE" 2>/dev/null)
        _nu=$(jq -r --arg id "$_new_id" '.models[] | select(.id == $id) | .url // empty' "$MODELS_FILE" 2>/dev/null)
        _nm=$(jq -r --arg id "$_new_id" '.models[] | select(.id == $id) | .min_size_bytes // empty' "$MODELS_FILE" 2>/dev/null)
        if [[ -n "$_nf" && -n "$_nu" ]]; then
            log_info "Qwen3.8-27B-IQ4_XS was withdrawn; remapping to $_new_id (Unsloth Dynamic V3)."
            update_env_var "AI_MODEL_ID" "$_new_id"
            update_env_var "AI_MODEL_FILENAME" "$_nf"
            update_env_var "AI_MODEL_URL" "$_nu"
            update_env_var "AI_MODEL_MIN_SIZE" "${_nm:-14000000000}"
            export AI_MODEL_ID="$_new_id" AI_MODEL_FILENAME="$_nf" AI_MODEL_URL="$_nu" AI_MODEL_MIN_SIZE="${_nm:-14000000000}"
            MODEL_NAME="$_nf"
            MODEL_URL="$_nu"
        fi
    fi

    # Qwen Q5_K_XL was the Arc placeholder and moves to Glimmer UD-Q5_K_XL.
    # Glimmer UD-Q5_K_M stays selectable: at ctx 131072 the B60 has room for
    # its vision projector. Leave any other explicit selection alone.
    if [[ "${HB_PLATFORM_TAG:-}" == "x86_64-sycl" && "${HB_GPU_DRIVER:-}" == "xe" \
        && "${AI_MODEL_ID:-}" == "Qwen3.8-27B-UD-Q5_K_XL" ]] && [[ -f "$MODELS_FILE" ]]; then
        local _arc_from="${AI_MODEL_ID}"
        local _arc_id="Muse-Glimmer-30B-UD-Q5_K_XL"
        local _af _au _am
        _af=$(jq -r --arg id "$_arc_id" '.models[] | select(.id == $id) | .filename // empty' "$MODELS_FILE" 2>/dev/null)
        _au=$(jq -r --arg id "$_arc_id" '.models[] | select(.id == $id) | .url // empty' "$MODELS_FILE" 2>/dev/null)
        _am=$(jq -r --arg id "$_arc_id" '.models[] | select(.id == $id) | .min_size_bytes // empty' "$MODELS_FILE" 2>/dev/null)
        if [[ -n "$_af" && -n "$_au" ]]; then
            log_info "Arc standard model is $_arc_id; moving off ${_arc_from}."
            update_env_var "AI_MODEL_ID" "$_arc_id"
            update_env_var "AI_MODEL_FILENAME" "$_af"
            update_env_var "AI_MODEL_URL" "$_au"
            update_env_var "AI_MODEL_MIN_SIZE" "${_am:-21000000000}"
            export AI_MODEL_ID="$_arc_id" AI_MODEL_FILENAME="$_af" AI_MODEL_URL="$_au" AI_MODEL_MIN_SIZE="${_am:-21000000000}"
            MODEL_NAME="$_af"
            MODEL_URL="$_au"
        fi
    fi

    # Self-heal: when the dashboard's "Start AI" path fires without first POSTing
    # /api/ai/model (e.g. binary present but service was 'disabled' after a system
    # upgrade), .env is missing AI_MODEL_FILENAME/URL. Rather than dying, look up
    # the model from platform_models.json — prefer AI_MODEL_ID if present,
    # otherwise the default — and persist back to .env so future calls succeed.
    if [[ -z "$MODEL_NAME" || -z "$MODEL_URL" ]]; then
        if [[ ! -f "$MODELS_FILE" ]] || ! command -v jq >/dev/null 2>&1; then
            die "No AI model configured and platform_models.json/jq unavailable to recover."
        fi
        local resolved_id
        if [[ -n "${AI_MODEL_ID:-}" ]]; then
            resolved_id="$AI_MODEL_ID"
            log_warn "AI_MODEL_FILENAME/URL missing from .env; rehydrating from platform_models.json for id='$resolved_id'."
        else
            resolved_id=$(jq -r --arg dtag "${HB_PLATFORM_TAG:-}-${HB_GPU_DRIVER:-none}" --arg tag "${HB_PLATFORM_TAG:-}" \
                '.platform_defaults[$dtag] // .platform_defaults[$tag] // .default // (.models[] | select(.default == true) | .id) // empty' \
                "$MODELS_FILE" 2>/dev/null)
            [[ -z "$resolved_id" ]] && resolved_id=$(jq -r '.models[0].id // empty' "$MODELS_FILE" 2>/dev/null)
            log_warn "No AI model selected in .env; defaulting to '$resolved_id' from platform_models.json."
        fi
        if [[ -z "$resolved_id" ]]; then
            die "No AI model configured. Please select a model in the dashboard before installing."
        fi
        local r_file r_url r_min
        r_file=$(jq -r --arg id "$resolved_id" '.models[] | select(.id == $id) | .filename // empty' "$MODELS_FILE" 2>/dev/null)
        r_url=$(jq  -r --arg id "$resolved_id" '.models[] | select(.id == $id) | .url      // empty' "$MODELS_FILE" 2>/dev/null)
        r_min=$(jq  -r --arg id "$resolved_id" '.models[] | select(.id == $id) | .min_size_bytes // 1000000000' "$MODELS_FILE" 2>/dev/null)
        if [[ -z "$r_file" || -z "$r_url" ]]; then
            die "Could not resolve filename/url for model id '$resolved_id' in platform_models.json."
        fi
        update_env_var "AI_MODEL_ID"       "$resolved_id"
        update_env_var "AI_MODEL_FILENAME" "$r_file"
        update_env_var "AI_MODEL_URL"      "$r_url"
        update_env_var "AI_MODEL_MIN_SIZE" "$r_min"
        MODEL_NAME="$r_file"
        MODEL_URL="$r_url"
        export AI_MODEL_ID="$resolved_id" AI_MODEL_FILENAME="$r_file" AI_MODEL_URL="$r_url" AI_MODEL_MIN_SIZE="$r_min"
    fi

    local MODEL_PATH="${HOMEBRAIN_HOME}/models/${MODEL_NAME}"
    # Parse ctx_size and extra_flags from platform_models.json for the selected model
    # (they were baked in by generate_llama_service, no need to keep in .env)
    #
    # Every field resolves as profiles[<platform tag>].<field> first, then the
    # model's top-level value. The committed flags encode a specific machine —
    # `-ot ...exps=CPU` offloads half the experts because 16 GB of VRAM cannot
    # hold them, `--threads 6` is a 6-core part — so they are a property of the
    # model *and* the hardware, not of the model alone. Models with no `profiles`
    # key resolve exactly as they did before profiles existed.
    local CTX_SIZE="8192"
    local EXTRA_FLAGS=""
    local MIN_HEALTHY_VRAM=""
    local MMPROJ_NAME="" MMPROJ_URL="" MMPROJ_MIN=""
    local PLE_NAME="" PLE_URL="" PLE_MIN=""
    local WHISPER_GPU=false
    if [[ -f "$MODELS_FILE" ]] && [[ -n "$MODEL_NAME" ]]; then
        # Derive model id from filename (strip extension)
        local model_id
        model_id=$(echo "$MODEL_NAME" | sed 's/\.gguf$//')
        local _sel='.models[] | select(.id == $id)'
        # Driver-specific key first (x86_64-sycl-xe), then the shared tag,
        # so an Arc profile cannot change the RX 9060 XT.
        local _prof='(.profiles[$dtag] // .profiles[$tag] // {})'
        local _dtag="${HB_PLATFORM_TAG}-${HB_GPU_DRIVER:-none}"
        CTX_SIZE=$(jq -r --arg id "$model_id" --arg tag "$HB_PLATFORM_TAG" --arg dtag "$_dtag" \
            "($_sel | ${_prof}.context_window // .context_window) // .llama_server.ctx_size // 8192" \
            "$MODELS_FILE" 2>/dev/null || echo "8192")
        EXTRA_FLAGS=$(jq -r --arg id "$model_id" --arg tag "$HB_PLATFORM_TAG" --arg dtag "$_dtag" \
            "($_sel | ${_prof}.extra_flags // .extra_flags) // .llama_server.extra_flags // \"\"" \
            "$MODELS_FILE" 2>/dev/null || echo "")
        # Optional: healthy-allocation memory watermark. When set, a successful
        # start that comes up well below this value means the compute buffer was
        # starved by memory pressure (see verify_llama_allocation).
        MIN_HEALTHY_VRAM=$(jq -r --arg id "$model_id" --arg tag "$HB_PLATFORM_TAG" --arg dtag "$_dtag" \
            "($_sel | ${_prof}.min_healthy_vram_mb // .min_healthy_vram_mb) // empty" \
            "$MODELS_FILE" 2>/dev/null || echo "")
        # Optional sidecar vision projector. A profile can carry one without
        # the shared catalog entry doing so, so an Arc vision quant does not
        # attach the encoder on the 16 GB card. Without --mmproj the language
        # model still loads and images do not.
        MMPROJ_NAME=$(jq -r --arg id "$model_id" --arg tag "$HB_PLATFORM_TAG" --arg dtag "$_dtag" \
            "($_sel | ${_prof}.mmproj_filename // .mmproj_filename) // empty" "$MODELS_FILE" 2>/dev/null || echo "")
        MMPROJ_URL=$(jq -r --arg id "$model_id" --arg tag "$HB_PLATFORM_TAG" --arg dtag "$_dtag" \
            "($_sel | ${_prof}.mmproj_url // .mmproj_url) // empty" "$MODELS_FILE" 2>/dev/null || echo "")
        MMPROJ_MIN=$(jq -r --arg id "$model_id" --arg tag "$HB_PLATFORM_TAG" --arg dtag "$_dtag" \
            "($_sel | ${_prof}.mmproj_min_size_bytes // .mmproj_min_size_bytes) // empty" "$MODELS_FILE" 2>/dev/null || echo "")
        # Optional sidecar per-layer embedding table (Qwen4's n-gram "engram"),
        # which the publisher ships as the model's second GGUF split. It is
        # stored under its own name and passed with --ple, so the main file can
        # keep a plain name and quants with the same table can share one copy.
        # Without it the model does not load at all.
        PLE_NAME=$(jq -r --arg id "$model_id" --arg tag "$HB_PLATFORM_TAG" --arg dtag "$_dtag" \
            "($_sel | ${_prof}.ple_filename // .ple_filename) // empty" "$MODELS_FILE" 2>/dev/null || echo "")
        PLE_URL=$(jq -r --arg id "$model_id" --arg tag "$HB_PLATFORM_TAG" --arg dtag "$_dtag" \
            "($_sel | ${_prof}.ple_url // .ple_url) // empty" "$MODELS_FILE" 2>/dev/null || echo "")
        PLE_MIN=$(jq -r --arg id "$model_id" --arg tag "$HB_PLATFORM_TAG" --arg dtag "$_dtag" \
            "($_sel | ${_prof}.ple_min_size_bytes // .ple_min_size_bytes) // empty" "$MODELS_FILE" 2>/dev/null || echo "")
        # Optional: speech-to-text fits on the GPU next to this model (set_whisper_device)
        WHISPER_GPU=$(whisper_gpu_wanted "$model_id")
    fi
    # Download before the fast path: a language GGUF already on disk must not
    # skip a projector that is not there yet, or the restarted server comes up
    # blind to images.
    if [[ -n "$MMPROJ_NAME" && -n "$MMPROJ_URL" ]]; then
        local mmproj_path="${HOMEBRAIN_HOME}/models/${MMPROJ_NAME}"
        log_info "Vision projector configured: ${MMPROJ_NAME}"
        download_model "$MMPROJ_NAME" "$MMPROJ_URL" "$mmproj_path" "${MMPROJ_MIN:-1}"
        case " $EXTRA_FLAGS " in
            *" --mmproj "*) ;;
            *) EXTRA_FLAGS="${EXTRA_FLAGS} --mmproj ${mmproj_path}" ;;
        esac
    fi
    if [[ -n "$PLE_NAME" && -n "$PLE_URL" ]]; then
        local ple_path="${HOMEBRAIN_HOME}/models/${PLE_NAME}"
        log_info "Per-layer embedding table configured: ${PLE_NAME}"
        download_model "$PLE_NAME" "$PLE_URL" "$ple_path" "${PLE_MIN:-1}"
        case " $EXTRA_FLAGS " in
            *" --ple "*) ;;
            *) EXTRA_FLAGS="${EXTRA_FLAGS} --ple ${ple_path}" ;;
        esac
    fi
    local MIN_SIZE="${AI_MODEL_MIN_SIZE:-1000000000}"
    local LLAMA_BIN
    LLAMA_BIN=$(get_llama_bin_path)
    local HEALTH_URL="http://127.0.0.1:8001/health"

    # --- [1/5] Fast-path: binary and complete model already present ---
    # Size check matters: a partial download (file exists but < MIN_SIZE) would
    # otherwise short-circuit straight to llama-server start, which would then
    # hang for the full health timeout trying to load a truncated GGUF.
    log_info "[1/5] Checking for existing llama-server installation..."
    local existing_size=0
    [[ -f "$MODEL_PATH" ]] && existing_size=$(stat --format=%s "$MODEL_PATH" 2>/dev/null || echo 0)
    if [[ -x "$LLAMA_BIN" ]] && [[ "$existing_size" -gt "$MIN_SIZE" ]]; then
        log_info "llama-server and model already present. Syncing service and starting..."
        generate_llama_service "$LLAMA_BIN" "$MODEL_PATH" "$CTX_SIZE" "$EXTRA_FLAGS"
        systemctl daemon-reload
        systemctl enable llama-server
        # whisper leaves the GPU before a model without room for it loads, and
        # comes back once a model with room is up
        [[ "$WHISPER_GPU" == true ]] || set_whisper_device cpu
        systemctl restart llama-server
        enable_gpu_recover_timer
        wait_for_llama_health "$HEALTH_URL" 600 || return 1
        verify_llama_allocation "$HEALTH_URL" "$MIN_HEALTHY_VRAM"
        [[ "$WHISPER_GPU" != true ]] || set_whisper_device gpu
        return 0
    fi

    # --- [2/5] & [3/5] Install binary (platform-specific) ---
    if ! check_internet; then
        die "No internet connection. Cannot install llama-server."
    fi

    log_info "[2/5] Installing llama-server for ${HB_PLATFORM_TAG}..."
    install_llamacpp

    LLAMA_BIN=$(get_llama_bin_path)
    [[ -x "$LLAMA_BIN" ]] || die "llama-server binary not found at $LLAMA_BIN"
    log_info "[3/5] Binary ready: $LLAMA_BIN"

    # --- [4/5] Download model ---
    log_info "[4/5] Downloading model..."
    download_model "$MODEL_NAME" "$MODEL_URL" "$MODEL_PATH" "$MIN_SIZE"

    # --- [5/5] Deploy service and start ---
    log_info "[5/5] Deploying llama-server service..."
    generate_llama_service "$LLAMA_BIN" "$MODEL_PATH" "$CTX_SIZE" "$EXTRA_FLAGS"
    systemctl daemon-reload
    [[ "$WHISPER_GPU" == true ]] || set_whisper_device cpu
    systemctl enable --now llama-server
    enable_gpu_recover_timer

    wait_for_llama_health "$HEALTH_URL" 600 || return 1
    verify_llama_allocation "$HEALTH_URL" "$MIN_HEALTHY_VRAM"
    [[ "$WHISPER_GPU" != true ]] || set_whisper_device gpu
    return 0
}

# Helper: poll llama-server health endpoint
wait_for_llama_health() {
    local url="$1"
    local timeout="$2"
    local elapsed=0

    log_info "Waiting for llama-server to load model (up to ${timeout}s)..."
    while [[ $elapsed -lt $timeout ]]; do
        if curl -sf --max-time 3 "$url" >/dev/null 2>&1; then
            log_info "llama-server is healthy on port 8001."
            return 0
        fi
        sleep 10
        elapsed=$((elapsed + 10))
        if (( elapsed % 60 == 0 )); then
            log_info "Still loading model... (${elapsed}s/${timeout}s)"
        fi
    done

    log_error "llama-server did not pass health check within ${timeout}s."
    log_error "Check: journalctl -u llama-server -n 50"
    return 1
}

# Helper: GPU memory currently in use, in MiB.
# Echoes nothing when the platform has no usable reading — callers must treat
# empty as "unknown", never as zero. `mem_info_vram_*` is an amdgpu-only sysfs
# interface, so on any other driver the old version of this returned 0 and every
# comparison against it silently meant "starved".
_gpu_mem_used_mb() {
    case "${HB_GPU_DRIVER:-none}" in
        amdgpu)
            # First DRM card with more than 4 GiB total, so an integrated GPU
            # (small carve-out) is never mistaken for the inference card.
            local d
            for d in /sys/class/drm/card*/device; do
                [[ -r "$d/mem_info_vram_used" ]] || continue
                [[ "$(cat "$d/mem_info_vram_total" 2>/dev/null || echo 0)" -gt 4294967296 ]] || continue
                echo $(( $(cat "$d/mem_info_vram_used") / 1048576 ))
                return 0
            done
            ;;
        nvidia)
            command -v nvidia-smi >/dev/null 2>&1 || return 0
            nvidia-smi --query-gpu=memory.used --format=csv,noheader,nounits 2>/dev/null \
                | head -1 | tr -dc '0-9'
            ;;
    esac
}

# Helper: guard against silent compute-buffer starvation.
# The MTP flagship config sits ~100 MiB under the 16 GB ceiling. If llama-server
# allocates while another GPU consumer is busy (whisper mid-transcription) or a
# prior instance has not finished releasing VRAM, the Vulkan backend quietly
# shrinks its compute buffer (warns only) — and MTP loses its entire speedup
# (~43 -> ~27 t/s) while paradoxically using *less* VRAM. The unit's ExecStartPre
# VRAM gate prevents this on a clean start; this is the belt-and-braces check on
# the model-switch / update path (which is how the degraded server first shipped).
# When the model declares a healthy-allocation watermark, a start that lands well
# below it is restarted (ExecStartPre holds the retry until VRAM drains).
# Never fails the caller: a degraded-but-serving model still answers requests.
verify_llama_allocation() {
    local health_url="$1" min_vram="$2"
    [[ -n "$min_vram" && "$min_vram" != "null" && "$min_vram" -gt 0 ]] 2>/dev/null || return 0

    # A watermark you cannot measure is not a watermark. Unified-memory parts
    # have no discrete VRAM figure at all, and a driver with no reader would
    # compare against nothing and "fail" forever — restarting a perfectly
    # healthy server twice on every single start.
    if [[ "${HB_GPU_MEMORY:-none}" == "unified" ]]; then
        log_info "Skipping the GPU memory watermark check: ${HB_GPU_DRIVER} memory is unified with system RAM."
        return 0
    fi
    if [[ -z "$(_gpu_mem_used_mb)" ]]; then
        log_info "Skipping the GPU memory watermark check: no reading available for driver '${HB_GPU_DRIVER:-none}'."
        return 0
    fi

    local attempt used
    for attempt in 1 2 3; do
        sleep 5  # let the allocation settle after the health endpoint comes up
        used=$(_gpu_mem_used_mb)
        [[ -n "$used" ]] || { log_info "GPU memory reading disappeared mid-check; treating allocation as OK."; return 0; }
        if [[ "$used" -ge "$min_vram" ]]; then
            log_info "llama-server allocation OK (${used} MiB ≥ ${min_vram} MiB healthy watermark)."
            return 0
        fi
        log_warn "llama-server came up degraded: ${used} MiB < ${min_vram} MiB healthy watermark — compute buffer likely starved by GPU memory pressure."
        if [[ "$attempt" -lt 3 ]]; then
            log_warn "Restarting llama-server (retry ${attempt}/2); ExecStartPre will wait for VRAM to drain first..."
            systemctl restart llama-server
            wait_for_llama_health "$health_url" 600 || { log_error "llama-server failed health check during degradation retry."; return 0; }
        fi
    done
    log_warn "llama-server still below the healthy VRAM watermark after retries; serving in a degraded state. Inspect 'journalctl -u llama-server' for 'compute buffer size … does not match expectation' and free GPU memory before the next restart."
    return 0
}

# --- Helper: Setup whisper-server (speech-to-text) ---

install_whisper_server() {
    local force="${1:-false}"
    local WHISPER_INSTALL_DIR="${HOMEBRAIN_HOME}/ai-runtime/whisper-server"
    local WHISPER_BIN="${WHISPER_INSTALL_DIR}/whisper-server"

    if [[ "$force" != "true" ]] && [[ -x "$WHISPER_BIN" ]]; then
        log_info "whisper-server binary already present at $WHISPER_BIN."
        return 0
    fi

    # Pin to a known-good whisper.cpp tag from versions.json. Build is from
    # source (upstream ships no Linux prebuilts) and runs only at provision
    # time — not on dashboard update — to keep updates fast and avoid
    # compile-time failures (apt drift, header skew) breaking voice control
    # on existing devices. Bumping git_ref affects fresh installs only.
    load_versions
    local whisper_ref="${WHISPER_GIT_REF:-master}"

    log_info "Installing build dependencies for whisper.cpp..."
    wait_for_apt_lock
    export DEBIAN_FRONTEND=noninteractive
    apt-get update -qq
    apt-get install -y -qq cmake g++ git ffmpeg \
        mesa-vulkan-drivers libvulkan-dev libvulkan1 vulkan-tools glslc 2>/dev/null \
        || log_warn "Some dependency installs returned non-zero."

    local src_dir="/tmp/whisper.cpp"
    if [[ -d "$src_dir/.git" ]]; then
        log_info "Updating existing whisper.cpp source to ${whisper_ref}..."
        git -C "$src_dir" fetch --depth 1 origin "$whisper_ref" 2>/dev/null || true
        git -C "$src_dir" checkout -q "$whisper_ref" 2>/dev/null || true
    else
        log_info "Cloning whisper.cpp at ${whisper_ref}..."
        rm -rf "$src_dir"
        git clone --depth 1 --branch "$whisper_ref" \
            https://github.com/ggml-org/whisper.cpp.git "$src_dir" \
            || die "Failed to clone whisper.cpp at ${whisper_ref}"
    fi

    log_info "Building whisper-server with Vulkan GPU support..."
    cd "$src_dir"
    rm -rf build
    cmake -B build \
        -DGGML_VULKAN=ON \
        -DBUILD_SHARED_LIBS=OFF \
        -DCMAKE_BUILD_TYPE=Release \
        || { log_error "CMake configure failed"; return 1; }
    cmake --build build --target whisper-server -j"$(nproc)" \
        || { log_error "whisper-server build failed"; return 1; }

    mkdir -p "$WHISPER_INSTALL_DIR"
    cp build/bin/whisper-server "$WHISPER_BIN"
    chmod +x "$WHISPER_BIN"
    [[ -x "$WHISPER_BIN" ]] || die "whisper-server binary not found after build"
    log_info "Installed whisper-server: $WHISPER_BIN"
}

generate_whisper_services() {
    local bin_path="$1" model_path="$2"
    local internal_port=8003   # whisper-server listens here (WAV only)
    local proxy_port=8002      # proxy listens here (any format → WAV)

    # --- whisper-server (internal, WAV-only) ---
    # --no-gpu: run speech-to-text on CPU so the 35B LLM keeps the full 16 GB VRAM
    # (frees ~777 MiB — the headroom that lets the LLM run >=80K context without
    # compute-buffer eviction). See docs/BENCHMARKS.md (2026-06-17 headroom sweep).
    # This is the default and the fallback; set_whisper_device moves whisper to
    # the GPU with a drop-in when the model's profile leaves room (whisper_gpu).
    cat > /etc/systemd/system/whisper-server.service <<EOF
[Unit]
Description=whisper.cpp speech-to-text server
After=network.target

[Service]
Type=simple
User=${HOMEBRAIN_USER}
Group=${HOMEBRAIN_USER}
WorkingDirectory=$(dirname "$bin_path")
Environment="LD_LIBRARY_PATH=$(dirname "$bin_path")"
Environment="GGML_DISABLE_VULKAN=1"
ExecStart=${bin_path} \\
  --model ${model_path} \\
  --host 127.0.0.1 \\
  --port ${internal_port} \\
  --inference-path /v1/audio/transcriptions \\
  --no-gpu

Restart=always
RestartSec=10
TimeoutStartSec=120
OOMScoreAdjust=-300
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
EOF
    chmod 644 /etc/systemd/system/whisper-server.service

    # --- whisper-proxy (converts OGG/Opus → WAV for whisper-server) ---
    # Telegram delivers voice notes as OGG/Opus; whisper.cpp only accepts WAV.
    # The proxy converts via ffmpeg before forwarding to whisper-server.
    local proxy_script="${HOMEBRAIN_HOME}/ai-runtime/whisper-proxy/whisper_proxy.py"
    cp "${SCRIPT_DIR}/whisper_proxy.py" "$proxy_script"
    chown "${HOMEBRAIN_USER}:${HOMEBRAIN_USER}" "$proxy_script"

    cat > /etc/systemd/system/whisper-proxy.service <<EOF
[Unit]
Description=Whisper audio format proxy (OGG->WAV)
After=whisper-server.service
Requires=whisper-server.service

[Service]
Type=simple
User=${HOMEBRAIN_USER}
Group=${HOMEBRAIN_USER}
Environment="WHISPER_UPSTREAM=http://127.0.0.1:${internal_port}"
Environment="WHISPER_PROXY_PORT=${proxy_port}"
ExecStart=/usr/bin/python3 ${proxy_script}
Restart=always
RestartSec=5
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target whisper-server.service
EOF
    chmod 644 /etc/systemd/system/whisper-proxy.service
}

# --no-gpu disables inference offload but still enumerates Vulkan devices.
# Apply the backend opt-out to existing installations without rebuilding or
# changing their model, port, or other service settings.
refresh_whisper_runtime() {
    [[ -f /etc/systemd/system/whisper-server.service ]] || return 0
    # Requires= stops the proxy with Whisper. Give existing enabled proxies
    # the same reverse start dependency as a fresh install and repair a missed start.
    if [[ -f /etc/systemd/system/whisper-proxy.service && ! -L /etc/systemd/system/whisper-server.service.wants/whisper-proxy.service ]] \
        && systemctl is-enabled --quiet whisper-proxy; then
        systemctl add-wants whisper-server.service whisper-proxy.service
        if systemctl is-active --quiet whisper-server; then
            systemctl start whisper-proxy
        fi
    fi
    local dir=/etc/systemd/system/whisper-server.service.d
    local content=$'[Service]\nEnvironment="GGML_DISABLE_VULKAN=1"'
    [[ "$(cat "$dir/10-cpu-only.conf" 2>/dev/null || true)" != "$content" ]] || return 0
    mkdir -p "$dir"
    printf '%s\n' "$content" > "$dir/10-cpu-only.conf"
    systemctl daemon-reload
    local server=0 proxy=0
    systemctl is-active --quiet whisper-server && server=1
    systemctl is-active --quiet whisper-proxy && proxy=1
    if [[ "$server" == 1 ]]; then
        systemctl restart whisper-server
        [[ "$proxy" == 0 ]] || systemctl start whisper-proxy
    fi
}

# Speech-to-text on the GPU, where the language model leaves room for it.
# The unit above runs whisper on the CPU, the default for every card. A model
# profile sets whisper_gpu when it leaves room next to it: on the B60, Qwen4 at
# 196K leaves about 1.1 GiB and whisper large-v3-turbo takes 841 MiB, with at
# least 235 MiB still free after fills, images and the keep-alive. A voice note
# then takes 0.6-2.5 s instead of 16-45 s (docs/BENCHMARKS.md, 2026-12-13).
# The placement is a drop-in, so the unit itself stays the CPU fallback.

# model id -> "true" when its profile for this platform puts whisper on the GPU
whisper_gpu_wanted() {
    local models_file="${SCRIPT_DIR}/../config/platform_models.json"
    [[ -n "${1:-}" && -f "$models_file" ]] || { echo false; return 0; }
    jq -r --arg id "$1" --arg tag "${HB_PLATFORM_TAG:-}" --arg dtag "${HB_PLATFORM_TAG:-}-${HB_GPU_DRIVER:-none}" \
        '[.models[] | select(.id == $id) | ((.profiles[$dtag] // .profiles[$tag] // {}).whisper_gpu // .whisper_gpu)]
         | first // false' "$models_file" 2>/dev/null || echo false
}

# The unit's command without --no-gpu, with Vulkan back on. Intel's Vulkan
# driver also offers a copy-engine queue, which ggml takes for its uploads;
# copies on the Arc copy engine crashed the GPU in September, so it is hidden
# and uploads run on the render queue.
_whisper_gpu_dropin() {
    local unit=/etc/systemd/system/whisper-server.service cmd
    cmd=$(awk '/^ExecStart=/ {on = 1} on {line = $0; sub(/\\$/, "", line); printf "%s ", line; if ($0 !~ /\\$/) exit}' "$unit" \
        | sed -e 's/^ExecStart=//' -e 's/ --no-gpu / /' | tr -s ' ' | sed 's/ $//')
    [[ -n "$cmd" ]] || return 1
    printf '%s\n' '# Written by set_whisper_device: the language model leaves room for speech-to-text on the GPU.' \
        '[Service]' \
        'UnsetEnvironment=GGML_DISABLE_VULKAN' \
        'Environment="ANV_QUEUE_OVERRIDE=b=0"' \
        'ExecStart=' \
        "ExecStart=${cmd}"
}

# gpu | cpu [--no-restart]. Restarts whisper (and its proxy) only on a change.
# Callers move whisper to the CPU before the language model starts and to the
# GPU once it is healthy, so the two never need more than the card has.
set_whisper_device() {
    local mode="$1" restart="${2:-}" dropin=/etc/systemd/system/whisper-server.service.d/20-gpu.conf want="" have
    [[ -f /etc/systemd/system/whisper-server.service ]] || return 0
    if [[ "$mode" == gpu ]]; then
        want=$(_whisper_gpu_dropin) || { log_warn "whisper-server.service has no ExecStart; speech-to-text stays on the CPU."; return 0; }
    fi
    have=$(cat "$dropin" 2>/dev/null || true)
    [[ "$want" != "$have" ]] || return 0
    if [[ -n "$want" ]]; then
        mkdir -p "$(dirname "$dropin")"
        printf '%s\n' "$want" > "$dropin"
        log_info "Speech-to-text moves to the GPU."
    else
        rm -f "$dropin"
        log_info "Speech-to-text moves to the CPU."
    fi
    systemctl daemon-reload
    [[ "$restart" != "--no-restart" ]] || return 0
    local proxy=0
    systemctl is-active --quiet whisper-proxy && proxy=1
    if systemctl is-active --quiet whisper-server; then
        systemctl restart whisper-server || log_warn "whisper-server did not restart; check journalctl -u whisper-server."
        [[ "$proxy" == 0 ]] || systemctl start whisper-proxy || log_warn "whisper-proxy did not start."
    fi
    return 0
}

# The placement the configured model asks for. It moves whisper to the GPU only
# while the language model is up, so whatever it already holds is counted. A
# whisper already on the GPU gets its drop-in rewritten from the current unit,
# so a regenerated unit (new model or paths) never runs a stale command.
apply_whisper_device() {
    local restart="${1:-}" model_id="${AI_MODEL_FILENAME:-}"
    model_id="${model_id%.gguf}"
    if [[ "$(whisper_gpu_wanted "$model_id")" != true ]]; then
        set_whisper_device cpu "$restart"
    elif [[ -f /etc/systemd/system/whisper-server.service.d/20-gpu.conf ]] \
        || curl -sf -m 3 http://127.0.0.1:8001/health >/dev/null 2>&1; then
        set_whisper_device gpu "$restart"
    else
        log_info "The language model is not up; speech-to-text stays where it is."
    fi
}

setup_whisper_server() {
    log_info "=== Setting up whisper-server (speech-to-text) ==="
    load_env

    # GPU-only feature
    if [[ "$HAS_GPU" != "true" ]]; then
        log_info "Whisper STT requires a compatible GPU. Skipping."
        return 0
    fi

    # Read whisper model config from .env (or defaults from platform_models.json)
    local MODEL_NAME="${AI_WHISPER_MODEL_FILENAME:-}"
    local MODEL_URL="${AI_WHISPER_MODEL_URL:-}"
    local MIN_SIZE="${AI_WHISPER_MODEL_MIN_SIZE:-600000000}"
    local WHISPER_BIN="${HOMEBRAIN_HOME}/ai-runtime/whisper-server/whisper-server"

    # If no whisper model configured yet, pick the default from platform_models.json
    if [[ -z "$MODEL_NAME" || -z "$MODEL_URL" ]]; then
        local pm_file="${SCRIPT_DIR}/../config/platform_models.json"
        if [[ -f "$pm_file" ]] && command -v jq >/dev/null 2>&1; then
            MODEL_NAME=$(jq -r '.whisper.models[] | select(.default==true) | .filename' "$pm_file")
            MODEL_URL=$(jq -r '.whisper.models[] | select(.default==true) | .url' "$pm_file")
            MIN_SIZE=$(jq -r '.whisper.models[] | select(.default==true) | .min_size_bytes' "$pm_file")
            local MODEL_ID
            MODEL_ID=$(jq -r '.whisper.models[] | select(.default==true) | .id' "$pm_file")

            # Persist defaults to .env for future fast-path
            update_env_var "AI_WHISPER_MODEL_ID" "$MODEL_ID"
            update_env_var "AI_WHISPER_MODEL_FILENAME" "$MODEL_NAME"
            update_env_var "AI_WHISPER_MODEL_URL" "$MODEL_URL"
            update_env_var "AI_WHISPER_MODEL_MIN_SIZE" "$MIN_SIZE"
        else
            log_warn "No whisper model configured and cannot read defaults. Skipping."
            return 0
        fi
    fi

    local MODEL_PATH="${HOMEBRAIN_HOME}/models/${MODEL_NAME}"

    # --- [1/5] Fast-path: binary and model already present ---
    log_info "[1/5] Checking for existing whisper-server installation..."
    if [[ -x "$WHISPER_BIN" ]] && [[ -f "$MODEL_PATH" ]]; then
        log_info "whisper-server and model already present. Syncing services and starting..."
        generate_whisper_services "$WHISPER_BIN" "$MODEL_PATH"
        apply_whisper_device --no-restart
        systemctl daemon-reload
        systemctl enable whisper-server whisper-proxy
        systemctl restart whisper-server
        systemctl restart whisper-proxy
        wait_for_whisper_health 8002 120
        return $?
    fi

    if ! check_internet; then
        die "No internet connection. Cannot install whisper-server."
    fi

    # --- [2/5] Install ffmpeg (needed by proxy for OGG→WAV conversion) ---
    log_info "[2/5] Installing ffmpeg..."
    wait_for_apt_lock
    export DEBIAN_FRONTEND=noninteractive
    apt-get install -y -qq ffmpeg 2>/dev/null || log_warn "ffmpeg install returned non-zero."

    # --- [3/5] Build whisper-server from source ---
    log_info "[3/5] Building whisper-server (Vulkan)..."
    install_whisper_server

    # --- [4/5] Download model ---
    log_info "[4/5] Downloading whisper model..."
    download_model "$MODEL_NAME" "$MODEL_URL" "$MODEL_PATH" "$MIN_SIZE"

    # --- [5/5] Deploy services and start ---
    log_info "[5/5] Deploying whisper-server + proxy services..."
    generate_whisper_services "$WHISPER_BIN" "$MODEL_PATH"
    apply_whisper_device --no-restart
    systemctl daemon-reload
    systemctl enable --now whisper-server
    systemctl enable --now whisper-proxy

    wait_for_whisper_health 8002 120
    return $?
}

wait_for_whisper_health() {
    local port="$1"
    local timeout="$2"
    local elapsed=0

    log_info "Waiting for whisper-server to become ready (up to ${timeout}s)..."
    while [[ $elapsed -lt $timeout ]]; do
        if curl -sf --max-time 3 "http://127.0.0.1:${port}/health" >/dev/null 2>&1; then
            log_info "whisper-server is healthy on port ${port}."
            return 0
        fi
        sleep 5
        elapsed=$((elapsed + 5))
    done

    log_error "whisper-server did not pass health check within ${timeout}s."
    log_error "Check: journalctl -u whisper-server -n 50"
    return 1
}

# --- Helper: Setup OpenClaw AI Agent (system service) ---

# Echo the context window llama-server is ACTUALLY running with, read back
# from the generated unit rather than the catalog, so openclaw.json can never
# claim a window the server will refuse. Empty when the unit is not there yet.
#
# This is a function and not four inline lines because it has two callers and
# the second one used to be missing: `refresh_openclaw` passed an unset
# OC_CTX_SIZE (it is a local of setup_openclaw), so patch_openclaw_config fell
# through to its 131072 default. On a box running one of the 81920 Qwen slots
# that silently told OpenClaw it had 60% more context than llama-server would
# accept — and a contextWindow above the real one is unrecoverable by design:
# compaction is budgeted against a ceiling the server rejects first.
resolve_llama_ctx_size() {
    local service_file="/etc/systemd/system/llama-server.service"
    [[ -f "$service_file" ]] || return 0
    grep -oP -- '-ctx-size\s+\K[0-9]+' "$service_file" 2>/dev/null || true
}

# Write the HomeBrain systemd drop-in for the OpenClaw gateway.
#
# This exists for settings that have NO openclaw.json path. The Telegram
# isolated-ingress handler timeout is one: it is read only from
# OPENCLAW_TELEGRAM_SPOOLED_HANDLER_TIMEOUT_MS (or a programmatic opts field
# the CLI never sets), and its built-in default is
# ISOLATED_INGRESS_ADOPTION_STALL_MS = 5 * 60000, i.e. 300 s.
#
# 300 s is shorter than a real agent turn on a local model, and when it fires
# it does not just drop the update -- it aborts the in-flight turn. Observed
# on .58 2026-08-15 to the same millisecond:
#
#   15:41:20.728  context-engine compaction failed
#   15:41:20.735  Telegram isolated polling spool handler timed out behind
#                 update 617891637 after 300.3s; marking the update failed
#   15:41:20.753  [compaction-diag] outcome=failed detail=This_operation_was_aborted
#
# So the owner's question was answered by nothing at all, twice, while the
# agent was still working on it. A single compaction here is 150-500 s; the
# turn that message belonged to ran ~52 minutes end to end.
#
# `openclaw daemon install --force` regenerates the unit on every deploy, but
# drop-ins are separate files and survive that, which is why this is a drop-in
# and not an edit to the generated unit.
#
# NOTE: a hand-made `99-test-mitigations.conf` exists on .58 from 2026-05-24.
# It sorts after this file, so it wins on any key it also sets (it does not
# set this one). It is not tracked here; see the session notes.
write_openclaw_gateway_dropin() {
    # Defaulted rather than bare: refresh_openclaw runs this after a load_env
    # that is allowed to fail, and a bare ${HOMEBRAIN_HOME} would abort the
    # whole refresh under `set -u`.
    local hb_home="${HOMEBRAIN_HOME:-/home/homebrain}"
    local hb_user="${HOMEBRAIN_USER:-homebrain}"
    local dropin_dir="${hb_home}/.config/systemd/user/openclaw-gateway.service.d"
    local dropin="${dropin_dir}/10-homebrain-timeouts.conf"

    mkdir -p "$dropin_dir" || {
        log_warn "Could not create $dropin_dir — gateway drop-in not written."
        return 0
    }

    # Written beside it and swapped in only when different: rewriting the same
    # content still moves the mtime, and systemd then flags the gateway as
    # changed on disk ("run daemon-reload") after every update. The temp name
    # does not end in .conf, so systemd never reads it.
    local tmp
    tmp=$(mktemp "${dropin}.XXXXXX") || {
        log_warn "Could not write $dropin_dir — gateway drop-in not written."
        return 0
    }
    cat > "$tmp" <<'DROPIN'
# Managed by HomeBrain (scripts/utilities.sh:write_openclaw_gateway_dropin).
# Edits are overwritten on every deploy.
[Service]
# Telegram isolated-ingress handler budget. Default is 300 s, which aborts any
# agent turn that outlives it -- including the compaction inside it. Sized for
# multi-hour agentic turns instead: this must be the OUTERMOST budget, larger
# than any per-turn or per-call timeout in openclaw.json.
Environment=OPENCLAW_TELEGRAM_SPOOLED_HANDLER_TIMEOUT_MS=14400000
DROPIN

    if cmp -s "$tmp" "$dropin"; then
        rm -f "$tmp"
    else
        chmod 644 "$tmp"
        mv -f "$tmp" "$dropin"
        log_info "Wrote gateway drop-in: $dropin"
    fi
    chown -R "${hb_user}:${hb_user}" "${hb_home}/.config/systemd" 2>/dev/null || true
}

# Absolute path of the drop-in above, so callers can diff it without
# duplicating the path and letting the two drift.
openclaw_gateway_dropin_path() {
    printf '%s/.config/systemd/user/openclaw-gateway.service.d/10-homebrain-timeouts.conf' \
        "${HOMEBRAIN_HOME:-/home/homebrain}"
}

openclaw_origins() {
    # Build allowed origins the OpenClaw Control UI accepts. The SPA does a
    # client-side check of `location.origin` against this list before it
    # touches the gateway WS; the proxy-side Origin rewriting we do server-side
    # doesn't help here because the check fires inside the user's browser.
    # Cover every way the dashboard is reachable: loopback, LAN IP, mDNS
    # name, and (when remote access is on) the private-network address.
    local lan_ip
    lan_ip=$(hostname -I 2>/dev/null | awk '{print $1}')
    local origins_jq='['
    origins_jq+='"http://localhost","http://127.0.0.1",'
    origins_jq+='"https://homebrain.local","https://homebrain.local:443",'
    if [[ -n "${lan_ip:-}" ]]; then
        origins_jq+="\"https://${lan_ip}\",\"https://${lan_ip}:443\","
    fi
    # The dashboard's private-network address (src/mesh.py DASHBOARD port).
    if [[ -n "${MESH_DOMAIN:-}" ]]; then
        origins_jq+="\"https://${MESH_DOMAIN}:4443\","
    fi
    origins_jq="${origins_jq%,}]"
    printf '%s\n' "$origins_jq"
}

# Patch openclaw.json model references to match the selected AI model
patch_openclaw_config() {
    local config_file="$1"
    local model_id="$2"
    local ctx_size="${3:-}"

    if [[ -z "$model_id" ]]; then
        log_warn "No AI_MODEL_ID set. Leaving openclaw.json model config as-is."
        return 0
    fi

    if ! command -v jq >/dev/null 2>&1; then
        log_warn "jq not found. Cannot patch openclaw config model references."
        return 0
    fi

    local origins
    origins=$(openclaw_origins)

    # Derive a stable gateway password from MASTER_PASSWORD so it survives
    # redeployment. The dashboard authenticates as a trusted proxy (below); this
    # is for the local CLI (`openclaw message send`, `openclaw agent`), which
    # reaches the gateway directly and reads it from the config.
    local gw_password=""
    if [[ -n "${MASTER_PASSWORD:-}" ]]; then
        gw_password=$(echo -n "${MASTER_PASSWORD}:openclaw-gateway" | sha256sum | cut -c1-32)
    else
        log_warn "MASTER_PASSWORD is unset — skipping gateway password derivation; password will remain empty"
    fi

    local jq_extra_args=()
    local jq_password_patch=""
    if [[ -n "$gw_password" ]]; then
        jq_extra_args=(--arg gw_password "$gw_password")
        jq_password_patch='| .gateway.auth.password = $gw_password'
    fi

    # web_search goes to the box's SearXNG container. Name the provider only
    # once its plugin is installed.
    local jq_search_patch=""
    if [[ -n "$(searxng_plugin_version)" ]]; then
        jq_search_patch='| .tools.web.search.provider = "searxng" | .plugins.entries.searxng.config.webSearch.baseUrl = "http://127.0.0.1:8888"'
    fi

    # The agent browses through homebrain-browser (scripts/mcp-browser.py) once
    # the camofox container is installed. Turn OpenClaw's own Chrome-driven
    # browser tool off then. Until then, a box keeps the Chrome it had.
    local jq_browser_patch='| .browser.noSandbox = true'
    if camofox_installed; then
        jq_browser_patch='| .plugins.entries.browser.enabled = false | del(.browser)'
        jq_browser_patch+=' | (if (.agents.entries.main.tools.alsoAllow | type) == "array"'
        jq_browser_patch+=' then .agents.entries.main.tools.alsoAllow -= ["browser"] else . end)'
    fi

    # Heartbeat prompt is a workspace-adjacent template so the jq program
    # does not have to embed a multi-line string. Empty means leave the
    # OpenClaw default (missing file only — the compaction test asserts
    # the patched prompt matches this template).
    local hb_prompt=""
    local hb_prompt_file="${SCRIPT_DIR}/../config/openclaw-workspace/heartbeat.prompt"
    if [[ -f "$hb_prompt_file" ]]; then
        hb_prompt=$(cat "$hb_prompt_file")
    fi
    jq_extra_args+=(--arg hb_prompt "$hb_prompt")

    # Per-generation token ceiling, resolved from the catalog the same way
    # every other per-model value is (profiles[<platform tag>] first, then the
    # model's top-level key). Unlike contextWindow — which is read back from
    # the generated llama-server unit so it reflects what is actually running —
    # this has no runtime source to parse, so the catalog is authoritative.
    # An unknown model (hand-edited AI_MODEL_ID, catalog not yet synced) falls
    # back to 8192, which is the measured default-model value.
    local models_file="${SCRIPT_DIR}/../config/platform_models.json"
    local max_tokens=""
    if [[ -f "$models_file" ]] && command -v jq >/dev/null 2>&1; then
        max_tokens=$(jq -r --arg id "$model_id" --arg tag "${HB_PLATFORM_TAG:-}" \
            --arg dtag "${HB_PLATFORM_TAG:-}-${HB_GPU_DRIVER:-none}" \
            '(.models[] | select(.id == $id)
              | ((.profiles[$dtag] // .profiles[$tag] // {}).max_tokens // .max_tokens)) // empty' \
            "$models_file" 2>/dev/null || echo "")
    fi
    [[ "$max_tokens" =~ ^[0-9]+$ ]] || max_tokens=8192

    # OpenClaw's own thinking level, mirrored from the model's server-side
    # reasoning knob so the two layers cannot disagree.
    #
    # They are separate transports: llama-server takes the level as a chat
    # template kwarg (--chat-template-kwargs), while OpenClaw sends its
    # thinkingDefault as the OpenAI-style `reasoning_effort` request field.
    # Whether the request field matters depends on the kwarg's name:
    # - Glimmer 1.0 reads reasoning_strength. On .58 (2026-08-15) the request
    #   field changed nothing: low/medium/xhigh gave byte-identical replies,
    #   while the kwarg moved the reasoning from 91 to 244 tokens.
    # - Glimmer 1.5 and the Qwen 27B read reasoning_effort (#176), and
    #   llama-server writes the request field over that kwarg. For them
    #   thinkingDefault IS the level: on .69 (2026-12-21) /apply-template gave
    #   "Reasoning strength: 8." for low and 256 for high, whatever the kwarg.
    # Mirroring keeps both cases right: the model runs the catalog level, and
    # the dashboard does not report "thinking=medium" for a model running
    # something else.
    #
    # Derived rather than hardcoded because the kwarg name is per model and
    # the level travels with it. Models that pin no level at all
    # (the 35B-A3B caps thinking with --reasoning-budget instead) yield empty,
    # and the key is then deleted so OpenClaw applies its own default rather
    # than inheriting a stale value from a previously selected model.
    local think_level=""
    if [[ -f "$models_file" ]] && command -v jq >/dev/null 2>&1; then
        think_level=$(jq -r --arg id "$model_id" --arg tag "${HB_PLATFORM_TAG:-}" \
            --arg dtag "${HB_PLATFORM_TAG:-}-${HB_GPU_DRIVER:-none}" \
            '(.models[] | select(.id == $id)
              | ((.profiles[$dtag] // .profiles[$tag] // {}).extra_flags // .extra_flags)) // empty' \
            "$models_file" 2>/dev/null \
            | grep -oE '"reasoning_(strength|effort)"[[:space:]]*:[[:space:]]*"[a-z]+"' \
            | grep -oE '"[a-z]+"$' | tr -d '"' || echo "")
    fi
    # Anything outside the schema enum would fail config validation and stop
    # the gateway loading, so an unrecognised value is dropped, not passed on.
    case "$think_level" in
        off|minimal|low|medium|high|xhigh) ;;
        *) think_level="" ;;
    esac

    # OpenClaw attaches image bytes, and skips its separate caption call, only
    # when the catalog entry lists image input. Without that it posts the photo
    # to the default OpenAI vision model, which on this box is the Whisper
    # endpoint, and the chat model is told it cannot see the picture. A
    # projector on this platform's profile is what makes vision real.
    local vision="false"
    if [[ -f "$models_file" ]] && command -v jq >/dev/null 2>&1; then
        # Same condition setup_llama_server uses to pass --mmproj: a name
        # and a URL. A name alone attaches nothing.
        local mmproj=""
        mmproj=$(jq -r --arg id "$model_id" --arg tag "${HB_PLATFORM_TAG:-}" \
            --arg dtag "${HB_PLATFORM_TAG:-}-${HB_GPU_DRIVER:-none}" \
            '(.models[] | select(.id == $id)
              | (.profiles[$dtag] // .profiles[$tag] // {}) as $p
              | select(($p.mmproj_filename // .mmproj_filename) and ($p.mmproj_url // .mmproj_url))
              | "yes") // empty' \
            "$models_file" 2>/dev/null || echo "")
        [[ -n "$mmproj" ]] && vision="true"
    fi

    # Compaction by transcript size (see the jq program). The transport
    # estimates a request at chars / 3.2 and caps the reply at window minus
    # that, so compact while (transcript + fixed part + next message) / 3.2
    # still leaves a full max_tokens reply. The fixed part is the system
    # prompt and tool schemas, measured at 122k chars on .69 (budgeted 128k),
    # plus 48k for the next message and its tool results. 131072 / 16384
    # gives 191000 bytes; the 81920 Qwen slots get ~34k, a much shorter chat
    # between compactions, which is what that window holds under 2026.8.
    local transcript_bytes=$(( (${ctx_size:-131072} - max_tokens) * 16 / 5 - 176000 ))
    (( transcript_bytes >= 32768 )) || transcript_bytes=32768

    # Paired Telegram chats, for tools.elevated.allowFrom below. Read from
    # OpenClaw's pairing store with the dashboard's own helper.
    local elevated_telegram
    elevated_telegram=$(python3 -c 'import json, sys; sys.path.insert(0, sys.argv[1]); import activation; print(json.dumps(activation.telegram_paired_ids(sys.argv[2])))' \
        "${SCRIPT_DIR}/../src" "$(dirname "$config_file")" 2>/dev/null) || true
    [[ -n "$elevated_telegram" ]] || elevated_telegram='[]'

    # Chat timestamps and the prompt's date are in this zone. Without it the
    # agent sees the box's UTC and answers "09:20 UTC" when the owner means
    # 10:20. HA's zone is the owner's, and the one HA automations run in.
    local user_tz
    user_tz=$(ha_time_zone)

    jq --arg id "$model_id" --argjson ctx "${ctx_size:-131072}" --argjson origins "$origins" \
        --argjson max_tokens "$max_tokens" --arg think "$think_level" --arg vision "$vision" \
        --argjson transcript_bytes "$transcript_bytes" --argjson elevated_telegram "$elevated_telegram" \
        --arg user_tz "$user_tz" "${jq_extra_args[@]}" '
        # OpenClaw 2026.5+ schema makes both required and refuses to start
        # without them ("missing baseUrl" / "missing gateway.mode" → exit 78).
        # Existing configs migrated from older releases lacked these keys, so
        # we always (re)assert them. local mode is correct for the bundled
        # llama-server on 127.0.0.1; remote access is handled by the
        # manager and Caddy in front of the gateway, not by OpenClaw itself.
        .models.providers.llamacpp.baseUrl = "http://127.0.0.1:8001/v1" |
        # Auth fields on the llamacpp provider. Without these the embedded
        # agent fails every prompt with "No API key found for provider
        # llamacpp". The bundled llama-server does not actually validate
        # the key — any non-empty string is accepted — but OpenClaw still
        # requires the provider be auth-resolved before the agent will
        # dispatch. The 2026.5.12 config rewriter silently dropped
        # raw-string apiKey/api fields on writeback; later 2026.5.x builds
        # preserve them, but installs that touched 2026.5.12 still have
        # them missing. Re-assert idempotently so the fields self-heal
        # on every dashboard update. api openai-completions selects the
        # OpenAI-compat adapter llama-server speaks.
        .models.providers.llamacpp.apiKey = "1234" |
        .models.providers.llamacpp.api = "openai-completions" |
        .gateway.mode = (.gateway.mode // "local") |
        # Single-origin UX: the HomeBrain manager reverse-proxies the
        # OpenClaw Control UI under /openclaw, so the user reaches it via
        # the same master-password session as the dashboard (LAN and the
        # private network both work). basePath tells the gateway to mount its
        # static assets and API routes under that prefix; bind stays on
        # loopback because the manager is the only legitimate ingress.
        .gateway.bind = "loopback" |
        .gateway.controlUi.basePath = "/openclaw" |
        .models.providers.llamacpp.models[0].id = $id |
        .models.providers.llamacpp.models[0].name = $id |
        .models.providers.llamacpp.models[0].contextWindow = $ctx |
        # Ceiling on ONE generation, per model, from platform_models.json.
        # Left unset until 2026-08-15, which meant no ceiling at all: a single
        # call could run until it hit the context window. Measured on the
        # 16 GB box over 3 days (n=3860 generations, Muse Glimmer at xhigh):
        # p50=341, p95=2746, p99=5587, max=7302 tokens. At the live rate of
        # ~16 t/s that 7302-token tail is 7.6 minutes of silence for ONE call,
        # in a turn that makes many, and the box reads as "the agent never
        # replied" while it is simply still generating.
        #
        # The cap counts reasoning tokens too, so it has to clear whatever the
        # model spends thinking before it answers. It was per model (Glimmer
        # 8192, both Qwen entries 12288) and is now a flat 16384 everywhere.
        #
        # Truncation is not a soft failure here: a step cut mid-tool-call
        # emits malformed JSON, which fails the turn outright instead of
        # shortening it. So the cap is sized from the top down -- from what a
        # single call is allowed to cost -- not from the observed tail.
        # Worst case is a full-depth prefill plus a full-length generation,
        # and it has to fit the provider timeout above:
        #
        #   Glimmer   131072/287.6 = 456 s + 16384/16.0 = 1024 s -> 1480 s
        #   27B        81920/266.3 = 308 s + 16384/18.8 =  871 s -> 1179 s
        #   35B-A3B    81920/270.0 = 303 s + 16384/17.0 =  964 s -> 1267 s
        #
        # all inside the 1800 s provider ceiling, the worst at 82% of it.
        # That is the real constraint: ~24k is where a Glimmer generation
        # starts to outlive the HTTP timeout, converting a slow call into a
        # failed turn. Do not raise this without raising that first.
        #
        # 16384 is 2.2x the largest generation ever measured here (max=7302
        # over n=3860 at xhigh; p99=5587), so it is headroom for long agentic
        # turns rather than a response to observed truncation.
        .models.providers.llamacpp.models[0].maxTokens = $max_tokens |
        # llama.cpp puts Glimmer/Qwen thoughts in delta.reasoning_content
        # (deepseek-shaped). The openai-completions provider default is
        # thinkingFormat=openai, which does not surface that field even when
        # /reasoning stream is on. reasoning=true marks the model as
        # thinking-capable so the Control UI and /reasoning actually render it.
        .models.providers.llamacpp.models[0].reasoning = true |
        .models.providers.llamacpp.models[0].compat.thinkingFormat = "deepseek" |
        # llama-server compiles every tool schema into a GBNF grammar, and one
        # schema it cannot compile fails the whole request with 400 "JSON
        # schema conversion failed" -- every turn, not just the turn that
        # would use that tool. OpenClaw cleans the schemas for that when the
        # model declares the llamacpp profile: it drops `pattern` and any
        # maxLength of 2000 or more. Its built-in llama-cpp provider does this
        # by itself; a custom provider id like ours has to ask. A guard, not a
        # fix for a schema that fails today: on .69 (2026-12-21, OpenClaw
        # 2026.10.35, llama.cpp 07fd344) the scheduler schema compiled with and
        # without it. It costs nothing, and the next tool or MCP server that
        # ships an unanchored regex no longer takes every turn down with it.
        .models.providers.llamacpp.models[0].compat.toolSchemaProfile = "llamacpp" |
        # OpenClaw 2026.10 offers a custom model the levels off..high only. A
        # thinkingDefault above that is lowered on every turn, and the owner
        # gets a "Thinking level clamped to high" message after each reply.
        # The model really runs the catalog level (pinned server-side, see
        # think_level), so declare that level supported.
        (if $think == "" then del(.models.providers.llamacpp.models[0].compat.supportedReasoningEfforts)
         else .models.providers.llamacpp.models[0].compat.supportedReasoningEfforts = (["low", "medium", "high"] + [$think] | unique) end) |
        .models.providers.llamacpp.models[0].input = (if $vision == "true" then ["text", "image"] else ["text"] end) |
        # OpenClaw 2026.5+ removed agents.defaults.llm. The new
        # models.providers.<id>.timeoutSeconds is a per-request HTTP
        # timeout (schema minimum 1) — not the keep-model-warm knob
        # the legacy field was.
        #
        # This used to be left unset so the schema default applied. Measured
        # 2026-08-11 on the 16 GB box: a real agent turn carries ~32.7k tokens
        # of prompt, which prefills in 117 s at ~275 t/s — the default idle
        # timeout fires before the model emits its first token. The turn dies,
        # the harness retries, and the box reads as "the agent is looping"
        # while llama-server is simply still prefilling. A cold prompt cache
        # (any llama-server restart) makes it certain rather than occasional.
        #
        # An explicit generous ceiling instead. Assigning also overwrites any
        # stale 0 an earlier release wrote, which is what the old del() was
        # for — the schema rejects 0, so it must not survive.
        #
        # Raised 900 -> 1800 on 2026-08-14, when the 27B slot moved to an
        # 81920-token window. Worst case on the 16 GB box is a full-depth
        # prompt prefilling at ~270 t/s (~303 s) followed by a full maxTokens
        # completion at ~17 t/s; at the 12288 the 27B now carries that is
        # ~717 s, so ~1020 s all in — 57% of this ceiling.
        #
        # The two numbers stay coupled: raising max_tokens in
        # platform_models.json beyond ~24k would let one generation outlive
        # this timeout, converting a slow turn into a failed one. Re-measure
        # both before moving either. The llama-server --timeout default is
        # 3600, so 1800 stays the binding limit and the server will not cut
        # us off first.
        .models.providers.llamacpp.timeoutSeconds = 1800 |
        .agents.defaults.model.primary = ("llamacpp/" + $id) |
        # 2026.8 turned the defaults.models map into modelPolicy.allow.
        # Write the list and drop the map, so a model switch replaces the one
        # allowlist that counts instead of leaving the old model the only
        # one permitted.
        del(.agents.defaults.models) |
        .agents.defaults.modelPolicy.allow = [("llamacpp/" + $id)] |
        (if $user_tz == "" then . else .agents.defaults.userTimezone = $user_tz end) |
        # The OpenClaw schema default is 30m. HomeBrain wakes the local GPU
        # agent once an hour.
        .agents.defaults.heartbeat.every = "1h" |
        # A heartbeat turn must be able to absorb ONE compaction. Its session
        # is isolated from the Telegram chat (see isolatedSession below), but
        # it still accumulates a history of its own and so still trips the
        # threshold on its own schedule.
        #
        # Left unset, resolveHeartbeatTimeoutOverrideSeconds falls back to the
        # cadence capped at DEFAULT_HEARTBEAT_TIMEOUT_SECONDS, i.e. min(600,
        # 3600) = 600 s — half the compaction ceiling directly above. Caught
        # live on .58 2026-08-15 the moment compaction started succeeding
        # instead of failing fast: the heartbeat spent its whole budget in a
        # compaction, died on the lane deadline
        # (CommandLaneTaskTimeoutError, 600000 + the 30 s
        # EMBEDDED_RUN_LANE_TIMEOUT_GRACE_MS = the 630000 in the log), and
        # took the owner’s queued Telegram message down with it — that
        # message had been waiting 182 s behind it on the same lane.
        #
        # 3000 s clears the 1200 s compaction ceiling AND a full-length model
        # call (1800 s) in the same turn, while staying under the 3600 s
        # cadence so two heartbeats can never overlap. It was 1800 briefly,
        # which exactly equalled the per-call provider timeout — a heartbeat
        # that compacted and then made one slow call had no margin at all.
        #
        # The whole ordered set, innermost to outermost. Every one of these
        # bounds an agent turn somewhere, and the shortest always wins:
        #
        #   compaction        1200 s   one compaction pass
        #   provider          1800 s   ONE model call (HTTP)
        #   heartbeat         3000 s   one heartbeat turn
        #   telegram ingress 14400 s   one inbound update, i.e. a whole turn
        #                              (env var; see write_openclaw_gateway_dropin)
        #   agent run          48 h    schema default, deliberately untouched
        #
        # Twice now a fix here relocated the failure to the next-shortest
        # deadline that contained it rather than removing it. Before changing
        # any of these, walk the whole list.
        .agents.defaults.heartbeat.timeoutSeconds = 3000 |
        # Run heartbeats in their own session (<main>:heartbeat) rather than
        # the owner’s chat session.
        #
        # Sharing one session turned every hourly heartbeat into a ~150 s
        # window in which an owner message was silently swallowed.
        # messages.queue.mode defaults to "steer", so a message arriving while
        # a run is active is injected into THAT run instead of starting its
        # own turn. When the active run was a heartbeat, the answer inherited
        # the heartbeat’s delivery target — and heartbeat.target is unset,
        # which resolves to "none" — so the reply was written to the
        # transcript, where it is visible in the dashboard, and never sent to
        # Telegram. Seen live on .58 2026-08-15: an owner question arrived 53 s
        # into a heartbeat, the gateway logged "visible channel turn dispatched
        # with no queued reply payloads", the agent answered at 20:01:54, and
        # nothing ever reached the phone.
        #
        # The window was that wide because the heartbeat is the only turn that
        # busts the prompt cache: it runs with senderIsOwner=false, which
        # triggers an extra owner-only tools.deny (gateway, nodes). A different
        # tool list is a different prompt prefix, so the entire 53-73k context
        # re-prefilled every hour — cacheRead=0, ~147 s at ~360 t/s — while the
        # owner’s own back-to-back turns hit the cache in under a second.
        # Isolating the session fixes that too: the heartbeat now prefills its
        # own small history instead of the whole chat, and stops evicting the
        # chat’s KV cache on the way through.
        #
        # heartbeat.target is "none". That looks like a bug — no
        # heartbeat reply has ever been delivered on .58, 0 of 67 — but it is
        # correct here: the agent pings the user with the `message` tool
        # (action=send, channel=telegram) when a heartbeat finds something
        # worth interrupting for, which is a deliberate per-finding decision.
        # Setting a target instead delivers the heartbeat’s FINAL TEXT, which
        # is a full status summary every single hour. Tried live 2026-08-15 and
        # reverted: the two routes are not redundant, they are additive, and
        # the ackMaxChars/HEARTBEAT_OK suppression does not help because a real
        # summary is neither. Unset used to mean "none"; since 2026.9 it
        # means "owner", so it has to be written out.
        .agents.defaults.heartbeat.target = "none" |
        .agents.defaults.heartbeat.isolatedSession = true |
        # Isolated heartbeats have no chat transcript. lightContext drops
        # AGENTS.md / SOUL.md / MEMORY.md from the hourly prompt; the runner
        # appends the monitor scratch either way. Continuity is that
        # scratch, seeded by seed_heartbeat_scratch. Do not set lightContext
        # without a non-empty scratch — headings-only skips the run.
        .agents.defaults.heartbeat.lightContext = true |
        (if $hb_prompt == "" then .
         else .agents.defaults.heartbeat.prompt = $hb_prompt end) |
        # Mirror of the model catalog reasoning level; see the derivation
        # above. Empty means this model pins no level, in which case the key
        # is removed so OpenClaw falls back to its own default instead of
        # keeping whatever the previously selected model set.
        (if $think == "" then del(.agents.defaults.thinkingDefault)
         else .agents.defaults.thinkingDefault = $think end) |
        # Compaction strategy. Asserted because leaving it unset produced an
        # undeclared split: the seed template shipped "safeguard" from #2
        # onward, nothing ever re-applied it, and an upgraded box (.58) ended
        # up with no compaction block at all — i.e. running "default" while a
        # fresh install ran "safeguard". Whichever is right, boxes disagreeing
        # silently is not.
        #
        # "default" keeps the OpenClaw runtime auto-compaction that every
        # measurement in this file was taken against. "safeguard" is a
        # different pipeline: it disables that and substitutes its own, adding
        # structured summaries, recentTurnsPreserve, and identifierPolicy
        # (which is worth real money here — these transcripts are full of HA
        # entity ids and Nextcloud paths a loose summary would round off),
        # at up to 2x compaction wall time when its quality guard regenerates.
        # Revisit once the budgets below have a week of clean data; enable it
        # with qualityGuard.enabled=false to get the structure at 1x cost.
        .agents.defaults.compaction.mode = "default" |
        # --- Compaction budget -------------------------------------------
        # Both numbers are sized against a local llama-server, which is one
        # to two orders of magnitude slower than the hosted providers the
        # OpenClaw schema defaults were chosen for. Left at the defaults, a
        # long Telegram chat ends in "Auto-compaction could not recover this
        # turn" and the session is stuck until the owner types /new.
        #
        # The reserve is the headroom kept free when OpenClaw decides whether
        # the next turn still fits: preflight compaction fires at
        # budget - reserve - 4000 (the memory-flush soft threshold), and the
        # pre-dispatch precheck rejects a prompt above budget - reserve. At
        # 20000 against a 131072 window that is a 107072 trigger and a 111072
        # ceiling, only ~15% apart — narrow enough that one tool-heavy turn
        # jumps the gap and overflows before compaction ever gets a chance.
        # Measured on .58 2026-08-15: a turn estimated at 122552 tokens
        # cleared the trigger and hit the ceiling in the same step
        # (overflowTokens=11480, toolResultReducibleChars=0, so truncation had
        # nothing to give back). 35000 above a 100k window fixed it.
        #
        # 2026.8 retired compaction.reserveTokensFloor (doctor deletes it) and
        # pins the reserve at 20000. A second limit now binds first: for a
        # self-hosted endpoint the transport caps each reply at
        # contextTokens-or-window - (request chars / 3.2) - 1. That estimate
        # runs ~40% above llama.cpp’s own count on prose, so on .69 a 93k-token
        # turn went out with max_completion_tokens=1 and came back empty,
        # while the token trigger still said it fitted. Capping contextTokens
        # (tried first) only moved that ceiling down. So: no contextTokens,
        # the transport gets the whole window, and compaction is triggered by
        # transcript size, which is what the transport estimate counts
        # ($transcript_bytes, derived below the jq program).
        del(.agents.defaults.compaction.reserveTokensFloor) |
        # 2026.7 stamped meta.lastTouchedAt on every config write; 2026.8
        # rejects the key, and refuses even `daemon install` until it is gone.
        del(.meta.lastTouchedAt) |
        del(.models.providers.llamacpp.models[0].contextTokens) |
        .agents.defaults.compaction.maxActiveTranscriptBytes = $transcript_bytes |
        # The same overflow can also build up inside one turn, as tool results
        # pile up between model calls. This re-checks the budget after each
        # tool result and compacts before the next call instead of overflowing.
        .agents.defaults.compaction.midTurnPrecheck.enabled = true |
        # timeoutSeconds bounds ONE compaction pass, and the 180 s schema
        # default is unreachable here, which is what actually breaks the
        # turn: the overflow handler calls compact, the safety timeout fires
        # at 180043 ms, and "auto-compaction failed: Compaction timed out"
        # becomes the user-facing "could not recover". Compaction re-prefills
        # the entire transcript before it emits a token, and Muse Glimmer
        # prefills at 287 t/s at depth (BENCHMARKS 2026-08-10), so a full
        # 131072-token window is ~456 s of prefill on its own, plus up to
        # maxTokens of summary at ~16 t/s. .58’s journal agrees: the
        # compactions that completed ran 95-503 s, and both that failed on
        # 2026-08-15 died at 180043 ms. 1200 s clears the worst case and
        # stays under the provider timeoutSeconds of 1800 set above, which
        # has to remain the binding limit. It also feeds the session
        # write-lock max-hold fallback (resolveSessionLockMaxHoldFromTimeout),
        # which is the other thing that warned during long compactions.
        .agents.defaults.compaction.timeoutSeconds = 1200 |
        # A pass that legitimately takes 5-15 minutes is indistinguishable
        # from the hang it used to be unless the box says so. This posts
        # "🧹 Compacting context..." / "🧹 Compaction complete" to the chat.
        .agents.defaults.compaction.notifyUser = true |
        # Pre-compaction memory flush is a silent extra 35B turn inside an
        # already 95-503 s compaction. Disable it; AGENTS.md tells the model
        # to write daily notes as it goes.
        .agents.defaults.compaction.memoryFlush.enabled = false |
        # One-shot migration: drop the disabled channel skeletons HomeBrain
        # used to seed before the OpenClaw self-config agent tool existed.
        # We only delete entries that still exactly match our old skeleton —
        # if the user has actually configured one (linked an account,
        # enabled it, added an allowlist entry), the equality check fails
        # and the entry is preserved.
        # WhatsApp is migrated unconditionally: HomeBrain is Telegram-only
        # now and its plugins are uninstalled (remove_whatsapp_plugins), so
        # a leftover channel entry would only make the gateway try to load
        # a channel that no longer exists.
        del(.channels.whatsapp) |
        del(.plugins.entries.whatsapp) |
        del(.plugins.entries["homebrain-whatsapp-login"]) |
        (if (.channels.telegram // null) ==
            {"enabled": false, "dmPolicy": "allowlist", "groupPolicy": "allowlist"}
          then del(.channels.telegram) else . end) |
        (if (.channels.signal // null) ==
            {"enabled": false, "dmPolicy": "allowlist", "groupPolicy": "allowlist"}
          then del(.channels.signal) else . end) |
        (if (.channels.matrix // null) ==
            {"enabled": false, "groupPolicy": "allowlist"}
          then del(.channels.matrix) else . end) |
        (if (.channels["nextcloud-talk"] // null) ==
            {"enabled": false, "dmPolicy": "allowlist", "groupPolicy": "allowlist"}
          then del(.channels["nextcloud-talk"]) else . end) |
        (if (.plugins.entries.telegram // null) == {"enabled": false}
          then del(.plugins.entries.telegram) else . end) |
        (if (.plugins.entries.signal // null) == {"enabled": false}
          then del(.plugins.entries.signal) else . end) |
        (if (.plugins.entries.matrix // null) == {"enabled": false}
          then del(.plugins.entries.matrix) else . end) |
        (if (.plugins.entries["nextcloud-talk"] // null) == {"enabled": false}
          then del(.plugins.entries["nextcloud-talk"]) else . end) |
        .gateway.controlUi.allowedOrigins = $origins |
        # The dashboard reaches the Control UI only through the manager’s
        # /openclaw proxy (app.py), which has already checked the master-
        # password session. The gateway takes the manager’s word for it:
        # trusted-proxy mode, with the manager on loopback naming the owner in
        # x-homebrain-user. 2026.8 retired allowInsecureAuth (token-only auth
        # without device identity); trusted-proxy is the one mode that still
        # admits a Control UI session without it, and the proxy strips the
        # browser’s device field. allowLoopback trusts every local process as
        # much as the manager; the agent is already root-equivalent (see
        # AGENTS.md), and the gateway still binds loopback only. The local
        # CLI does not go through the proxy and uses auth.password instead.
        del(.gateway.controlUi.allowInsecureAuth) |
        del(.gateway.auth.token) |
        .gateway.auth.mode = "trusted-proxy" |
        .gateway.auth.trustedProxy = {
            "userHeader": "x-homebrain-user",
            "allowUsers": ["owner"],
            "allowLoopback": true
        } |
        .gateway.auth.identityScopes = {"owner": [
            "operator.admin", "operator.read", "operator.write",
            "operator.approvals", "operator.questions", "operator.pairing"
        ]} |
        .gateway.trustedProxies = ["127.0.0.1", "::1"] |
        # MCP consent gate is disabled pending our upstream OpenClaw approvals
        # PR. It must NOT be persisted under .mcp: stock OpenClaw (>=2026.6)
        # strictly validates the mcp section and rejects unknown keys
        # (`mcp: Invalid input`), which blocks the gateway from loading. The
        # top-level .approvals.* below is the native, schema-valid config.
        #
        # tools.exec is the actual execution policy — NOT .approvals, which
        # only routes approval prompts. HomeBrain promises the owner never
        # needs a shell, so the agent must be able to run privileged commands
        # unattended; "full" is the schema’s "trusted local operation" setting.
        # A deliberate widening, but not a new capability: homebrain is in the
        # docker group, which is already root-equivalent. See the trust-boundary
        # note in AGENTS.md.
        #
        # Assign the whole object: .mode is a normalized selector that the
        # validator REFUSES to see combined with .security/.ask ("cannot be
        # combined"), and a stale granular key left behind by an older config
        # would fail validation and stop the gateway loading.
        .tools.exec = {"mode": "full"} |
        # tools.elevated is a SEPARATE gate from tools.exec, added by a later
        # OpenClaw. With exec at "full" but this unset, the agent still runs
        # commands and still has NOPASSWD sudo on the box, yet every elevated
        # call is refused before it executes: "elevated is not available right
        # now (runtime=direct)", failing gate tools.elevated.enabled. Boxes
        # provisioned before the gate existed inherit that refusal silently on
        # upgrade, which reads as "sudo stopped working" long after the fact.
        # Same trust boundary as tools.exec above, not a new capability.
        # OpenClaw 2026.9 adds a second gate: the sender must be listed in
        # tools.elevated.allowFrom.<provider>, and no channel plugin supplies a
        # fallback, so "enabled" alone refuses every Telegram request ("Failing
        # gates: allowFrom"). List the paired chats -- the people pairing
        # already let in -- rather than "*", which the security audit reports
        # as critical. Assigned whole, so a stale hand-set list cannot linger.
        .tools.elevated = {"enabled": true}
            + (if ($elevated_telegram | length) > 0
               then {"allowFrom": {"telegram": $elevated_telegram}} else {} end) |
        # The scheduler tool, `automations` (OpenClaw keeps `cron` as an alias
        # of the name), is how the agent sets a reminder or a recurring job.
        # It used to be denied because llama.cpp could not compile its schema:
        # job.declarationKey carried an unanchored regex, which failed every
        # owner turn. OpenClaw 2026.10 dropped that regex, and the profile
        # above covers what is left (trigger.script has maxLength 65536). With
        # the tool denied, models fell back to `openclaw automations add`
        # through exec: on .69 Glimmer 1.5 took 9 calls and 132 s to set a
        # reminder that way, against 4 calls and 55 s with the tool. A model
        # that did not think of the CLI told the owner it could not remind
        # them. Earlier patches added the deny, so it is removed here, not just
        # no longer added. The tool schema is ~4.6K prompt tokens.
        .tools.deny = ((.tools.deny // []) - ["cron", "automations"]) |
        # Tools a HomeBrain box can never use: they drive a paired desktop or
        # phone node (computer, nodes, mobile_ui, file_*/dir_*, node_inference)
        # or the look and widgets of the OpenClaw web UI (theme, dashboard),
        # plus meeting capture (transcripts). Every schema rides along on every
        # request: these 11 are ~8.5k of the 43k-token prompt on .69 (Glimmer
        # template, 2026-11-19), none was ever called in its audit log, and a
        # 30B model picks better from fewer tools. Additive, so a hand-added
        # deny survives updates.
        .tools.deny = ((.tools.deny // []) + ["computer", "nodes", "mobile_ui",
            "file_write", "file_fetch", "dir_list", "dir_fetch", "node_inference",
            "theme", "dashboard", "transcripts"] | unique) |
        # More tools with no use here, ~9.3k of the ~38k-token Glimmer prompt
        # on .69 and ~12.2k under Inkling’s tokenizer (2026-11-21; none called
        # by the owner in six days of audit log):
        # - subagents: one llama slot, so a child is a fresh ~38k prefill
        #   that also pushes the chat out of the KV cache;
        # - surfaces of OpenClaw’s own UI that Telegram never shows: session
        #   labels and groups, progress cards, goals, operator terminals,
        #   canvas, talk voice, and portal, which also publishes a local app;
        # - github_identity_status (coding), and image_generate, which has no
        #   model here: homebrain media_generate makes the box’s images;
        # - openclaw, gateway, plugins: config, updates and plugins are
        #   HomeBrain’s. A self-update moves OpenClaw off its pin, and this
        #   patch rewrites the config anyway;
        # - presence lists gateway clients, not people at home (that is HA);
        #   secrets feeds an egress proxy and config SecretRefs, neither used.
        # exec could still do all of it, so this steers rather than guards;
        # the AGENTS.md "HomeBrain ownership" block says the rest.
        .tools.deny = ((.tools.deny // []) + ["sessions_spawn", "sessions_yield",
            "subagents", "agents_wait", "agents_list", "sessions_send", "sessions",
            "progress_card", "create_goal", "get_goal", "update_goal", "terminal",
            "portal", "canvas", "talk_voice", "github_identity_status",
            "image_generate", "openclaw", "gateway", "plugins", "presence",
            "secrets"] | unique) |
        # Skills for OpenClaw development, its macOS and web UI, ClawHub
        # installs, and channel or provider setup HomeBrain owns. Each one
        # is a block in every system prompt (~0.8k together on Glimmer).
        reduce ("add-model-provider", "canvas", "cloud-image-bake",
                "configure-channel", "control-ui", "node-connect",
                "node-inspect-debugger", "python-debugpy", "tmux", "spike",
                "clawhub", "visualize") as $s
            (.; .skills.entries[$s].enabled = false) |
        # No background skill review. Skill Workshop re-reads the whole chat
        # after every 10 model calls, once the box has been idle for 30 s, on
        # the one llama slot. The next message from the owner waits behind it
        # and finds the chat pushed out of the KV cache (.69, 2026-11-25: a 56k-
        # token review ran 45 s, was cancelled by a new message, and retried
        # for another 44 s). /learn still saves a skill when asked.
        .skills.workshop.autonomous.mode = "off" |
        # No /update or /restart from chat. HomeBrain pins OpenClaw, and the
        # owner’s /update would move it off the pin whatever the tool deny
        # says. Unset, OpenClaw’s system prompt even tells the model to send
        # update requests to /update. The gateway’s own config-reload
        # restarts and `openclaw daemon restart` (systemd) still work, and
        # /stop still ends a stuck turn.
        .commands.restart = false |
        # Hand the model every tool schema up front, as before 2026.9. Unset
        # now means Tool Search: schemas wait behind tool_search /
        # tool_describe / tool_call, which costs a local model extra
        # generations per tool, and Glimmer then looked up heartbeat_respond
        # in the catalog it is not part of and never saved its scratch
        # (.69, a 385 s heartbeat). The prompt is KV-cached after the first
        # turn, so the schemas up front are close to free here.
        .tools.toolSearch = false |
        # .approvals.* only controls where approval PROMPTS get delivered. With
        # ask=off nothing ever prompts, so forwarding has nothing to forward.
        .approvals.exec.enabled = false |
        del(.approvals.exec.mode) |
        .approvals.plugin.enabled = true |
        .approvals.plugin.mode = "session" |
        .tools.media.audio.enabled = true |
        .tools.media.audio.scope.default = "allow" |
        # 2026.8 keeps media models in one list tagged by capability; doctor
        # moves tools.media.audio.models there. Write the new shape, or every
        # patch would put the old one back. It also wants the provider named
        # ("Provider entry missing provider for audio"): local Whisper speaks
        # the OpenAI transcription API, and ignores the model name.
        del(.tools.media.audio.models) |
        .tools.media.models = (
            [(.tools.media.models // [])[]
             | select((.capabilities // []) | index("audio") | not)]
            + [{"capabilities": ["audio"],
                "provider": "openai",
                "model": "whisper-1",
                "baseUrl": "http://127.0.0.1:8002/v1",
                "timeoutSeconds": 30}]) |
        # The openai provider is local Whisper only. 2026.8 refuses provider
        # requests to loopback (SsrFBlockedError) unless the provider opts in.
        .models.providers.openai = {"apiKey": "dummy-local-whisper", "baseUrl": "http://127.0.0.1:8002/v1", "models": [],
                                    "request": {"allowPrivateNetwork": true}} |
        # memory.search.provider defaults to openai. Our openai provider is
        # local Whisper (dummy key, :8002). Explicit "none" is FTS-only —
        # on-box, no embeddings, no Whisper-as-embedder. 2026.8 moved it from
        # agents.defaults.memorySearch, and rejects the old path.
        del(.agents.defaults.memorySearch) |
        .memory.search.enabled = true |
        .memory.search.provider = "none" |
        # Dreaming is default-on and schedules a 03:00 35B consolidation
        # sweep. Off until we measure MEMORY.md growth; plugin stays loaded
        # so memory_search still works. config is a free-form record.
        .plugins.entries["memory-core"].config.dreaming.enabled = false
        '"$jq_password_patch$jq_browser_patch$jq_search_patch"'
    ' "$config_file" > "${config_file}.tmp" && mv "${config_file}.tmp" "$config_file"
    log_info "Patched openclaw.json with model: $model_id (ctx: ${ctx_size:-131072})"
}

# OpenClaw skips a heartbeat when its monitor scratch exists but is
# "effectively empty" (isHeartbeatContentEffectivelyEmpty): blank lines,
# HTML comments, ATX headings (# + space or EOL — not #TODO), fence
# markers, empty checklist stubs (- / * / + with optional [ ]). Missing
# scratch still runs (cold). Match that so we only seed when the next hourly
# turn would skip or start blank. Being more aggressive than OpenClaw
# here would overwrite a #TODO line on the next update.
heartbeat_checklist_is_empty() {
    local text="$1"
    local stripped
    stripped=$(printf '%s\n' "$text" | sed -E \
        -e '/^[[:space:]]*$/d' \
        -e '/^[[:space:]]*<!--/d' \
        -e '/^[[:space:]]*#+([[:space:]]|$)/d' \
        -e '/^[[:space:]]*```[A-Za-z0-9_-]*[[:space:]]*$/d' \
        -e '/^[[:space:]]*[-*+][[:space:]]*(\[[[:space:]xX]?\][[:space:]]*)?$/d')
    [[ -z "$stripped" ]]
}

# Wait up to $1 seconds (default 90) for the gateway to bind its port. Gives
# up at once when its unit is not running, since nothing is coming then.
wait_for_openclaw_gateway() {
    local secs="${1:-90}" port="${OPENCLAW_PORT:-18789}" state
    while (( secs > 0 )); do
        state=$(run_as_admin systemctl --user is-active openclaw-gateway 2>/dev/null || true)
        [[ "$state" == "active" || "$state" == "activating" ]] || return 1
        if (exec 3<>"/dev/tcp/127.0.0.1/${port}") 2>/dev/null; then
            return 0
        fi
        sleep 2
        secs=$((secs - 2))
    done
    return 1
}

# The isolated heartbeat's working pad is the monitor scratch of its
# automation job. It lives in OpenClaw's state database, so only a running
# gateway can read or write it. OpenClaw retired the workspace HEARTBEAT.md
# that used to hold it: the runtime never reads that file, and doctor imports
# one it finds into the scratch and removes it.
#
# Seed only a missing or effectively empty scratch, and only after a read
# that answered — a failed read looks empty too, and writing then would
# replace the agent's current work with the template. The read gets a few
# tries in case the gateway is still starting.
seed_heartbeat_scratch() {
    command -v openclaw >/dev/null 2>&1 || return 0
    local src="${SCRIPT_DIR}/../config/openclaw-workspace/heartbeat.scratch"
    local helper="${SCRIPT_DIR}/heartbeat_scratch.sh"
    if [[ ! -f "$src" ]]; then
        log_warn "OpenClaw heartbeat scratch template missing at $src — skipping."
        return 0
    fi
    local current="" try
    for try in 1 2 3; do
        current=$(run_as_admin bash "$helper" --json 2>/dev/null || true)
        jq -e 'has("maxBytes")' >/dev/null 2>&1 <<<"$current" && break
        current=""
        if [[ $try -lt 3 ]]; then sleep 5; fi
    done
    if [[ -z "$current" ]]; then
        log_warn "Could not read the OpenClaw heartbeat scratch — not seeded."
        return 0
    fi
    heartbeat_checklist_is_empty "$(jq -r '.scratch.content // empty' <<<"$current")" || return 0
    if run_as_admin bash "$helper" <"$src" >/dev/null 2>&1; then
        log_info "Seeded OpenClaw heartbeat scratch"
    else
        log_warn "Could not seed the OpenClaw heartbeat scratch."
    fi
}

# Copy workspace templates if missing. Never overwrite a file the agent or
# owner already filled.
#
# AGENTS.md: OpenClaw writes the default operating file on first gateway
# start. Pass 1 after that start so we append our block instead of replacing
# the default with a memory-only stub. 0 (default) skips creating it.
seed_openclaw_workspace() {
    local allow_create_agents="${1:-0}"
    local ws="${HOMEBRAIN_HOME}/.openclaw/workspace"
    local src="${SCRIPT_DIR}/../config/openclaw-workspace"
    local marker="## HomeBrain memory"
    local identity_marker="## HomeBrain identity"
    local setup_marker="## HomeBrain setup"
    local alerts_marker="## HomeBrain alerts"
    local ownership_marker="## HomeBrain ownership"
    local owner="${HOMEBRAIN_USER:-}"

    _own() {
        if [[ -n "$owner" ]] && id "$owner" >/dev/null 2>&1; then
            chown "$owner:$owner" "$1" 2>/dev/null || true
        fi
    }

    if [[ ! -d "$src" ]]; then
        log_warn "OpenClaw workspace templates missing at $src — skipping seed."
        return 0
    fi
    mkdir -p "${ws}/memory"
    _own "$ws" 2>/dev/null || true
    _own "${ws}/memory"

    if [[ ! -f "${src}/MEMORY.md" ]]; then
        log_warn "OpenClaw MEMORY.md template missing at ${src}/MEMORY.md — skipping."
    elif [[ ! -f "${ws}/MEMORY.md" ]]; then
        cp "${src}/MEMORY.md" "${ws}/MEMORY.md"
        _own "${ws}/MEMORY.md"
        log_info "Seeded OpenClaw MEMORY.md"
    fi
    if [[ ! -f "${src}/AGENTS.md" ]]; then
        log_warn "OpenClaw AGENTS.md template missing at ${src}/AGENTS.md — skipping."
    elif [[ -f "${ws}/AGENTS.md" ]]; then
        if ! grep -qF "$marker" "${ws}/AGENTS.md"; then
            printf '\n' >> "${ws}/AGENTS.md"
            cat "${src}/AGENTS.md" >> "${ws}/AGENTS.md"
            _own "${ws}/AGENTS.md"
            log_info "Appended HomeBrain memory block to OpenClaw AGENTS.md"
        fi
    elif [[ "$allow_create_agents" == "1" ]]; then
        cp "${src}/AGENTS.md" "${ws}/AGENTS.md"
        _own "${ws}/AGENTS.md"
        log_info "Seeded OpenClaw workspace AGENTS.md"
    fi
    if [[ -f "${ws}/AGENTS.md" ]] && ! grep -qF "$identity_marker" "${ws}/AGENTS.md"; then
        if grep -qF "$identity_marker" "${src}/AGENTS.md" 2>/dev/null; then
            printf '\n' >> "${ws}/AGENTS.md"
            # Append from the identity marker onward so upgrades that already
            # have the memory block still get the role rules once.
            awk "index(\$0, \"$identity_marker\"){p=1} p" "${src}/AGENTS.md" \
                >> "${ws}/AGENTS.md"
            _own "${ws}/AGENTS.md"
            log_info "Appended HomeBrain identity block to OpenClaw AGENTS.md"
        fi
    fi
    if [[ -f "${ws}/AGENTS.md" ]] && ! grep -qF "$setup_marker" "${ws}/AGENTS.md"; then
        if grep -qF "$setup_marker" "${src}/AGENTS.md" 2>/dev/null; then
            printf '\n' >> "${ws}/AGENTS.md"
            awk "index(\$0, \"$setup_marker\"){p=1} p" "${src}/AGENTS.md" \
                >> "${ws}/AGENTS.md"
            _own "${ws}/AGENTS.md"
            log_info "Appended HomeBrain setup block to OpenClaw AGENTS.md"
        fi
    fi
    if [[ -f "${ws}/AGENTS.md" ]] && ! grep -qF "$alerts_marker" "${ws}/AGENTS.md"; then
        if grep -qF "$alerts_marker" "${src}/AGENTS.md" 2>/dev/null; then
            printf '\n' >> "${ws}/AGENTS.md"
            awk "index(\$0, \"$alerts_marker\"){p=1} p" "${src}/AGENTS.md" \
                >> "${ws}/AGENTS.md"
            _own "${ws}/AGENTS.md"
            log_info "Appended HomeBrain alerts block to OpenClaw AGENTS.md"
        fi
    fi
    if [[ -f "${ws}/AGENTS.md" ]] && ! grep -qF "$ownership_marker" "${ws}/AGENTS.md"; then
        if grep -qF "$ownership_marker" "${src}/AGENTS.md" 2>/dev/null; then
            printf '\n' >> "${ws}/AGENTS.md"
            awk "index(\$0, \"$ownership_marker\"){p=1} p" "${src}/AGENTS.md" \
                >> "${ws}/AGENTS.md"
            _own "${ws}/AGENTS.md"
            log_info "Appended HomeBrain ownership block to OpenClaw AGENTS.md"
        fi
    fi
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

# One-shot migration: HomeBrain is Telegram-only now. Earlier releases
# shipped WhatsApp via two plugins — the homebrain-whatsapp-login QR route
# and the lazily-installed @openclaw/whatsapp channel. Uninstall both so
# they stop loading (and stop tripping doctor warnings) on upgraded boxes.
# Best-effort and idempotent: uninstalling an absent plugin just fails
# quietly. Linked-device credentials under ~/.openclaw are left alone.
#
# `--force` is load-bearing and its absence made this function a NO-OP on every
# box since it was written. `openclaw plugins uninstall` prompts for
# confirmation, and without a TTY it refuses:
#
#   Uninstall plugin "whatsapp"? [y/N] Error: plugins uninstall requires
#   confirmation input. Re-run in an interactive TTY or pass --force.
#
# It then **exits 0**, so neither the `|| true` nor a stricter exit-code check
# would ever have caught it. Found on .58 2026-08-15, where the never-removed
# channel plugin was still being loaded by the gateway on every start and
# failing with `ERR_INTERNAL_ASSERTION: Cannot require() ES Module`.
#
# The plugin ID is `whatsapp` (`@openclaw/whatsapp` is the npm package name).
# Both resolve for uninstall, but the ID is what names the directory, which is
# what the verification below inspects.
#
# Verify by asking the filesystem rather than trusting the exit status — same
# lesson as the `nofail` mount check.
remove_whatsapp_plugins() {
    command -v openclaw >/dev/null 2>&1 || return 0
    local pid ext_root="${HOMEBRAIN_HOME:-/home/homebrain}/.openclaw/extensions"
    for pid in homebrain-whatsapp-login whatsapp; do
        [[ -d "${ext_root}/${pid}" ]] || continue
        run_as_admin openclaw plugins uninstall "$pid" --force >/dev/null 2>&1 || true
        if [[ -d "${ext_root}/${pid}" ]]; then
            log_warn "WhatsApp plugin '${pid}' survived uninstall; the gateway will keep trying to load ${ext_root}/${pid}."
        else
            log_info "Removed retired WhatsApp plugin: ${pid}"
        fi
    done
}

# OpenClaw's SearXNG web_search provider is a separate npm plugin, pinned to
# the OpenClaw release it was built against. `plugins install` over an
# existing copy refuses and changes nothing, so a pin move needs --force.
# `plugins inspect` names the copy OpenClaw actually loads; --force leaves
# older generations on disk.
searxng_plugin_version() {
    command -v openclaw >/dev/null 2>&1 || return 0
    run_as_admin openclaw plugins inspect searxng --json 2>/dev/null \
        | jq -r '.install.version // empty' 2>/dev/null || true
}

install_searxng_plugin() {
    command -v openclaw >/dev/null 2>&1 || return 0
    local want="${SEARXNG_PLUGIN_VERSION:-}"
    [[ -n "$want" ]] || return 0
    [[ "$(searxng_plugin_version)" == "$want" ]] && return 0
    # 2026.8 asks consent for a plugin's declared capabilities, and without a
    # terminal the install fails. This one declares a web-search provider and
    # nothing else.
    run_as_admin openclaw plugins install "@openclaw/searxng-plugin@${want}" \
        --force --accept-capabilities >/dev/null 2>&1 || true
    if [[ "$(searxng_plugin_version)" == "$want" ]]; then
        log_info "Installed OpenClaw SearXNG plugin ${want}."
    else
        log_warn "OpenClaw SearXNG plugin ${want} did not install; web_search stays unavailable."
    fi
}

setup_openclaw() {
    log_info "=== Setting up OpenClaw AI Assistant ==="
    load_env

    if [[ "${HAS_GPU:-false}" != "true" ]]; then
        log_info "No GPU detected — skipping OpenClaw setup."
        return 0
    fi

    load_versions  # sets OPENCLAW_VERSION

    # The agent's web browser. Before the config is written: the patch turns
    # OpenClaw's Chrome-driven browser tool off once the camofox image exists.
    ensure_camofox || log_warn "The agent has no web browser until the next update."

    # Sweep stale plugin-runtime-deps trees from prior OpenClaw versions.
    # Each setup leaves ~200-700 MB of staged node_modules under
    # ~/.openclaw/plugin-runtime-deps/openclaw-<version>-<hash>/ — the
    # internal cleanup hits "ENOTEMPTY: rmdir openclaw/plugin-sdk" on
    # symlink targets and gives up, so old trees pile up across upgrades.
    # Drop everything that doesn't match the version we're about to
    # install; the live tree is rebuilt by the gateway after install.
    local prd="${HOMEBRAIN_HOME}/.openclaw/plugin-runtime-deps"
    if [[ -d "$prd" ]]; then
        for dir in "$prd"/openclaw-*; do
            [[ -d "$dir" ]] || continue
            local base
            base=$(basename "$dir")
            if [[ "$base" != openclaw-"${OPENCLAW_VERSION}"-* ]]; then
                log_info "Removing stale plugin-runtime-deps: $base"
                rm -rf -- "$dir"
            fi
        done
    fi

    # Pre-flight: warn if llama-server is not reachable
    if ! curl -sf --max-time 5 http://127.0.0.1:8001/health >/dev/null 2>&1; then
        log_warn "llama-server is not responding on port 8001. OpenClaw may not work correctly."
    fi

    local config_src="${SCRIPT_DIR}/../config/openclaw.json"
    local config_dest="${HOMEBRAIN_HOME}/.openclaw/openclaw.json"
    local model_id="${AI_MODEL_ID:-}"

    # --- [1/3] Install / upgrade to pinned version ---
    log_info "[1/3] Checking OpenClaw version (target: ${OPENCLAW_VERSION})..."
    local installed_file
    installed_file=$(get_installed_versions_file)
    local installed_oc_version=""
    if [[ -f "$installed_file" ]]; then
        installed_oc_version=$(jq -r '.openclaw.version // empty' "$installed_file" 2>/dev/null || echo "")
    fi

    local needs_npm_install=true
    if command -v openclaw >/dev/null 2>&1 \
       && [[ "$installed_oc_version" == "$OPENCLAW_VERSION" ]] \
       && openclaw --version >/dev/null 2>&1; then
        log_info "OpenClaw already at ${OPENCLAW_VERSION}. Skipping npm install."
        needs_npm_install=false
    fi

    if [[ "$needs_npm_install" == "true" ]]; then
        if ! check_internet; then
            die "No internet connection. Cannot install OpenClaw."
        fi

        # Ensure Node.js 24 is available. OpenClaw 2026.9 dropped Node 22
        # (engines: >=24.22.1 <25), so a box on NodeSource's 22.x repo is
        # repointed at 24.x; setup_24.x rewrites the apt source in place.
        local need_node=false
        if ! command -v node >/dev/null 2>&1; then
            need_node=true
        else
            local node_major
            node_major=$(node --version 2>/dev/null | sed 's/v\([0-9]*\).*/\1/')
            if [[ "$node_major" -lt 24 ]]; then
                log_info "Node.js ${node_major} found but 24 is required. Upgrading..."
                need_node=true
            fi
        fi

        if [[ "$need_node" == "true" ]]; then
            log_info "Installing Node.js 24 LTS via NodeSource..."
            wait_for_apt_lock
            export DEBIAN_FRONTEND=noninteractive
            curl -fsSL https://deb.nodesource.com/setup_24.x | bash -
            apt-get install -y -qq nodejs
        fi

        # OpenClaw's engines range moves at PATCH granularity (2026.7.1
        # wanted >=22.22.3; a box provisioned a month earlier had 22.22.2).
        # The major-version guard above can't see that, so always pull the
        # latest 24.x from the NodeSource repo — a no-op when current.
        wait_for_apt_lock
        DEBIAN_FRONTEND=noninteractive apt-get install --only-upgrade -y -qq nodejs 2>/dev/null \
            || log_warn "nodejs upgrade failed — openclaw may refuse to run if its engines range moved."

        log_info "Node $(node --version)"
        # Otherwise the old gateway keeps running while npm replaces its
        # files (on .69 it failed to load modules mid-install), under a unit
        # the old version wrote, where doctor cannot verify it owns the
        # gateway and refuses to migrate. Step 3 starts the new one.
        if command -v openclaw >/dev/null 2>&1; then
            run_as_admin systemctl --user stop openclaw-gateway 2>/dev/null || true
        fi
        log_info "Installing openclaw@${OPENCLAW_VERSION}..."
        if npm install -g "openclaw@${OPENCLAW_VERSION}" --no-fund --no-audit; then
            command -v openclaw >/dev/null 2>&1 \
                || die "openclaw binary not found in PATH after install."
            update_installed_version '.openclaw.version' "$OPENCLAW_VERSION"
            log_info "Installed: $(openclaw --version 2>/dev/null || echo 'ok')"
        else
            # Npm install failed — continue if openclaw is already installed so that
            # patch_openclaw_config and the daemon restart still happen (e.g. model switch).
            if command -v openclaw >/dev/null 2>&1; then
                log_warn "openclaw npm install failed — continuing with existing install: $(openclaw --version 2>/dev/null || echo 'unknown version')"
            else
                die "OpenClaw npm install failed and no existing openclaw binary found."
            fi
        fi
    fi

    # Channels: Telegram only, and it ships INSIDE core OpenClaw — no
    # channel plugin to install, ever.

    # --- [2/3] Write config ---
    log_info "[2/3] Writing config..."
    if [[ ! -f "$config_src" ]]; then
        die "config/openclaw.json not found at $config_src — ensure it is committed to the repository."
    fi
    mkdir -p "${HOMEBRAIN_HOME}/.openclaw"
    # Only seed from the repo template on first install. Subsequent runs
    # (including model switches) patch the existing file in place so that
    # user edits, runtime state written by OpenClaw, and previously-disabled
    # plugins (e.g. bonjour) are preserved.
    if [[ ! -f "$config_dest" ]]; then
        cp "$config_src" "$config_dest"
        log_info "Seeded openclaw.json from template (first install)."
    fi
    local OC_CTX_SIZE
    OC_CTX_SIZE=$(resolve_llama_ctx_size)
    patch_openclaw_config "$config_dest" "$model_id" "${OC_CTX_SIZE:-}"
    seed_openclaw_workspace
    chown -R "${HOMEBRAIN_USER}:${HOMEBRAIN_USER}" "${HOMEBRAIN_HOME}/.openclaw"
    chmod 600 "$config_dest"
    # A new OpenClaw migrates its own state on the first doctor run (device
    # identity into SQLite, transcript media) and refuses to start, or even to
    # `daemon install`, on config keys it retired that are not ours to know
    # about. The patch above has to leave a config that validates: doctor
    # checks it owns the gateway through `gateway status`, which fails on an
    # invalid config. Doctor stops a running gateway; step 3 starts it.
    if [[ "$needs_npm_install" == "true" ]] \
       || ! run_as_admin openclaw config validate >/dev/null 2>&1; then
        log_info "Running openclaw doctor --fix for OpenClaw ${OPENCLAW_VERSION}..."
        local doctor_out
        if ! doctor_out=$(run_as_admin openclaw doctor --fix --non-interactive 2>&1 </dev/null); then
            log_warn "openclaw doctor --fix failed: $(printf '%s' "$doctor_out" \
                | sed 's/\x1b\[[0-9;]*m//g' | grep -iE 'error|could not|failed' | tail -n 2 | tr '\n' ' ')"
        fi
        chmod 600 "$config_dest"
        if ! run_as_admin openclaw config validate >/dev/null 2>&1; then
            log_error "openclaw.json is invalid; the gateway will not start:"
            run_as_admin openclaw config validate 2>&1 | tail -n 8 | while IFS= read -r line; do
                log_error "  $line"
            done
        fi
    fi
    # After doctor: `plugins install` refuses a config the new version
    # rejects. The patch points web_search at the plugin only once it is
    # installed, so patch again when this install is its first.
    local searxng_before
    searxng_before=$(searxng_plugin_version)
    install_searxng_plugin
    if [[ -z "$searxng_before" && -n "$(searxng_plugin_version)" ]]; then
        patch_openclaw_config "$config_dest" "$model_id" "${OC_CTX_SIZE:-}"
        chown "${HOMEBRAIN_USER}:${HOMEBRAIN_USER}" "$config_dest"
        chmod 600 "$config_dest"
    fi
    log_info "Config written to $config_dest"

    remove_whatsapp_plugins

    # --- [3/3] Register and start daemon ---
    log_info "[3/3] Registering and starting daemon..."
    # `--force` overwrites a stale systemd unit. Without it `daemon install`
    # short-circuits with "service already enabled" and the next `daemon start`
    # then exec's whatever path the previous unit pointed at — which silently
    # breaks after an OpenClaw upgrade or a path move.
    local daemon_out
    if ! daemon_out=$(run_as_admin openclaw daemon install --force 2>&1); then
        log_warn "openclaw daemon install --force failed: $(printf '%s' "$daemon_out" | tail -n 3 | tr '\n' ' ')"
    fi
    # After `daemon install --force` (it rewrites the unit) and before the
    # daemon-reload below, so the new environment is in effect on start.
    write_openclaw_gateway_dropin
    # The previous (sabotaged or version-mismatched) unit may have crash-
    # looped its way to systemd's "Start request repeated too quickly"
    # rate-limit cap before we got here. `--force` rewrites the unit file
    # but does NOT clear that failed/limited state, and the next start
    # would then surface as `systemctl restart failed: Job for
    # openclaw-gateway.service failed`. Reload-and-reset before start.
    run_as_admin systemctl --user daemon-reload 2>/dev/null || true
    run_as_admin systemctl --user reset-failed openclaw-gateway 2>/dev/null || true
    # 2026.10 `daemon start` waits 45 s for the gateway to report ready and
    # fails while it is still starting (92 s on a Pi 4). The port probe below
    # is what decides; a gateway that never binds still fails there.
    run_as_admin openclaw daemon start \
        || log_warn "openclaw daemon start did not see the gateway ready yet; probing its port."

    # Verify startup (up to 60 s) by probing the gateway's TCP port directly.
    # The old check grepped `openclaw gateway status` for keywords, but that
    # command reports the *unit-registered* state, not the actual process
    # health — a crash-looping daemon with a stale unit still made the grep
    # match and "OpenClaw is running" got logged for a port that was never
    # bound. /dev/tcp is bash-native and avoids depending on curl/ss/nc here.
    # 60 s headroom for first-install plugin bundling (acpx and browser
    # each fetch their bundled deps before the gateway binds).
    local oc_port="${OPENCLAW_PORT:-18789}"
    local retries=0
    while [[ $retries -lt 30 ]]; do
        if (exec 3<>/dev/tcp/127.0.0.1/${oc_port}) 2>/dev/null; then
            exec 3<&- 3>&-
            local ip
            ip=$(hostname -I 2>/dev/null | awk '{print $1}' || echo "localhost")
            log_info "OpenClaw is running. Access at http://${ip}:${oc_port}"
            log_info "=== OpenClaw setup complete ==="
            # OpenClaw has now written default bootstrap files. Append the
            # memory block (or write it if the default never appeared).
            seed_openclaw_workspace 1
            seed_heartbeat_scratch
            # Watcher unit is ConditionPathExists on openclaw.json; start now
            # so we do not wait for the next reboot.
            systemctl enable --now homebrain-ha-watch.service 2>/dev/null \
                || log_warn "homebrain-ha-watch.service did not start."
            systemctl enable --now homebrain-email-watch.service 2>/dev/null \
                || log_warn "homebrain-email-watch.service did not start."
            return 0
        fi
        sleep 2
        # NB: `((retries++))` returns exit status 1 when retries is currently 0
        # (post-increment yields the old value, 0 is falsy in arithmetic
        # context), which `set -euo pipefail` then treats as fatal — exiting
        # the script before the first probe iteration even completes. Use the
        # assignment form which always returns 0.
        retries=$((retries + 1))
    done

    log_error "OpenClaw gateway did not bind to :${oc_port} within 60 s."
    log_error "Check status with: sudo -u ${HOMEBRAIN_USER} openclaw gateway status"
    log_error "Or the journal:    sudo -u ${HOMEBRAIN_USER} journalctl --user -u openclaw-gateway -n 50"
    return 1
}

# --- Migration: consolidate to /home/homebrain layout ---
# Idempotent migration to the canonical layout (see ROADMAP "consolidate project
# directories"). Safe to call on every deploy:
#
#   /opt/homebrain/                    immutable application code
#   /home/homebrain/ai-runtime/        AI service binaries (llama-server, whisper-*)
#   /home/homebrain/models/            flat model store (*.gguf, ggml-*.bin)
#   /home/homebrain/nextcloud-data/    Nextcloud user data
#   /home/homebrain/.openclaw/         OpenClaw runtime (CLI hardcodes ~/.openclaw)
#
# Handles three legacy layouts seen in the wild:
#   A. Legacy admin user (ARM non-AI, AI x86 pre-homebrain) — data under /home/admin/.
#   B. Flat /home/homebrain/{llama-server,whisper-server,*.gguf} from the
#      first round of consolidation.
#   C. Mid-state from a previous failed agent run on .58: models nested in
#      /home/homebrain/models/{family}/.
#
# Returns 0 on success or no-op. Aborts on data-loss-risking failures.
migrate_to_consolidated_layout() {
    local lock="/tmp/.hb_migration.lock"
    local legacy_home="/home/admin"
    local hb="${HOMEBRAIN_HOME}"
    local ai_dir="${hb}/ai-runtime"
    local models_dir="${hb}/models"
    local nc_dir="${hb}/nextcloud-data"
    local restart_llama=false restart_whisper=false restart_proxy=false

    # Concurrency guard
    if ! ( set -C; echo $$ > "$lock" ) 2>/dev/null; then
        log_warn "Migration already in progress (lock: $lock). Skipping."
        return 0
    fi
    trap 'rm -f "$lock"' RETURN

    # --- 0. Detect whether any data move is actually needed ---
    # On a healthy, already-consolidated target this stays false and we skip
    # the AI-service stop/restart cycle entirely. setup_*_server (Phase 7)
    # does its own stop/restart only if unit files have drifted.
    local needs_data_move=false
    _detect_migration_work() {
        # Phase A: legacy /home/admin
        if [[ -d "${legacy_home}" ]] && [[ -n "$(ls -A "${legacy_home}" 2>/dev/null)" ]]; then
            [[ -d "${legacy_home}/llama-server" ]] && return 0
            [[ -d "${legacy_home}/whisper-server" ]] && return 0
            [[ -d "${legacy_home}/.openclaw" && ! -d "${hb}/.openclaw" ]] && return 0
            compgen -G "${legacy_home}/*.gguf" >/dev/null && return 0
            compgen -G "${legacy_home}/ggml-*.bin" >/dev/null && return 0
        fi
        # Phase B: flat /home/homebrain
        [[ -d "${hb}/llama-server" ]] && [[ ! -L "${hb}/llama-server" ]] \
            && [[ "${hb}/llama-server" != "${ai_dir}/llama-server" ]] && return 0
        [[ -d "${hb}/whisper-server" ]] && [[ ! -L "${hb}/whisper-server" ]] \
            && [[ "${hb}/whisper-server" != "${ai_dir}/whisper-server" ]] && return 0
        [[ -f "${hb}/whisper_proxy.py" ]] && return 0
        [[ -f "${ai_dir}/whisper-server/whisper_proxy.py" ]] && return 0
        compgen -G "${hb}/*.gguf" >/dev/null && return 0
        compgen -G "${hb}/ggml-*.bin" >/dev/null && return 0
        # Phase C: nested model subdirs
        if [[ -d "${models_dir}" ]]; then
            local sub
            for sub in "${models_dir}"/*/; do
                [[ -d "$sub" ]] && return 0
            done
        fi
        # Phase D: nextcloud data still at legacy /opt path
        if [[ -d /opt/homebrain/nextcloud-data ]] \
            && [[ -n "$(ls -A /opt/homebrain/nextcloud-data 2>/dev/null)" ]] \
            && [[ -z "$(ls -A "${nc_dir}" 2>/dev/null || true)" ]]; then
            return 0
        fi
        # Phase E: NEXTCLOUD_DATA_DIR pointing to a non-canonical, populated
        # path (e.g. legacy /home/admin/nextcloud on non-AI ARM installs, or
        # any custom location set by an earlier provision).
        #
        # A mount point is not that. move_nc_data.sh mounts a dedicated drive
        # at the data directory, and dragging those files back onto the root
        # disk is the exact problem that feature exists to solve.
        if [[ -n "${NEXTCLOUD_DATA_DIR:-}" ]] \
            && [[ "${NEXTCLOUD_DATA_DIR}" != "${nc_dir}" ]] \
            && ! mountpoint -q "${NEXTCLOUD_DATA_DIR}" \
            && [[ -d "${NEXTCLOUD_DATA_DIR}" ]] \
            && [[ -n "$(ls -A "${NEXTCLOUD_DATA_DIR}" 2>/dev/null)" ]] \
            && [[ -z "$(ls -A "${nc_dir}" 2>/dev/null || true)" ]]; then
            return 0
        fi
        return 1
    }
    if _detect_migration_work; then needs_data_move=true; fi
    unset -f _detect_migration_work

    # --- 1. Create canonical target directories (idempotent, harmless) ---
    # Legacy non-AI ARM installs may still be on the 'admin' user with no
    # 'homebrain' user yet. Phase 1's `install -d -o homebrain` would fail
    # with "invalid user" — ensure the user exists first.
    ensure_homebrain_user
    install -d -o "${HOMEBRAIN_USER}" -g "${HOMEBRAIN_USER}" -m 0755 \
        "${ai_dir}" "${ai_dir}/llama-server" "${ai_dir}/whisper-server" \
        "${ai_dir}/whisper-proxy" "${models_dir}" "${nc_dir}"

    if [[ "$needs_data_move" != "true" ]]; then
        log_info "Layout already consolidated; skipping data-move phases."
    else
        log_info "=== Layout migration: data move required ==="

        # Stop AI services so we can move binaries/models safely.
        if systemctl list-unit-files llama-server.service &>/dev/null \
            && systemctl is-active --quiet llama-server 2>/dev/null; then
            restart_llama=true
            systemctl stop llama-server 2>/dev/null || true
        fi
        if systemctl list-unit-files whisper-server.service &>/dev/null \
            && systemctl is-active --quiet whisper-server 2>/dev/null; then
            restart_whisper=true
            systemctl stop whisper-server 2>/dev/null || true
        fi
        if systemctl list-unit-files whisper-proxy.service &>/dev/null \
            && systemctl is-active --quiet whisper-proxy 2>/dev/null; then
            restart_proxy=true
            systemctl stop whisper-proxy 2>/dev/null || true
        fi
    fi

    # The data-move phases themselves are idempotent and cheap to re-enter
    # when needs_data_move=false (every conditional inside short-circuits),
    # so we run them unconditionally to keep one source of truth.

    # --- 2. Phase A: legacy /home/admin → /home/homebrain ---
    # Applies to: ARM/non-AI installs (admin was the only user), legacy AI x86
    # installs predating the homebrain user. Non-AI installs typically have
    # nothing to move here (no AI binaries, no .openclaw); the loop no-ops.
    if [[ -d "${legacy_home}" ]] && [[ -n "$(ls -A "${legacy_home}" 2>/dev/null)" ]]; then
        log_info "Migration A: legacy ${legacy_home} → ${hb}"

        # Binary directories: admin/{llama-server,whisper-server} → ai-runtime/
        for d in llama-server whisper-server; do
            local src="${legacy_home}/${d}"
            local dst="${ai_dir}/${d}"
            if [[ -d "$src" ]] && [[ ! -L "$src" ]]; then
                # If destination already populated, archive admin copy out of the way
                if [[ -x "${dst}/${d}" ]]; then
                    log_info "  ${d}: destination already populated; removing legacy copy."
                    rm -rf "$src"
                else
                    log_info "  moving ${src} → ${dst}"
                    rmdir "$dst" 2>/dev/null || true   # remove empty placeholder
                    mv "$src" "$dst" || { log_error "  failed to move ${d}"; return 1; }
                fi
            fi
        done

        # whisper_proxy.py (lived inside whisper-server/ on some installs;
        # carry it to the dedicated whisper-proxy/ dir)
        if [[ -f "${ai_dir}/whisper-server/whisper_proxy.py" ]] \
            && [[ ! -f "${ai_dir}/whisper-proxy/whisper_proxy.py" ]]; then
            mv "${ai_dir}/whisper-server/whisper_proxy.py" \
               "${ai_dir}/whisper-proxy/whisper_proxy.py"
        fi

        # Model files: admin/*.gguf and admin/ggml-*.bin → models/ (flat)
        shopt -s nullglob
        for f in "${legacy_home}"/*.gguf "${legacy_home}"/ggml-*.bin; do
            [[ -f "$f" ]] || continue
            local fname target
            fname=$(basename "$f")
            target="${models_dir}/${fname}"
            if [[ ! -e "$target" ]]; then
                log_info "  moving model ${fname} → models/"
                mv "$f" "$target" || { log_error "  failed to move ${fname}"; return 1; }
            else
                log_info "  model ${fname} already at destination — removing legacy copy."
                rm -f "$f" 2>/dev/null || true
            fi
        done
        shopt -u nullglob

        # OpenClaw config (copy, not move — admin may still hold sessions until userdel)
        if [[ -d "${legacy_home}/.openclaw" ]] && [[ ! -d "${hb}/.openclaw" ]]; then
            log_info "  copying ${legacy_home}/.openclaw → ${hb}/.openclaw"
            cp -a "${legacy_home}/.openclaw" "${hb}/.openclaw" \
                || { log_error "  failed to copy .openclaw"; return 1; }
        fi

        # Linger transfer (so user-level openclaw-gateway survives logout)
        loginctl enable-linger "${HOMEBRAIN_USER}" 2>/dev/null || true
        loginctl disable-linger admin 2>/dev/null || true
    fi

    # --- 3. Phase B: flat /home/homebrain → nested layout ---
    # First round of consolidation moved data from /home/admin into a flat
    # /home/homebrain/. Now group AI binaries under ai-runtime/ and models/.
    for d in llama-server whisper-server; do
        local src="${hb}/${d}"
        local dst="${ai_dir}/${d}"
        if [[ -d "$src" ]] && [[ ! -L "$src" ]] && [[ "$src" != "$dst" ]]; then
            if [[ -x "${dst}/${d}" ]]; then
                log_info "Migration B: ${d} already at ai-runtime/; removing flat copy."
                rm -rf "$src"
            else
                log_info "Migration B: moving ${src} → ${dst}"
                rmdir "$dst" 2>/dev/null || true
                mv "$src" "$dst" || { log_error "  failed to move ${d}"; return 1; }
            fi
        fi
    done

    # Standalone whisper_proxy.py at /home/homebrain/whisper_proxy.py
    if [[ -f "${hb}/whisper_proxy.py" ]] \
        && [[ ! -f "${ai_dir}/whisper-proxy/whisper_proxy.py" ]]; then
        mv "${hb}/whisper_proxy.py" "${ai_dir}/whisper-proxy/whisper_proxy.py"
    elif [[ -f "${hb}/whisper_proxy.py" ]]; then
        rm -f "${hb}/whisper_proxy.py"
    fi

    # Stray whisper_proxy.py left inside whisper-server/ after Phase B move
    if [[ -f "${ai_dir}/whisper-server/whisper_proxy.py" ]]; then
        if [[ ! -f "${ai_dir}/whisper-proxy/whisper_proxy.py" ]]; then
            mv "${ai_dir}/whisper-server/whisper_proxy.py" \
               "${ai_dir}/whisper-proxy/whisper_proxy.py"
        else
            rm -f "${ai_dir}/whisper-server/whisper_proxy.py"
        fi
    fi

    # Model files at the flat home root → models/
    shopt -s nullglob
    for f in "${hb}"/*.gguf "${hb}"/ggml-*.bin; do
        [[ -f "$f" ]] && [[ ! -L "$f" ]] || continue
        local fname target
        fname=$(basename "$f")
        target="${models_dir}/${fname}"
        if [[ ! -e "$target" ]]; then
            log_info "Migration B: moving model ${fname} → models/"
            mv "$f" "$target" || { log_error "  failed to move ${fname}"; return 1; }
        else
            log_info "Migration B: model ${fname} already at destination — removing flat copy."
            rm -f "$f" 2>/dev/null || true
        fi
    done
    shopt -u nullglob

    # --- 4. Phase C: flatten nested-by-family models/ ---
    # The previous local agent run on .58 left models in models/{family}/.
    # The codebase expects flat models/. Promote files up one level.
    if [[ -d "${models_dir}" ]]; then
        shopt -s nullglob
        for sub in "${models_dir}"/*/; do
            [[ -d "$sub" ]] || continue
            for f in "${sub}"*.gguf "${sub}"*.bin; do
                [[ -f "$f" ]] || continue
                local fname target
                fname=$(basename "$f")
                target="${models_dir}/${fname}"
                if [[ ! -e "$target" ]]; then
                    log_info "Migration C: promoting ${sub}${fname} → models/${fname}"
                    mv "$f" "$target" || { log_error "  failed to promote ${fname}"; return 1; }
                else
                    rm -f "$f" 2>/dev/null || true
                fi
            done
            # Remove subdir if now empty
            rmdir "$sub" 2>/dev/null || true
        done
        shopt -u nullglob
    fi

    # --- 5. Phase D: Nextcloud data → /home/homebrain/nextcloud-data ---
    # docker-compose now defaults to /home/homebrain/nextcloud-data; pre-existing
    # deployments have data under /opt/homebrain/nextcloud-data.
    local legacy_nc="/opt/homebrain/nextcloud-data"
    if [[ -d "$legacy_nc" ]] && [[ -n "$(ls -A "$legacy_nc" 2>/dev/null)" ]]; then
        if [[ -z "$(ls -A "$nc_dir" 2>/dev/null)" ]]; then
            log_info "Migration D: ${legacy_nc} → ${nc_dir}"
            # Same filesystem (both under root) — atomic rename of contents
            # via mv -T to preserve target dir + ownership.
            ( shopt -s dotglob; mv "$legacy_nc"/* "$nc_dir"/ ) \
                || { log_error "  Nextcloud data move failed"; return 1; }
            rmdir "$legacy_nc" 2>/dev/null || true
        else
            log_warn "Migration D: ${nc_dir} already non-empty; leaving ${legacy_nc} in place. Investigate manually."
        fi
    fi

    # --- 5b. Phase E: any non-canonical NEXTCLOUD_DATA_DIR → ${nc_dir} ---
    # Catches non-AI/legacy deployments where NEXTCLOUD_DATA_DIR points to
    # /home/admin/nextcloud or any other path. After move: rewrites .env so
    # docker-compose remounts the canonical path on the next 'up'.
    #
    # Idempotent: if .env already points to ${nc_dir}, or source==target, or
    # source is empty, the block no-ops. If target is non-empty we refuse to
    # merge and log a warning rather than risk masking data.
    local current_nc_path="${NEXTCLOUD_DATA_DIR:-}"
    if [[ -n "$current_nc_path" ]] \
        && [[ "$current_nc_path" != "$nc_dir" ]] \
        && ! mountpoint -q "$current_nc_path" \
        && [[ -d "$current_nc_path" ]] \
        && [[ -n "$(ls -A "$current_nc_path" 2>/dev/null)" ]]; then
        if [[ -n "$(ls -A "$nc_dir" 2>/dev/null || true)" ]]; then
            log_warn "Migration E: ${nc_dir} already non-empty; leaving ${current_nc_path} in place. Investigate manually."
        else
            # Same-filesystem check — only same-FS guarantees atomic mv. A
            # cross-FS copy would be slow and could leave partial state.
            local src_dev tgt_dev
            src_dev=$(stat -c %d "$current_nc_path" 2>/dev/null || echo "")
            tgt_dev=$(stat -c %d "$(dirname "$nc_dir")" 2>/dev/null || echo "")
            if [[ -n "$src_dev" ]] && [[ -n "$tgt_dev" ]] && [[ "$src_dev" != "$tgt_dev" ]]; then
                log_warn "Migration E: ${current_nc_path} and ${nc_dir} are on different filesystems. Skipping auto-move; manual migration required."
            else
                log_info "Migration E: Nextcloud data ${current_nc_path} → ${nc_dir}"

                # Stop the container so no in-flight writes occur during move.
                local nc_container_was_running=false
                if docker ps --format '{{.Names}}' 2>/dev/null | grep -qx 'homebrain-nextcloud-1'; then
                    nc_container_was_running=true
                    log_info "  Stopping homebrain-nextcloud-1 for safe data move..."
                    docker stop homebrain-nextcloud-1 >/dev/null 2>&1 \
                        || log_warn "  docker stop failed; mv on same FS is still atomic, continuing."
                fi

                # Atomic same-FS move of contents into pre-created target dir
                # (Phase 1 created it; Phase 6 will chown it 33:33).
                if ! ( shopt -s dotglob nullglob; mv "$current_nc_path"/* "$nc_dir"/ ); then
                    log_error "  Nextcloud data move failed. NEXTCLOUD_DATA_DIR=${current_nc_path} unchanged."
                    if [[ "$nc_container_was_running" == "true" ]]; then
                        docker start homebrain-nextcloud-1 >/dev/null 2>&1 || true
                    fi
                    return 1
                fi
                rmdir "$current_nc_path" 2>/dev/null || true

                # Persist new path to .env so docker-compose picks it up.
                update_env_var "NEXTCLOUD_DATA_DIR" "${nc_dir}"
                # And re-export it: load_env put the OLD path in this shell's
                # environment, and Compose resolves ${NEXTCLOUD_DATA_DIR} from
                # the environment before it reads --env-file. Without this the
                # recreate below silently re-mounts the directory we just
                # emptied — data moved, .env correct, Nextcloud 503.
                export NEXTCLOUD_DATA_DIR="${nc_dir}"
                log_info "  .env updated: NEXTCLOUD_DATA_DIR=${nc_dir}"

                # Match container UID immediately so a quick restart doesn't EACCES.
                chown 33:33 "${nc_dir}" 2>/dev/null || true

                # Bring the container back with the new mount. Update.sh will
                # also do `docker compose up -d` later, but starting here means
                # standalone callers (utilities.sh migrate, dashboard manual
                # migrate) leave the system healthy without a follow-up step.
                #
                # --force-recreate is required: a bare `up -d` reuses the
                # existing container's bind-mount config and ignores the
                # rewritten NEXTCLOUD_DATA_DIR, leaving the container mounted
                # on the now-empty old path.
                if [[ "$nc_container_was_running" == "true" ]]; then
                    log_info "  Recreating homebrain-nextcloud-1 with new mount..."
                    ( cd "${INSTALL_DIR}" && docker compose --env-file "${ENV_FILE}" $(get_compose_args) up -d --force-recreate nextcloud ) \
                        >/dev/null 2>&1 || log_warn "  Nextcloud recreate failed; next 'docker compose up --force-recreate' will recover."
                fi
            fi
        fi
    fi

    # --- 6. Cleanup: stale symlinks, ownership ---
    find "${hb}" -maxdepth 1 -xtype l -delete 2>/dev/null || true   # broken symlinks
    chown -R "${HOMEBRAIN_USER}:${HOMEBRAIN_USER}" \
        "${ai_dir}" "${models_dir}" 2>/dev/null || true
    if [[ -d "${hb}/.openclaw" ]]; then
        chown -R "${HOMEBRAIN_USER}:${HOMEBRAIN_USER}" "${hb}/.openclaw" 2>/dev/null || true
    fi
    # Nextcloud container runs as www-data (UID 33). The bind mount target
    # MUST be owned by 33:33 or PHP gets EACCES on data writes.
    chown 33:33 "${nc_dir}" 2>/dev/null || true

    # --- 7. Regenerate systemd unit files for moved binaries ---
    # If AI services existed and binaries are now at new paths, the unit files
    # baked at /etc/systemd/system/ still reference old paths. Rewrite them.
    systemctl daemon-reload
    if [[ -x "${ai_dir}/llama-server/llama-server" ]] \
        && [[ -f /etc/systemd/system/llama-server.service ]]; then
        if ! grep -q "${ai_dir}/llama-server/llama-server" /etc/systemd/system/llama-server.service; then
            log_info "Regenerating llama-server.service for new paths..."
            # setup_llama_server fast-paths when binary+model present: it just
            # rewrites the unit file and restarts.
            setup_llama_server || log_warn "  llama-server regeneration failed; manual review needed."
            restart_llama=false   # setup already restarted
        fi
    fi
    if [[ -x "${ai_dir}/whisper-server/whisper-server" ]] \
        && [[ -f /etc/systemd/system/whisper-server.service ]]; then
        local expected_whisper_model="${models_dir}/${AI_WHISPER_MODEL_FILENAME:-}"
        if ! grep -q "${ai_dir}/whisper-server/whisper-server" /etc/systemd/system/whisper-server.service \
            || ! grep -q "${ai_dir}/whisper-proxy/whisper_proxy.py" /etc/systemd/system/whisper-proxy.service 2>/dev/null \
            || { [[ -n "${AI_WHISPER_MODEL_FILENAME:-}" ]] \
                  && ! grep -qF -- "--model ${expected_whisper_model}" /etc/systemd/system/whisper-server.service; }; then
            log_info "Regenerating whisper-server.service for new paths..."
            setup_whisper_server || log_warn "  whisper-server regeneration failed; voice messages may not transcribe."
            restart_whisper=false
            restart_proxy=false
        fi
    fi

    # --- 8. Restart any services we stopped that weren't already restarted by setup_* ---
    if [[ "$restart_llama" == "true" ]]; then
        systemctl start llama-server 2>/dev/null || log_warn "  llama-server restart failed."
    fi
    if [[ "$restart_whisper" == "true" ]]; then
        systemctl start whisper-server 2>/dev/null || log_warn "  whisper-server restart failed."
    fi
    if [[ "$restart_proxy" == "true" ]]; then
        systemctl start whisper-proxy 2>/dev/null || log_warn "  whisper-proxy restart failed."
    fi

    log_info "=== Layout migration complete ==="
}

# Backwards-compatible shim — callers still invoke the old name.
migrate_admin_to_homebrain() {
    migrate_to_consolidated_layout
}

# --- Backup scheduling (systemd timer) ---
# Replaces the old /etc/cron.d/homebrain-backup entry. Plain cron silently
# skips runs the box sleeps through — a home appliance that is off at 03:00
# Sunday simply never backs up (seen live: 38 days without a backup).
# Persistent=true makes systemd fire a missed run on the next boot instead.
# Schedule comes from the BACKUP_* vars in .env (written by the dashboard).
configure_backup_timer() {
    load_env
    local minute="${BACKUP_MINUTE:-0}" hour="${BACKUP_HOUR:-3}"
    local dow="${BACKUP_DAY_WEEK:-*}" dom="${BACKUP_DAY_MONTH:-*}"

    # cron day-of-week (0-6, 0=Sunday) -> systemd weekday name
    local caldow=""
    case "$dow" in
        0) caldow="Sun " ;; 1) caldow="Mon " ;; 2) caldow="Tue " ;;
        3) caldow="Wed " ;; 4) caldow="Thu " ;; 5) caldow="Fri " ;;
        6) caldow="Sat " ;; *) caldow="" ;;
    esac
    local caldom="*"
    [[ "$dom" != "*" ]] && caldom=$(printf '%02d' "$dom")
    local oncal
    oncal="${caldow}*-*-${caldom} $(printf '%02d' "$hour"):$(printf '%02d' "$minute"):00"

    cat > /etc/systemd/system/homebrain-backup.service <<EOF
[Unit]
Description=HomeBrain scheduled backup
After=docker.service

[Service]
Type=oneshot
ExecStart=/bin/bash $INSTALL_DIR/scripts/backup.sh
StandardOutput=append:$LOG_DIR/backup.log
StandardError=append:$LOG_DIR/backup.log
EOF

    cat > /etc/systemd/system/homebrain-backup.timer <<EOF
[Unit]
Description=HomeBrain scheduled backup timer

[Timer]
OnCalendar=$oncal
Persistent=true
RandomizedDelaySec=5min

[Install]
WantedBy=timers.target
EOF

    systemctl daemon-reload
    systemctl enable --now homebrain-backup.timer || die "Failed to enable backup timer."

    # Retire the cron entries this replaces (both naming generations).
    rm -f /etc/cron.d/homebrain-backup /etc/cron.d/nextcloud-backup
    log_info "Backup timer configured: OnCalendar=$oncal (Persistent=true)"
}

# Probe the configured off-site remote with a real write + delete — the only
# test that proves backups will actually land there. Called by the dashboard's
# "Save & test" button after the OFFSITE_* vars are saved to .env.
offsite_test() {
    load_env
    command -v rclone >/dev/null || die "rclone is not installed."
    [[ "${OFFSITE_TYPE:-}" =~ ^(sftp|webdav|s3)$ ]] || die "Off-site remote is not configured."
    [[ -n "${OFFSITE_HOST:-}" ]] || die "Off-site host is not set."
    offsite_env || die "Invalid off-site configuration."
    local dest="offsite:${OFFSITE_PATH:-homebrain-backups}"
    local probe=".homebrain-write-test-$$"
    rclone mkdir "$dest" 2>/dev/null || true
    printf 'homebrain off-site probe\n' | rclone rcat "$dest/$probe" \
        || die "Cannot write to the off-site remote — check host, credentials and path."
    rclone deletefile "$dest/$probe" 2>/dev/null || true
    log_info "Off-site remote OK (${OFFSITE_TYPE} → ${OFFSITE_PATH:-homebrain-backups})"
}

# --- Action: Receive backups from another HomeBrain -------------------------
# A dedicated Nextcloud account "replica" is the landing area for another
# box's off-site archives: single-purpose, revocable, and excluded from this
# box's own backups (backup.sh/restore.sh skip its data dir). The password is
# printed once for the sending box's Off-site form and never stored here;
# enabling again simply rotates it.
replica_target_enable() {
    load_env
    local nc_cid=$(get_nc_cid)
    [[ -n "$nc_cid" ]] || die "Nextcloud container is not running."
    local pass
    pass=$(pwgen -s 24 1) || die "pwgen is not installed."
    if docker exec -u www-data "$nc_cid" php occ user:info replica >/dev/null 2>&1; then
        docker exec -u www-data -e OC_PASS="$pass" "$nc_cid" \
            php occ user:resetpassword --password-from-env replica >/dev/null \
            || die "Could not reset the replica password."
    else
        docker exec -u www-data -e OC_PASS="$pass" "$nc_cid" \
            php occ user:add --password-from-env --display-name "HomeBrain Replica" replica >/dev/null \
            || die "Could not create the replica account."
    fi
    echo "REPLICA_PASS=$pass"
}

replica_target_status() {
    load_env
    local nc_cid=$(get_nc_cid)
    [[ -n "$nc_cid" ]] || die "Nextcloud container is not running."
    if docker exec -u www-data "$nc_cid" php occ user:info replica >/dev/null 2>&1; then
        local used
        used=$(du -sh "${NEXTCLOUD_DATA_DIR}/replica" 2>/dev/null | awk '{print $1}')
        echo "enabled used=${used:-0}"
    else
        echo "disabled"
    fi
}

# Deletes the replica account AND every archive it received. The sending box
# keeps its local copies — this only removes the off-site set.
replica_target_disable() {
    load_env
    local nc_cid=$(get_nc_cid)
    [[ -n "$nc_cid" ]] || die "Nextcloud container is not running."
    docker exec -u www-data "$nc_cid" php occ user:delete replica >/dev/null \
        || die "Could not remove the replica account."
    rm -rf "${NEXTCLOUD_DATA_DIR:?}/replica"
}

# --- Main Dispatch (only when executed directly, not sourced) ---
if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
hold_power_lock
case "${1:-}" in
    system_status)
        get_system_config_status
        ;;
    watchdog)
        configure_watchdog "${2}"
        ;;
    remote_ssh)
        # The developer option: SSH also reachable over the private network.
        case "${2:-}" in
            enable)  update_env_var REMOTE_SSH true ;;
            disable) update_env_var REMOTE_SSH false ;;
            *) die "Usage: utilities.sh remote_ssh enable|disable" ;;
        esac
        if command -v tailscale >/dev/null 2>&1; then
            bash "${INSTALL_DIR}/scripts/tailnet_firewall.sh" \
                || die "The private network filter could not be updated."
        fi
        ;;
    cron)
        configure_nc_cron
        ;;
    backup_timer)
        configure_backup_timer
        ;;
    ha_adopt_password)
        # Take over Home Assistant's login password and record that HomeBrain
        # manages it from now on. Deliberately a separate command from any
        # rotation: it changes a password on a live home system that HomeBrain
        # did not set, so it happens only when the owner asks for it by name.
        load_env
        adopt_rc=0
        ha_adopt_admin_password "${MASTER_PASSWORD:-}" || adopt_rc=$?
        case "$adopt_rc" in
            0) echo '{"ok": true, "message": "Home Assistant now accepts the master password."}' ;;
            2) echo '{"ok": false, "message": "Could not read which account owns Home Assistant."}' ;;
            *) echo '{"ok": false, "message": "Home Assistant did not accept the change."}' ;;
        esac
        ;;
    offsite_test)
        offsite_test
        ;;
    offsite_list)
        # Raw rclone lsjson on stdout for the dashboard's remote backup list.
        load_env
        offsite_list
        ;;
    ensure_rclone)
        ensure_rclone "$(jq -r '.rclone.version // empty' \
            "${INSTALL_DIR}/config/versions.json" 2>/dev/null || echo "")"
        ;;
    ensure_tailscale)
        ensure_tailscale "$(jq -r '.tailscale.version // empty' \
            "${INSTALL_DIR}/config/versions.json" 2>/dev/null || echo "")"
        ;;
    resume_mesh_identity)
        resume_mesh_identity
        ;;
    offsite_resume)
        # Driven by homebrain-offsite.timer (on boot, then hourly). A reboot
        # part-way through a multi-hour upload used to mean the archive was not
        # retried until the NEXT scheduled backup — up to a week away on a
        # weekly schedule, with the off-site copy silently stale in between.
        # rclone copy is idempotent: when everything is already at the remote
        # this is a listing and nothing more.
        load_env
        [[ "${OFFSITE_ENABLED:-false}" == "true" ]] || exit 0
        offsite_mirror
        ;;
    replica_enable)
        replica_target_enable
        ;;
    replica_status)
        replica_target_status
        ;;
    replica_disable)
        replica_target_disable
        ;;
    pci)
        configure_pci_speed "${2}"
        ;;
    redis_status)
        nc_cid=$(get_nc_cid)
        # Robustness: Check if container exists AND is actually running
        if [[ -z "$nc_cid" ]] || [[ $(docker inspect -f '{{.State.Running}}' "$nc_cid" 2>/dev/null) != "true" ]]; then
             echo "disconnected"
             exit 0
        fi

        # Check if the 'host' value in Nextcloud config is set to 'redis'
        host_val=$(docker exec --user www-data "$nc_cid" php occ config:system:get redis host 2>/dev/null || echo "")
        
        if [[ "$host_val" == "redis" ]]; then
            echo "connected"
        else
            echo "unconfigured"
        fi
        ;;
    redis_configure)
        configure_nextcloud_redis
        ;;
    setup)
        # $4 is the path to a 0600 file holding the password — keeps the secret
        # out of argv (and therefore out of `ps`). Read it, shred it, then setup.
        _ftp_pass_file="${4}"
        [ -f "$_ftp_pass_file" ] || die "FTP password file not found: $_ftp_pass_file"
        _ftp_pass="$(cat "$_ftp_pass_file")"
        shred -u "$_ftp_pass_file" 2>/dev/null || rm -f "$_ftp_pass_file"
        setup_ftp_user "${2}" "${3}" "$_ftp_pass"
        unset _ftp_pass
        ;;
    delete)
        delete_ftp_user "${2}"
        ;;
    network_info)
        network_info
        ;;
    network_pin)
        network_pin "${2}" "${3}" "${4}" "${5:-}" "${6:-180}"
        ;;
    network_confirm)
        network_confirm
        ;;
    network_dhcp)
        network_dhcp
        ;;
    finish_restore)
        # Closes out a restore that the setup wizard chained onto the first
        # deploy. $2 is the chain's exit code.
        #
        # Runs on failure too, and deliberately so: deploy.sh no longer
        # promotes the credentials on this path, so without this the master
        # password of a box whose restore died would never be readable — and
        # .restoring would keep the wizard on the progress screen forever.
        # The failure flag is what stops the handover page from then claiming
        # the files are back.
        if [[ "${2:-0}" != "0" ]]; then
            touch "$INSTALL_DIR/.restore_failed"
            log_error "Restore did not complete (exit ${2:-0}). Handing over credentials anyway."
        fi
        promote_install_creds
        rm -f "$INSTALL_DIR/.restoring"
        ;;
    ha_admin)
        create_ha_admin "${2:-}"
        ;;
    setup_ai)
        setup_llama_server || { log_error "llama-server setup failed. Aborting AI stack install."; exit 1; }
        setup_whisper_server || log_warn "whisper-server setup failed. Voice messages will not be transcribed."
        setup_openclaw
        ;;
    stop_ai)
        run_as_admin openclaw daemon stop 2>/dev/null || true
        log_info "OpenClaw stopped."
        systemctl disable --now llama-server 2>/dev/null || true
        log_info "llama-server stopped and disabled."
        systemctl disable --now whisper-proxy 2>/dev/null || true
        systemctl disable --now whisper-server 2>/dev/null || true
        log_info "whisper-server and proxy stopped and disabled."
        ;;
    switch_model)
        log_info "=== Switching AI model ==="
        # Stop running services
        run_as_admin openclaw daemon stop 2>/dev/null || true
        systemctl stop llama-server 2>/dev/null || true
        systemctl stop whisper-server 2>/dev/null || true
        log_info "Stopped AI services."

        # Re-run full setup (downloads new model if needed, regenerates service, starts)
        # Previously-downloaded models are kept on disk for faster switching.
        setup_llama_server || { log_error "Model switch failed during llama-server setup."; exit 1; }
        setup_whisper_server || log_warn "whisper-server restart failed."
        setup_openclaw

        log_info "Model switch complete."
        ;;
    update_llama)
        log_info "=== Reinstalling llama-server at the pinned release ==="
        load_env
        systemctl stop llama-server 2>/dev/null || true
        install_llamacpp "true"
        setup_llama_server || { log_error "Failed to restart after update."; exit 1; }
        log_info "llama-server updated and restarted."
        ;;
    refresh_whisper_runtime)
        refresh_whisper_runtime
        ;;
    apply_whisper_device)
        load_env
        apply_whisper_device
        ;;
    refresh_llama_runtime)
        # Env-only SYCL changes (the OpenCL ICD path) must land without a
        # llama.cpp rebuild. No-op until the binary exists, so a first install
        # stays with start_ai_auto_setup.
        [[ "${HB_GPU_BACKEND:-}" == "sycl" ]] || exit 0
        bin_path=$(get_llama_bin_path)
        [[ -x "$bin_path" ]] || exit 0
        launcher="$(dirname "$bin_path")/llama-sycl-server.sh"
        dropin="/etc/systemd/system/llama-server.service.d/10-sycl.conf"
        before=$(cat "$launcher" "$dropin" 2>/dev/null || true)
        _install_sycl_runtime
        _install_arc_firmware
        _write_sycl_launcher "$bin_path" >/dev/null
        after=$(cat "$launcher" "$dropin" 2>/dev/null || true)
        if [[ "$before" == "$after" ]]; then
            exit 0
        fi
        if systemctl is-active --quiet llama-server 2>/dev/null; then
            log_info "SYCL runtime env changed; restarting llama-server."
            systemctl restart llama-server
        fi
        ;;
    refresh_openclaw_origins)
        load_env
        CFG="${HOMEBRAIN_HOME}/.openclaw/openclaw.json"
        [[ -f "$CFG" ]] || exit 0
        TMP=$(mktemp "${CFG}.origins.XXXXXX")
        trap 'rm -f "$TMP"' EXIT
        cp -p "$CFG" "$TMP"
        jq --argjson origins "$(openclaw_origins)" \
            '.gateway.controlUi.allowedOrigins = $origins' "$CFG" > "$TMP"
        if ! cmp -s "$CFG" "$TMP"; then
            mv "$TMP" "$CFG"
            run_as_admin systemctl --user restart openclaw-gateway
        fi
        ;;
    refresh_openclaw)
        # Re-register the bundled HomeBrain OpenClaw plugins and re-patch
        # openclaw.json against the current install, restarting the gateway only
        # if the file actually changed. Invoked by update.sh's no-version-bump
        # path. MUST be run as a subprocess (not sourced) — see the note there:
        # as a subprocess our SCRIPT_DIR resolves correctly (so load_versions and
        # the plugins root point at the real install dir) and any die() stays
        # contained to this process.
        load_env 2>/dev/null || true
        CFG="${HOMEBRAIN_HOME:-/home/homebrain}/.openclaw/openclaw.json"
        if [[ ! -f "$CFG" ]]; then
            log_info "No openclaw.json present — skipping openclaw refresh."
            exit 0
        fi
        cp "$CFG" "${CFG}.preupdate"
        remove_whatsapp_plugins
        load_versions
        install_searxng_plugin
        # The drop-in carries settings with no openclaw.json path. Unlike the
        # config — which OpenClaw hot-reloads, `[reload] config hot reload
        # applied` — a systemd Environment= change needs daemon-reload plus a
        # real restart, so track whether it moved and fold that into the
        # restart decision below.
        DROPIN=$(openclaw_gateway_dropin_path)
        DROPIN_BEFORE=$(cat "$DROPIN" 2>/dev/null || true)
        write_openclaw_gateway_dropin
        DROPIN_CHANGED=false
        if [[ "$(cat "$DROPIN" 2>/dev/null || true)" != "$DROPIN_BEFORE" ]]; then
            DROPIN_CHANGED=true
            run_as_admin systemctl --user daemon-reload >/dev/null 2>&1 || true
        fi
        if patch_openclaw_config "$CFG" "${AI_MODEL_ID:-}" "$(resolve_llama_ctx_size)"; then
            # patch_openclaw_config rewrites the file as whoever runs this
            # (root, from update.sh). Restore the gateway user's ownership —
            # a root-owned 600 config is unreadable to the homebrain-run
            # gateway, which then crash-loops. Latent until the first refresh
            # that actually changed the file (the WhatsApp one-shot migration).
            chown "${HOMEBRAIN_USER:-homebrain}:${HOMEBRAIN_USER:-homebrain}" "$CFG" 2>/dev/null || true
            chmod 600 "$CFG" 2>/dev/null || true
            seed_openclaw_workspace 1
            if ! cmp -s "${CFG}.preupdate" "$CFG" || [[ "$DROPIN_CHANGED" == "true" ]]; then
                log_info "openclaw plugins/config/drop-in changed — restarting daemon to apply."
                run_as_admin systemctl --user restart openclaw-gateway >/dev/null 2>&1 \
                    || log_warn "openclaw-gateway restart failed — check logs."
            else
                log_info "openclaw plugins/config already current — no daemon restart."
            fi
            # After the restart: the scratch lives in the gateway's database,
            # so the read needs a gateway that answers. Before it, the read
            # could land while OpenClaw restarted itself for the patched config
            # (a `browser` change does that) and fail.
            if wait_for_openclaw_gateway 90; then
                seed_heartbeat_scratch
            else
                log_warn "The OpenClaw gateway is not answering — heartbeat scratch not seeded."
            fi
        fi
        rm -f "${CFG}.preupdate"
        ;;
    migrate)
        load_env 2>/dev/null || true   # .env may not exist on first provision
        migrate_to_consolidated_layout
        ;;
    *)
        echo "Usage: $0 {setup <nc_user> <ftp_user> <pass_file> | delete <ftp_user> | network_info | network_pin <ip> <prefix> <gw> [dns] [revert_secs] | network_confirm | network_dhcp}"
        exit 1
        ;;
esac
fi
