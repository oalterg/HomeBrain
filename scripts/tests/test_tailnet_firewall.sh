#!/bin/bash
# Run as root on Linux. Everything happens in two network namespaces of its
# own (the box and a client), so the host's interfaces and firewall are not
# touched, and a real tailscale0 on the host does not matter.
#
# scripts/tailnet_firewall.sh with the kernel's own filtering: a client on
# tailscale0 reaches the app ports and the short addresses' port 80 and nothing
# else (not Caddy's 443), SSH only with the
# developer option, a client on the LAN is not touched, and connections the box
# opens over the private network still get their replies. IPv4 and IPv6.
#
#   sudo bash scripts/tests/test_tailnet_firewall.sh
set -euo pipefail
ROOT=$(cd "$(dirname "$0")/../.." && pwd)
TMP=$(mktemp -d)
BOX=hb-tsfw-box
CLIENT=hb-tsfw-client
pids=()
cleanup() {
    kill "${pids[@]}" 2>/dev/null || true
    # $! is the subshell around box/client, not the server inside it; whatever
    # still runs in the namespaces would outlive them and hold the login open.
    local ns
    for ns in "$BOX" "$CLIENT"; do
        ip netns pids "$ns" 2>/dev/null | xargs -r kill 2>/dev/null || true
    done
    ip netns del "$BOX" 2>/dev/null || true
    ip netns del "$CLIENT" 2>/dev/null || true
    rm -rf "$TMP"
}
trap cleanup EXIT

fails=0
pass() { echo "PASS $1"; }
fail() { echo "FAIL $1"; fails=$((fails + 1)); }
box() { ip netns exec "$BOX" "$@"; }
client() { ip netns exec "$CLIENT" "$@"; }

# The box's end of the private network is a veth named tailscale0, its LAN is
# a second veth. The client has the other ends and picks the path by address.
ip netns add "$BOX"
ip netns add "$CLIENT"
box ip link set lo up
client ip link set lo up
ip link add hb-tsfw-ts netns "$BOX" type veth peer name hb-tsfw-tsp netns "$CLIENT"
ip link add hb-tsfw-lan netns "$BOX" type veth peer name hb-tsfw-lanp netns "$CLIENT"
box ip link set hb-tsfw-ts name tailscale0
box ip addr add 100.64.250.1/30 dev tailscale0
box ip addr add fd7a:115c:a1e0:fa::1/64 dev tailscale0 nodad
box ip addr add 172.29.251.1/30 dev hb-tsfw-lan
box ip link set tailscale0 up
box ip link set hb-tsfw-lan up
client ip addr add 100.64.250.2/30 dev hb-tsfw-tsp
client ip addr add fd7a:115c:a1e0:fa::2/64 dev hb-tsfw-tsp nodad
client ip addr add 172.29.251.2/30 dev hb-tsfw-lanp
client ip link set hb-tsfw-tsp up
client ip link set hb-tsfw-lanp up

# Listeners on the box: an app port, Caddy's two, an unpublished port and SSH's.
listen() {  # listen <port>: a TCP server on every address of the box
    box python3 - "$1" > "$TMP/listen-$1.log" 2>&1 <<'PY' &
import socket, sys
s = socket.socket(socket.AF_INET6)
s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s.bind(("::", int(sys.argv[1])))
s.listen(16)
while True:
    c, _ = s.accept()
    c.sendall(b"hi\n")
    c.close()
PY
    pids+=($!)
}
listen 22
listen 80
listen 443
listen 9443
listen 8099
# A server on the client, for a connection the box opens itself.
client python3 -m http.server 8088 --bind 100.64.250.2 > "$TMP/client-server.log" 2>&1 &
pids+=($!)
sleep 1

reach() {  # reach <address> <port>: connect from the client
    client timeout 3 bash -c "exec 3<>/dev/tcp/$1/$2" 2>/dev/null
}
expect_open()   { if reach "$1" "$2"; then pass "$3"; else fail "$3"; fi; }
expect_closed() { if reach "$1" "$2"; then fail "$3"; else pass "$3"; fi; }
jumps() { box iptables -w -t mangle -S PREROUTING | grep -c -- '-j HOMEBRAIN_TAILNET' || true; }

expect_open 100.64.250.1 8099 "without the filter the private network reaches any port (setup check)"

env_file="$TMP/env"
printf "REMOTE_SSH='false'\n" > "$env_file"
fw() { box env HOMEBRAIN_ENV_FILE="$env_file" bash "$ROOT/scripts/tailnet_firewall.sh"; }
fw
fw
if [[ $(jumps) == 1 ]]; then pass "a second run adds no second jump"; else fail "a second run adds no second jump ($(jumps))"; fi
if [[ $(box iptables -w -t mangle -S HOMEBRAIN_TAILNET | tail -1) == "-A HOMEBRAIN_TAILNET -j DROP" ]]; then
    pass "the chain ends in a drop"
else
    fail "the chain ends in a drop"
fi

expect_open   100.64.250.1 9443 "private network reaches an app port"
expect_open   100.64.250.1 80 "private network reaches the short addresses"
expect_closed 100.64.250.1 443 "private network does not reach the LAN names on 443"
expect_closed 100.64.250.1 8099 "private network does not reach an unpublished port"
expect_closed 100.64.250.1 22 "private network does not reach SSH"
expect_open   fd7a:115c:a1e0:fa::1 9443 "private network reaches an app port over IPv6"
expect_open   fd7a:115c:a1e0:fa::1 80 "private network reaches the short addresses over IPv6"
expect_closed fd7a:115c:a1e0:fa::1 443 "private network does not reach the LAN names on 443 over IPv6"
expect_closed fd7a:115c:a1e0:fa::1 8099 "private network does not reach an unpublished port over IPv6"
expect_closed fd7a:115c:a1e0:fa::1 22 "private network does not reach SSH over IPv6"
expect_open   172.29.251.1 8099 "the LAN is not filtered"
expect_open   172.29.251.1 22 "the LAN still reaches SSH"
if client ping -c1 -W2 100.64.250.1 >/dev/null; then pass "ping over the private network"
else fail "ping over the private network"; fi
if box curl --noproxy '*' -fsS --max-time 3 -o /dev/null http://100.64.250.2:8088/; then
    pass "the box's own connection over the private network gets its reply"
else
    fail "the box's own connection over the private network gets its reply"
fi

printf "REMOTE_SSH='true'\n" > "$env_file"
fw
expect_open   100.64.250.1 22 "the developer option opens SSH"
expect_open   fd7a:115c:a1e0:fa::1 22 "the developer option opens SSH over IPv6"
expect_closed 100.64.250.1 8099 "the developer option opens nothing else"

printf "REMOTE_SSH='false'\n" > "$env_file"
fw
expect_closed 100.64.250.1 22 "turning the option off closes SSH again"
if [[ $(jumps) == 1 ]]; then pass "toggling keeps one jump"; else fail "toggling keeps one jump ($(jumps))"; fi

if (( fails )); then echo "$fails failed"; exit 1; fi
echo "all passed"
