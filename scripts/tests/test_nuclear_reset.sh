#!/usr/bin/env bash
#
# End-to-end run of nuclear_reset.sh on a machine with systemd that may be
# wiped (the CI runner). Real system and user units keep writing while the
# reset runs, as on a box in use. Only docker and reboot are stand-ins.
#
#   sudo bash scripts/tests/test_nuclear_reset.sh --wipe-this-machine
#
# Pins two gaps found on hardware on 2026-12-24: the previous owner's assistant
# data and logs survived the reset, and the next setup skipped the AI because
# the old openclaw command and llama unit still counted as an installed stack.

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
if [[ "${1:-}" != "--wipe-this-machine" || $EUID -ne 0 || -e /opt/homebrain ]]; then
    echo "Wipes the machine: needs root, --wipe-this-machine and no HomeBrain install." >&2
    exit 2
fi

pass=0
fail=0
ok()  { printf '  ok    %s\n' "$1"; pass=$((pass + 1)); }
bad() { printf '  FAIL  %s\n' "$1"; fail=$((fail + 1)); }
check() { local what="$1"; shift; if "$@"; then ok "$what"; else bad "$what"; fi; }
gone() { [[ ! -e "$1" && ! -L "$1" ]]; }

MARK="previous-owner-$RANDOM$RANDOM"
HB=/home/homebrain
STATE=/var/lib/homebrain
LOGS=/var/log/homebrain
UNITS=/etc/systemd/system
TMP="$(mktemp -d)"
chmod 755 "$TMP"

# --- A box in use -------------------------------------------------------
id homebrain >/dev/null 2>&1 || useradd -m -s /bin/bash homebrain
loginctl enable-linger homebrain
uid=$(id -u homebrain)
for _ in $(seq 50); do [[ -S /run/user/$uid/bus ]] && break; sleep 0.2; done
user_ctl() { sudo -u homebrain XDG_RUNTIME_DIR="/run/user/$uid" systemctl --user "$@"; }

mkdir -p /opt/homebrain "$STATE/media" "$LOGS" /mnt/backup
cp -r "$REPO"/{scripts,config,src,docker-compose.yml} /opt/homebrain/
echo "FACTORY_PASSWORD=factory" > /opt/homebrain/factory_config.txt
echo "MANAGER_PASSWORD='$MARK'" > /opt/homebrain/.env
echo failed > /opt/homebrain/.ai_setup_state
echo archive > /mnt/backup/homebrain_backup_1.tar.gz

put() { local f; for f in "$@"; do mkdir -p "$(dirname "$f")"; echo "$MARK" > "$f"; done; }
put "$HB"/.openclaw/state/openclaw.sqlite "$HB"/.openclaw.update-captures/doctor-1/payload/0 \
    "$HB"/ai-runtime/llama-prompt-cache/1.cache "$HB"/models/m.gguf \
    "$HB"/pictures/1.json "$HB"/videos/1.json "$HB"/ComfyUI/output/pictures/1.png \
    "$HB"/picture-comfy.log "$HB"/nextcloud-data/f "$HB"/vault-data/f \
    "$STATE"/media/jobs.sqlite3 "$STATE"/owner_vault.json "$STATE"/email_watch_state.json \
    "$LOGS"/mcp-vault-audit.log "$LOGS"/mcp-email-audit.log.2.gz "$LOGS"/manager.log
echo binary > "$HB/ai-runtime/llama-server"
chown -R homebrain:homebrain "$HB"

# Services that write their file again as soon as it is gone.
writer() { printf '#!/bin/bash\necho %s\nwhile :; do mkdir -p "$(dirname "%s")"; echo %s > "%s"; sleep 0.1; done\n' "$MARK" "$2" "$MARK" "$2" > "$1"; chmod 755 "$1"; }
writer "$TMP/gateway" "$HB/.openclaw/openclaw.json"
writer "$TMP/watch" "$STATE/ha_watch_state.json"
unit() { printf '[Service]\nExecStart=%s\nRestart=always\n[Install]\nWantedBy=%s\n' "$2" "$3" > "$1"; }
for u in llama-server whisper-server whisper-proxy; do
    unit "$UNITS/$u.service" "/bin/sleep infinity" multi-user.target
    mkdir -p "$UNITS/$u.service.d"
    printf '[Service]\nNice=1\n' > "$UNITS/$u.service.d/20-x.conf"
done
unit "$UNITS/homebrain-ha-watch.service" "$TMP/watch" multi-user.target
sudo -u homebrain mkdir -p "$HB/.config/systemd/user"
unit "$HB/.config/systemd/user/openclaw-gateway.service" "$TMP/gateway" default.target
systemctl daemon-reload
systemctl enable --now llama-server whisper-server whisper-proxy homebrain-ha-watch 2>/dev/null
user_ctl daemon-reload
user_ctl enable --now openclaw-gateway 2>/dev/null

mkdir "$TMP/pkg"
printf '{"name":"openclaw","version":"1.0.0","bin":"cli.sh"}' > "$TMP/pkg/package.json"
printf '#!/bin/sh\nexit 0\n' > "$TMP/pkg/cli.sh"
chmod 755 "$TMP/pkg/cli.sh"
(cd "$TMP/pkg" && npm pack --silent >/dev/null && npm install -g --silent ./openclaw-1.0.0.tgz)

mkdir "$TMP/bin"
printf '#!/bin/sh\nexit 0\n' > "$TMP/bin/docker"
printf '#!/bin/sh\ntouch %s/rebooted\n' "$TMP" > "$TMP/bin/reboot"
chmod 755 "$TMP"/bin/*

INSTALL_DIR=/opt/homebrain
export INSTALL_DIR
stack_installed() { bash -c 'source /opt/homebrain/scripts/common.sh 2>/dev/null; ai_stack_installed'; }
in_journal() { journalctl --sync; journalctl -o cat --no-pager 2>/dev/null | grep -qxF "$MARK"; }
sleep 2

echo "== before: the box is in use =="
check "the AI stack counts as installed" stack_installed
check "the gateway runs" user_ctl is-active --quiet openclaw-gateway
check "the journal holds the owner's lines" in_journal

echo "== the reset =="
PATH="$TMP/bin:$PATH" bash /opt/homebrain/scripts/nuclear_reset.sh true false > "$TMP/out" 2>&1
check "it runs through to the reboot" test -e "$TMP/rebooted"
# What a reboot does to the user's services.
systemctl restart "user@$uid.service"
sleep 3

echo "== nothing of the previous owner is left =="
left=$(grep -rlF "$MARK" "$HB" "$STATE" "$LOGS" /opt/homebrain /var/log 2>/dev/null)
[[ -z "$left" ]] && ok "no file holds the owner's data" || bad "still there: $(echo "$left" | sort -u | tr '\n' ' ')"
check "the journal is clean" bash -c "! journalctl -o cat --no-pager 2>/dev/null | grep -qxF $MARK"
check "nobody wrote .openclaw back" gone "$HB/.openclaw"

echo "== what has to survive =="
check "the factory password" grep -q '^FACTORY_PASSWORD=factory$' /opt/homebrain/factory_config.txt
check "the backup" test -s /mnt/backup/homebrain_backup_1.tar.gz
check "the AI runtime (default option)" test -s "$HB/ai-runtime/llama-server"
check "the backup epoch" test -s "$STATE/backup_epoch.json"
check "the reset's own log" grep -q 'NUCLEAR RESET COMPLETE' "$LOGS/nuclear_reset.log"

echo "== the next setup installs the AI by itself =="
for u in llama-server whisper-server whisper-proxy; do
    check "$u is removed" bash -c "[[ ! -e $UNITS/$u.service && ! -e $UNITS/$u.service.d ]]"
done
check "no old setup state" gone /opt/homebrain/.ai_setup_state
# deploy.sh ends with this call. The card and the installer are stand-ins.
printf '#!/bin/bash\n[[ "$1" == setup_ai ]] && touch %s/ai-setup-ran\n' "$TMP" > /opt/homebrain/scripts/utilities.sh
bash -c 'source /opt/homebrain/scripts/common.sh; HB_GPU_DRIVER=amdgpu; AI_MODEL_ID=x; start_ai_auto_setup' 2>&1 | sed 's/^/        /'
for _ in $(seq 20); do [[ -e "$TMP/ai-setup-ran" ]] && break; sleep 0.5; done
check "the AI setup starts" test -e "$TMP/ai-setup-ran"

echo "$pass passed, $fail failed"
[[ "$fail" -eq 0 ]] || { tail -40 "$TMP/out"; exit 1; }
