"""Remote access over a mesh VPN on the owner's own account.

Flask-free. The dashboard routes and the self-test share this module. See
docs/plans/REMOTE_ACCESS.md for the two rules it serves: HomeBrain operates no
server, and no third-party server can decipher the traffic.

The box joins the owner's Tailscale network. Four local services are then
published on the box's own name, with TLS ending on the box:

    https://<name>:9443       Nextcloud
    https://<name>:8443       Vault
    https://<name>:10000      Home Assistant
    https://<name>:4443       Dashboard

None of them is 443. The client binds <tailnet address>:<port> on the host
for each one, and on 443 that stops Docker publishing Caddy on every address:
the LAN names went dark on the first box this ran on.

All four are reachable only from devices on the owner's network.

Everything that touches the outside world goes through run(), which tests
replace. See scripts/tests/test_mesh.py.
"""
from __future__ import annotations

import fcntl
import ipaddress
import json
import logging
import os
import re
import subprocess
import tempfile
import time

import requests

from names import NAMES

TAILSCALE = "tailscale"
HOSTNAME = "homebrain"

# Published path -> (port on the box's name, local target). app.py derives every
# away-from-home URL from urls() below.
APPS = {
    "nextcloud": (NAMES["nextcloud"]["port"], "http://127.0.0.1:8080"),
    "vault": (NAMES["vault"]["port"], "http://127.0.0.1:8082"),
    "homeassistant": (NAMES["homeassistant"]["port"], "http://127.0.0.1:8123"),
}
DASHBOARD = (NAMES["dashboard"]["port"], "http://127.0.0.1:8000")

# Where restore.sh stages the identity a backup carried (common.sh:
# stage_mesh_identity). Present means "this box can resume as the device the
# backup came from"; the owner decides, because two live boxes on one key
# knock each other off the network.
IDENTITY_FILE = "/var/lib/homebrain/mesh_identity.state"

# Device keys the owner turned down. The lock already blocks them; this only
# keeps them from asking again. A device that signs in anew gets a new key.
DENIED_FILE = "/var/lib/homebrain/mesh_denied.json"

# Share links from setup() that nobody has yet.
INVITES_FILE = "/var/lib/homebrain/mesh_invites.json"

# Printed when a feature is switched off for the owner's network. The CLI then
# either waits or exits 0 (cmd/tailscale/cli enableFeatureInteractive), so the
# link — not the exit code — is the signal.
_ENABLE_URL = re.compile(r"https://login\.tailscale\.com/\S+")
_SECRET = re.compile(r"disablement-secret:[0-9A-Fa-f]+")
_NODEKEY = re.compile(r"^nodekey:[0-9a-f]{64}$")
_TLPUB = re.compile(r"^tlpub:[0-9a-f]{64}$")
_TOKEN = re.compile(r"^tskey-api-[A-Za-z0-9]+-[A-Za-z0-9]+$")

# Share links made at setup. Unused ones expire after 30 days.
INVITES = 5


def run(argv, timeout=20):
    """(returncode, combined output) of a tailscale CLI call.

    Never raises. A timeout returns 124 with whatever was printed so far: the
    CLI prints an approval link and then waits when the owner's network has a
    feature switched off, and that link is the part we need.
    """
    try:
        r = subprocess.run([TAILSCALE, *argv], capture_output=True, text=True,
                           timeout=timeout)
        return r.returncode, (r.stdout or "") + (r.stderr or "")
    except subprocess.TimeoutExpired as e:
        out = e.stdout or b""
        err = e.stderr or b""
        if isinstance(out, bytes):
            out = out.decode(errors="replace")
        if isinstance(err, bytes):
            err = err.decode(errors="replace")
        return 124, out + err
    except FileNotFoundError:
        return 127, "tailscale is not installed"
    except Exception as e:  # pragma: no cover - defensive
        return 1, str(e)


def _json(argv, timeout=20):
    rc, out = run(argv, timeout=timeout)
    if rc == 127:
        return None
    try:
        return json.loads(out)
    except ValueError:
        return None


def urls(dns_name):
    """Away-from-home URLs for a box whose mesh name is dns_name."""
    if not dns_name:
        return {}
    out = {}
    for app, (port, _target) in APPS.items():
        out[app] = f"https://{dns_name}:{port}"
    out["dashboard"] = f"https://{dns_name}:{DASHBOARD[0]}"
    return out


def short_urls(dns_name):
    """The addresses short enough to type, dashboard first. http://homebrain/nc/
    redirects to the one in urls() (config/Caddyfile, app.py: go).

    Only the owner's own devices know the box by its bare name; someone the
    box is shared with has to use the full one. The last slash matters: without
    it Chrome searches for the words instead.
    """
    host = dns_name.split(".")[0]
    return [f"http://{host}/" + (f"{n['short']}/" if n["short"] else "") for n in NAMES.values()]


def host_port(dns_name, app):
    """`name:port` — the form the *_TRUSTED_DOMAINS keys carry."""
    return f"{dns_name}:{APPS[app][0]}"


def _published():
    """The ports this box publishes, from `tailscale serve status --json`."""
    serve = _json(["serve", "status", "--json"]) or {}
    return sorted(int(port) for port in serve.get("TCP") or {})


def status():
    """Everything the dashboard card and the self-test need, in one read.

    state is one of: not_installed, stopped, needs_login, needs_approval,
    starting, running. Anything the daemon reports that we do not recognise is
    "stopped", never "running".
    """
    carried = os.path.exists(IDENTITY_FILE)
    st = _json(["status", "--json"])
    if st is None:
        return {"state": "not_installed", "carried": carried}
    backend = st.get("BackendState", "")
    state = {"Running": "running", "NeedsLogin": "needs_login",
             "Starting": "starting", "NeedsMachineAuth": "needs_approval"}.get(backend, "stopped")
    me = st.get("Self") or {}
    dns_name = (me.get("DNSName") or "").rstrip(".")
    out = {
        "state": state,
        "auth_url": st.get("AuthURL") or "",
        "dns_name": dns_name if state == "running" else "",
        "ips": me.get("TailscaleIPs") or [],
        "tailnet": ((st.get("CurrentTailnet") or {}).get("Name") or ""),
        # Empty while HTTPS certificates are switched off for the network.
        "https_ready": bool(st.get("CertDomains")),
        "version": (st.get("Version") or "").split("-")[0],
        # Absent when the owner has switched key expiry off for this box.
        # While it is present, remote access stops on that date until the
        # owner signs the box in again.
        "key_expiry": me.get("KeyExpiry") or "",
        "carried": carried,
        "lock": {"enabled": False, "signed": False, "pending": []},
        "published": [],
    }
    if state != "running":
        return out

    lock = _json(["lock", "status", "--json"]) or {}
    denied = _load(DENIED_FILE)
    out["lock"] = {
        "enabled": bool(lock.get("Enabled")),
        # This box's own key is signed. False on a locked network means the
        # box is locked out and must be signed from a trusted device.
        "signed": bool(lock.get("NodeKeySigned")),
        "pending": [
            # No name means the device of someone the box is shared with:
            # Tailscale hides those names from the sharer.
            {"name": (p.get("DNSName") or "").rstrip("."),
             "ip": (p.get("TailscaleIPs") or [""])[0],
             "nodekey": p.get("NodeKey") or "",
             "denied": p.get("NodeKey") in denied}
            for p in (lock.get("FilteredPeers") or [])
            if _NODEKEY.match(p.get("NodeKey") or "")
        ],
    }
    out["published"] = _published()
    out["urls"] = urls(dns_name)
    out["short_urls"] = short_urls(dns_name)
    return out


def household_rule():
    """The access rule the owner pastes into their network's policy, once.

    The owner's devices reach everything, as with Tailscale's default. Anyone
    the box is shared with reaches the three apps: not the dashboard, not SSH.
    A share only ever reaches the shared machine, so "*" means this box, and
    there is no address in the rule to go stale. The ssh block is Tailscale's
    default, kept so that pasting changes nothing else.
    """
    return json.dumps({
        "grants": [
            {"src": ["autogroup:member"], "dst": ["*"], "ip": ["*"]},
            {"src": ["autogroup:shared"], "dst": ["*"],
             "ip": [f"tcp:{port}" for port, _t in APPS.values()]},
        ],
        "ssh": [{"action": "check", "src": ["autogroup:member"], "dst": ["autogroup:self"],
                 "users": ["autogroup:nonroot", "root"]}],
    }, indent=2)


def household():
    """Who else reaches this box, and whether the rules keep them to the apps.

    Read from the box's own view of the network, because the box keeps no key
    for the owner's account after setup().

    limited: True when nothing but the three app ports is open to a device
    that is not the owner's; None when the rules could not be read.
    """
    st = _json(["status", "--json"]) or {}
    if st.get("BackendState") != "Running":
        return {"error": "The private network is not connected."}
    # The rules the network sends this box: who may reach which of its ports.
    netmap = _json(["debug", "netmap"], timeout=30)
    # The netmap's profiles, because status leaves out the users of shared-in
    # devices (seen on the Pi, 1.104.7).
    users = (netmap or {}).get("UserProfiles") or st.get("User") or {}
    me = st.get("Self") or {}
    mine = set(me.get("TailscaleIPs") or [])
    people = {}
    for peer in (st.get("Peer") or {}).values():
        uid = peer.get("UserID")
        if uid == me.get("UserID") and not peer.get("ShareeNode"):
            mine.update(peer.get("TailscaleIPs") or [])
            continue
        user = users.get(str(uid)) or {}
        person = people.setdefault(uid, {
            "name": user.get("DisplayName") or user.get("LoginName") or "",
            # A share sees this box only. Anyone else is a member of the
            # owner's network and sees every device on it.
            "shared": bool(peer.get("ShareeNode")),
            "devices": [],
        })
        person["devices"].append({
            # Tailscale hides a shared-in device's name from the sharer.
            "name": "" if peer.get("ShareeNode") else peer.get("HostName") or "",
            "online": bool(peer.get("Online"))})
    return {
        "people": sorted(people.values(), key=lambda p: p["name"].lower()),
        "limited": _only_mine((netmap or {}).get("PacketFilterRules"), mine),
        "rule": household_rule(),
    }


def _only_mine(rules, mine):
    """True when every source allowed past the app ports is one of mine.

    Fails closed: a source that is a range or "*" counts as someone else.
    """
    # A missing or empty debug field cannot establish that sharing is limited.
    if not isinstance(rules, list) or not rules:
        return None
    apps = {port for port, _t in APPS.values()}
    mine = {ipaddress.ip_address(ip) for ip in mine}
    for rule in rules:
        if not rule.get("DstPorts") or not rule.get("SrcIPs"):
            return None
        ports = [p.get("Ports") or {} for p in rule["DstPorts"]]
        if all(p.get("First") == p.get("Last") and p.get("First") in apps for p in ports):
            continue
        for src in rule["SrcIPs"]:
            try:
                net = ipaddress.ip_network(src, strict=False)
            except ValueError:
                return False
            if net.num_addresses != 1 or net.network_address not in mine:
                return False
    return True


def connect():
    """Start a sign-in. Returns {"auth_url", "qr"} or {"error"}.

    `up --json` prints the sign-in link at once and then waits for the owner
    to finish in a browser. We do not wait with it: the daemon keeps the
    pending sign-in, and status() shows the link until it completes.
    """
    rc, out = run(["up", f"--hostname={HOSTNAME}", "--json", "--timeout=8s"], timeout=15)
    if rc == 127:
        return {"error": "The private network software is not installed."}
    try:
        data = json.loads(out[: out.rindex("}") + 1])
    except ValueError:
        data = {}
    if data.get("BackendState") == "Running":
        return {"connected": True}
    if data.get("AuthURL"):
        return {"auth_url": data["AuthURL"], "qr": data.get("QR", "")}
    st = _json(["status", "--json"]) or {}
    if st.get("BackendState") == "Running":
        return {"connected": True}
    if st.get("AuthURL"):
        return {"auth_url": st["AuthURL"], "qr": ""}
    return {"error": (out.strip().splitlines() or ["No sign-in link was offered."])[-1][:200]}


def _api(token, method, path, body=None, **headers):
    """One call to the Tailscale API. Raises requests.RequestException."""
    r = requests.request(method, f"https://api.tailscale.com/api/v2/{path}", json=body,
                         headers={"Authorization": f"Bearer {token}", **headers}, timeout=20)
    r.raise_for_status()
    return r.json() if r.content else None


def setup(token):
    """Do everything the owner would otherwise do in the Tailscale console.

    token is an API access token the owner made for this. It can change their
    whole network, so it is used here, deleted at Tailscale, and never stored.
    Safe to repeat: a second run only adds share links.

    Returns {} or {"error"}.
    """
    if not _TOKEN.match(token or ""):
        return {"error": "That is not a Tailscale API access token. It starts with tskey-api-."}
    try:
        return _setup(token)
    except requests.HTTPError as e:
        if e.response.status_code == 401:
            return {"error": "Tailscale does not accept this key. Make a new one."}
        logging.warning("private network setup: %s", e)
        return {"error": f"Tailscale refused a step ({e.response.status_code}). Try again."}
    except requests.RequestException:
        return {"error": "Tailscale could not be reached. Check the internet connection."}
    finally:
        try:
            _api(token, "DELETE", f"tailnet/-/keys/{token.split('-')[2]}")
        except requests.RequestException as e:
            logging.warning("private network setup: could not delete the key: %s", e)


def _setup(token):
    me = _json(["status", "--json"]) or {}
    if me.get("BackendState") != "Running":
        key = _api(token, "POST", "tailnet/-/keys", {
            "capabilities": {"devices": {"create": {"preauthorized": True}}},
            "expirySeconds": 600})["key"]
        # From a file: arguments are visible to every process on the box.
        with tempfile.NamedTemporaryFile("w") as f:
            f.write(key)
            f.flush()
            rc, out = run(["up", f"--hostname={HOSTNAME}", f"--auth-key=file:{f.name}",
                           "--timeout=60s"], timeout=70)
        if rc != 0:
            return {"error": ((out or "").strip().splitlines() or ["Could not join."])[-1][:200]}
        me = _json(["status", "--json"]) or {}
    # 404 when the key belongs to another network than the box.
    device = "device/" + me["Self"]["ID"]
    _api(token, "POST", f"{device}/key", {"keyExpiryDisabled": True})
    _api(token, "PATCH", "tailnet/-/settings", {"httpsEnabled": True})
    try:
        # Only over the policy Tailscale made: never over the owner's own rules.
        _api(token, "POST", "tailnet/-/acl", json.loads(household_rule()), **{"If-Match": '"ts-default"'})
    except requests.HTTPError as e:
        if e.response.status_code != 412:
            raise
        # The dashboard says when the owner's rules let people past the apps.
    res = publish()
    if res.get("error"):
        return res
    made = _api(token, "POST", f"{device}/device-invites", [{}] * INVITES)
    _save(INVITES_FILE, _load(INVITES_FILE)
          + [{"url": i["inviteUrl"], "made": time.time()} for i in made])
    return {}


def take_invite():
    """A share link nobody has yet, or "". Each works once, and Tailscale
    drops an unused one after 30 days."""
    links = [i for i in _load(INVITES_FILE) if time.time() - i["made"] < 29 * 86400]
    link = links.pop(0)["url"] if links else ""
    _save(INVITES_FILE, links)
    return link


def publish():
    """Publish the three apps and the dashboard on the box's name, private.

    Returns {"ok": True} or {"error", "enable_url"} — the link is the page where the
    owner switches HTTPS on for their network.
    """
    before = _published()
    was_on = bool(before)
    wanted = list(APPS.values()) + [DASHBOARD]
    # Anything else this box still publishes is from an earlier layout.
    for port in sorted(set(before) - {p for p, _t in wanted}):
        run(["serve", f"--https={port}", "off"])
    for port, target in wanted:
        rc, out = run(["serve", "--bg", f"--https={port}", target], timeout=25)
        bad = _publish_error(rc, out)
        if bad:
            return _publish_failed(bad, was_on)

    # Trust what the daemon reports, not our exit codes.
    got = _published()
    for port, _target in wanted:
        if port not in got:
            return _publish_failed({"error": f"Port {port} did not come up on the "
                                             "private network."}, was_on)
    return {"ok": True}


def _publish_failed(error, was_on):
    # A first publish that fails part-way leaves nothing behind. One that was
    # already on is left alone: clearing it would cut off an owner who is on
    # the dashboard through it.
    if not was_on:
        run(["serve", "reset"])
    return error


def _publish_error(rc, out):
    link = _ENABLE_URL.search(out or "")
    if link:
        return {"error": "HTTPS is switched off for your network. Open the link, "
                         "allow it, then try again.",
                "enable_url": link.group(0)}
    if rc != 0:
        return {"error": ((out or "").strip().splitlines() or ["failed"])[-1][:200]}
    return None


def lock_init():
    """Turn on Tailnet Lock with this box as the signing device.

    Returns {"secrets": [...]} — printed once by the CLI and never again. They
    are the only way to turn the lock off if this box is lost. Deliberately no
    --gen-disablement-for-support: that hands Tailscale a secret that undoes
    the lock, which is the party the lock is there to exclude.
    """
    lock = _json(["lock", "status", "--json"]) or {}
    if lock.get("Enabled"):
        return {"error": "The lock is already on."}
    key = lock.get("PublicKey") or ""
    if not _TLPUB.match(key):
        return {"error": "This box has no lock key yet. Connect it first."}
    rc, out = run(["lock", "init", "--gen-disablements=2", "--confirm", key], timeout=60)
    secrets = _SECRET.findall(out or "")
    if rc != 0 or not secrets:
        return {"error": ((out or "").strip().splitlines() or ["failed"])[-1][:200]}
    return {"secrets": secrets}


def lock_sign(nodekey):
    """Approve one waiting device. nodekey comes from status()["lock"]["pending"]."""
    if not _NODEKEY.match(nodekey or ""):
        return {"error": "Not a device key."}
    rc, out = run(["lock", "sign", nodekey], timeout=30)
    if rc != 0:
        return {"error": ((out or "").strip().splitlines() or ["failed"])[-1][:200]}
    return {"ok": True}


def _load(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return []


def _save(path, items):
    with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        json.dump(items, f)


def lock_deny(nodekey):
    """Turn down one waiting device. It stays blocked, and lock_sign still works."""
    lock = _json(["lock", "status", "--json"]) or {}
    waiting = [p.get("NodeKey") for p in (lock.get("FilteredPeers") or [])]
    if nodekey not in waiting:
        return {"error": "That device is no longer waiting."}
    # Keys that are no longer waiting drop out here, so the list cannot grow.
    keep = [k for k in _load(DENIED_FILE) if k in waiting and k != nodekey]
    _save(DENIED_FILE, keep + [nodekey])
    return {"ok": True}


def _apps_only(rules, ips):
    """True when the access rules let these addresses in, to the three apps
    and nothing else. That is a device of someone the box is shared with: the
    owner's own devices reach every port. Fails closed."""
    apps = {port for port, _t in APPS.values()}
    try:
        ips = [ipaddress.ip_address(ip) for ip in ips]
        allowed = set()
        for rule in rules or []:
            sources = [ipaddress.ip_network(src, strict=False) for src in rule["SrcIPs"]]
            hit = [ip for ip in ips if any(ip in net for net in sources)]
            if not hit:
                continue
            for dst in rule["DstPorts"]:
                if dst["Ports"]["First"] != dst["Ports"]["Last"] or dst["Ports"]["First"] not in apps:
                    return False
            allowed.update(hit)
    except (ValueError, KeyError, TypeError):
        return False
    return bool(ips) and allowed == set(ips)


def approve_shared():
    """Approve the waiting devices of people the box is shared with. They
    accepted the owner's invitation, so a new phone of theirs needs no second
    approval. The owner's own new devices, which reach everything, still wait.
    Returns how many were approved."""
    lock = _json(["lock", "status", "--json"]) or {}
    denied = _load(DENIED_FILE)
    waiting = [p for p in lock.get("FilteredPeers") or []
               if lock.get("NodeKeySigned") and p.get("NodeKey") not in denied]
    if not waiting:
        return 0
    rules = (_json(["debug", "netmap"], timeout=30) or {}).get("PacketFilterRules")
    return sum("ok" in lock_sign(p.get("NodeKey")) for p in waiting
               if _apps_only(rules, p.get("TailscaleIPs") or []))


def watch_shared():
    """approve_shared() every 15 seconds, in one of the dashboard's workers."""
    with open("/tmp/homebrain-mesh-approve.lock", "w") as lock:
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if count := approve_shared():
                    logging.info("private network: approved %d shared device(s)", count)
            except BlockingIOError:
                pass  # another worker does it
            except Exception as e:
                logging.warning("private network: could not approve shared devices: %s", e)
            time.sleep(15)


def disconnect():
    """Unpublish everything and sign the box out. Idempotent."""
    run(["serve", "reset"])
    rc, out = run(["logout"], timeout=30)
    if rc not in (0, 127) and "not logged in" not in (out or "").lower() \
            and "logged out" not in (out or "").lower():
        return {"error": ((out or "").strip().splitlines() or ["failed"])[-1][:200]}
    # They share the device that just left the network.
    if os.path.exists(INVITES_FILE):
        os.remove(INVITES_FILE)
    return {"ok": True}


def health(st=None):
    """(ok, summary) for a box that has remote access configured."""
    st = st or status()
    if st["state"] != "running":
        return False, "The private network is not connected."
    if st["lock"]["enabled"] and not st["lock"]["signed"]:
        return False, "This box is locked out of the private network and needs signing."
    missing = [name for name, (port, _t) in APPS.items()
               if port not in st["published"]]
    if DASHBOARD[0] not in st["published"]:
        missing.append("dashboard")
    if missing:
        return False, "Not published: " + ", ".join(missing) + "."
    return True, "Connected and published."
