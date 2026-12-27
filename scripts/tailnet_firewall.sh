#!/bin/bash
# The private network (tailscale0) reaches only the published apps
# (config/names.json), not SSH and not any other port of the box.
#
# tailscaled runs this before it starts (common.sh: ensure_tailnet_firewall),
# so the box never joins the network unfiltered: if the rules cannot be
# installed, tailscaled does not start. Fail closed, like manager_firewall.sh.
#
# The chain hangs off mangle PREROUTING. That runs before Tailscale's ts-input,
# which accepts everything on tailscale0, and before Docker forwards 80/443 to
# Caddy. Nothing there ends a packet's path early, so rule order cannot undo
# the drop.
#
# 80 is open for the short addresses (http://homebrain/nc/, src/names.py):
# Caddy only redirects there. 443 stays closed: no certificate exists for a bare
# name, and Caddy serves the .local names there, which the dashboard takes for
# the home network (app.py: _is_lan_request).
#
# REMOTE_SSH=true in .env also lets SSH (22) through: the developer option in
# Settings -> System Configuration. Off by default.
set -euo pipefail

TS_IF=tailscale0
CHAIN=HOMEBRAIN_TAILNET
APP_PORTS=$(jq -er '[.[].port] | join(",")' "$(dirname "$0")/../config/names.json")
ENV_FILE=${HOMEBRAIN_ENV_FILE:-/opt/homebrain/.env}

ssh=false
if [[ -f "$ENV_FILE" ]] && grep -qE "^REMOTE_SSH=['\"]?true['\"]?[[:space:]]*$" "$ENV_FILE"; then
    ssh=true
fi

apply() {
    local ipt=$1 icmp=$2
    # One transaction replaces the chain, so a reload never leaves it open.
    {
        echo "*mangle"
        echo ":$CHAIN - [0:0]"
        # Replies to connections the box opened itself.
        echo "-A $CHAIN -m conntrack --ctstate ESTABLISHED,RELATED -j RETURN"
        echo "-A $CHAIN -p tcp -m multiport --dports $APP_PORTS -j RETURN"
        echo "-A $CHAIN -p tcp --dport 80 -j RETURN"
        if [[ $ssh == true ]]; then
            echo "-A $CHAIN -p tcp --dport 22 -j RETURN"
        fi
        echo "-A $CHAIN -p $icmp -j RETURN"
        echo "-A $CHAIN -j DROP"
        echo "COMMIT"
    } | "$ipt-restore" -w --noflush
    "$ipt" -w -t mangle -C PREROUTING -i "$TS_IF" -j "$CHAIN" 2>/dev/null \
        || "$ipt" -w -t mangle -I PREROUTING 1 -i "$TS_IF" -j "$CHAIN"
}

apply iptables icmp
# A kernel booted without IPv6 has no IPv6 traffic to filter.
if [[ -e /proc/net/if_inet6 ]]; then
    apply ip6tables ipv6-icmp
fi

if [[ $ssh == true ]]; then
    echo "tailnet filter: the published apps and SSH (developer option)"
else
    echo "tailnet filter: the published apps only"
fi
