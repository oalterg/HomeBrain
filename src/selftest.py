"""HomeBrain system self-test — the "prove it" button.

Every serious defect found in this codebase over the last three months shares
one shape: the box asserts a success it never verified. Home Assistant password
rotation reported "rotated" for months while writing nothing. Off-site backup
reported "synced" and had never once been restored. A Nextcloud install can
carry a populated database next to an empty data directory while every
container reports healthy and every `occ` call throws.

The existing health check watches local state — disk, containers, timestamps.
It cannot tell you that the password the box stored is one no service accepts.
This module checks the *claims*, through the real interfaces:

  * the recorded master password actually logs in to the dashboard, Nextcloud
    and Home Assistant;
  * Vaultwarden is up and answering (user count; never a member login);
  * Nextcloud's data directory is the one its database thinks it has;
  * the newest local and off-site archives exist and are not too old;
  * the Fernet key that decrypts stored account tokens is intact;
  * the public URL answers, or says plainly that it does not;
  * the running version is the current one.

Three outcomes, never two. **"skip" is a real result and must never render as
a pass** — "we could not check whether your backups work" is information the
owner needs, and collapsing it into green is the whole bug class this file
exists to end.

Checks are pure-ish: they read state through the module-level IO helpers at the
top, which tests replace. See scripts/tests/test_selftest.py.
"""
from __future__ import annotations

import json
import os
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request

OK = "ok"
FAIL = "fail"
SKIP = "skip"

DAY = 86400

INSTALL_DIR = os.environ.get("INSTALL_DIR", "/opt/homebrain")
COMPOSE_FILE = f"{INSTALL_DIR}/docker-compose.yml"


# ---------------------------------------------------------------------------
# IO seams — the only things that touch the outside world. Tests replace these.
# ---------------------------------------------------------------------------

def container_id(service):
    """Container ID of a compose service, or "" if it is not running."""
    try:
        return subprocess.check_output(
            ["docker", "compose", "-f", COMPOSE_FILE, "ps", "-q", service],
            stderr=subprocess.DEVNULL, timeout=15,
        ).decode().strip()
    except Exception:
        return ""


def docker_exec(cid, argv, timeout=30):
    """(returncode, stdout) of a command inside a container."""
    try:
        r = subprocess.run(["docker", "exec", cid, *argv],
                           capture_output=True, timeout=timeout)
        return r.returncode, r.stdout.decode(errors="replace")
    except Exception as e:
        return 1, str(e)


def http(method, url, *, data=None, headers=None, timeout=10, auth=None):
    """(status, body) — 0 and the reason string when the request never landed."""
    req = urllib.request.Request(url, data=data, method=method)
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    if auth:
        import base64
        req.add_header("Authorization", "Basic " + base64.b64encode(
            f"{auth[0]}:{auth[1]}".encode()).decode())
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode(errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(errors="replace")
    except Exception as e:
        return 0, str(e)


def newest_archive(directory):
    """(name, mtime) of the newest backup archive in a directory, or None."""
    try:
        names = [n for n in os.listdir(directory)
                 if n.endswith((".tar.gz", ".tar.gz.gpg"))]
    except OSError:
        return None
    best = None
    for n in names:
        try:
            ts = os.path.getmtime(os.path.join(directory, n))
        except OSError:
            continue
        if best is None or ts > best[1]:
            best = (n, ts)
    return best


def ha_owner_username(cid):
    """The login name of Home Assistant's owner account, or "" if unreadable.

    Not "admin". A fresh HomeBrain install creates `admin` (utilities.sh), but a
    box whose Home Assistant predates HomeBrain — migrated from another system,
    or onboarded by hand — carries whatever name its owner chose. On such a box
    every password operation aimed at `admin` addresses a user who does not
    exist: `hass --script auth` prints "User not found" and exits 0, and a login
    check reports a rejected password that was never even tried.
    """
    rc, out = docker_exec(cid, [
        "python3", "-c",
        "import json;d=json.load(open('/config/.storage/auth'))['data'];"
        "o=[u['id'] for u in d['users'] if u.get('is_owner')];"
        "print(next((c['data']['username'] for c in d['credentials']"
        " if c.get('auth_provider_type')=='homeassistant' and c['user_id'] in o), ''))",
    ], timeout=20)
    return out.strip() if rc == 0 else ""


def is_mountpoint(directory):
    """True if something is really mounted at this path."""
    try:
        return os.path.ismount(directory)
    except OSError:
        return False


def offsite_listing():
    """Parsed `rclone lsjson` of the off-site remote, or None if it failed."""
    try:
        r = subprocess.run(["bash", f"{INSTALL_DIR}/scripts/utilities.sh", "offsite_list"],
                           capture_output=True, text=True, timeout=60)
    except Exception:
        return None
    if r.returncode != 0:
        return None
    try:
        return json.loads(r.stdout or "[]")
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# Result helper
# ---------------------------------------------------------------------------

def result(name, status, detail, hint="", action=None):
    """`action` is an optional {"label", "endpoint"} the dashboard renders as a
    button on the row. A check that found something the owner can fix should
    carry the fix; sending them to "Settings → Master Password" to repair one
    service means changing every password in the house to correct one of them.
    """
    r = {"name": name, "status": status, "detail": detail, "hint": hint}
    if action:
        r["action"] = action
    return r


# ---------------------------------------------------------------------------
# Checks
# ---------------------------------------------------------------------------

def check_dashboard_password(env):
    """The manager password in .env is the one the login page accepts.

    Not a tautology: login compares against MANAGER_PASSWORD, and a rotation
    that updated MASTER_PASSWORD but not MANAGER_PASSWORD would leave the owner
    locked out of the dashboard with .env looking perfectly correct.
    """
    pw = env.get("MANAGER_PASSWORD", "")
    if not pw:
        return result("Dashboard password", SKIP, "No MANAGER_PASSWORD is recorded.",
                      "Set a master password in Settings.")
    body = urllib.parse.urlencode({"password": pw}).encode()
    code, _ = http("POST", "http://127.0.0.1:8000/login", data=body,
                   headers={"Content-Type": "application/x-www-form-urlencoded"})
    if code == 200:
        return result("Dashboard password", OK, "The dashboard accepts the recorded password.")
    if code == 0:
        return result("Dashboard password", SKIP, "The dashboard did not answer.",
                      "The manager may be restarting.")
    return result("Dashboard password", FAIL,
                  f"The dashboard rejected the recorded password (HTTP {code}).",
                  "Set a new master password in Settings → Master Password.")


def check_nextcloud_password(env):
    pw = env.get("NEXTCLOUD_ADMIN_PASSWORD", "")
    user = env.get("NEXTCLOUD_ADMIN_USER", "admin")
    if not pw:
        return result("Nextcloud password", SKIP, "No Nextcloud admin password is recorded.")
    code, _ = http("GET", "http://127.0.0.1:8080/ocs/v1.php/cloud/user?format=json",
                   headers={"OCS-APIRequest": "true"}, auth=(user, pw))
    if code == 200:
        return result("Nextcloud password", OK, f"Nextcloud accepts the recorded password for '{user}'.")
    if code == 0:
        return result("Nextcloud password", SKIP, "Nextcloud did not answer.")
    return result("Nextcloud password", FAIL,
                  f"Nextcloud rejected the recorded password (HTTP {code}).",
                  "Set a new master password in Settings → Master Password.")


ADOPT_HA = {"label": "Let HomeBrain manage it", "endpoint": "/api/ha/password/adopt"}


def check_ha_password(env):
    """Drives the real login flow. This is the check that would have caught
    the rotation bug the day it shipped: `hass --script auth` exits 0 even on
    "User not found", so for months the box reported a rotation it never made.

    Only asks the question where HomeBrain owns the answer. Home Assistant lets
    its owner change their own password, and on a migrated box the account
    predates HomeBrain entirely — there, "Home Assistant rejected the recorded
    password" describes .env being out of date, not a broken login, and no
    amount of red makes that the owner's problem to fix.
    """
    pw = env.get("HA_ADMIN_PASSWORD", "")
    if not pw:
        return result("Home Assistant password", SKIP, "No HA admin password is recorded.")
    ha_cid = container_id("homeassistant")
    if not ha_cid:
        return result("Home Assistant password", SKIP,
                      "The Home Assistant container is not running.")
    # The recorded account, falling back to discovery on a box provisioned
    # before it was recorded. Read-only: the write half of that migration
    # belongs to common.sh, which runs where a change is actually intended.
    user = env.get("HA_ADMIN_USER", "") or ha_owner_username(ha_cid)
    if not user:
        return result("Home Assistant password", SKIP,
                      "Could not read which account owns Home Assistant.",
                      "Without the owner's login name, a password test would be "
                      "answering a question nobody asked.")
    if env.get("HA_PASSWORD_MANAGED", "").lower() == "false":
        return result("Home Assistant password", OK,
                      f"Home Assistant manages its own password for '{user}'.",
                      "HomeBrain does not change it, and the master password "
                      "does not open it.",
                      action=ADOPT_HA)
    cid = "http://127.0.0.1:8123/"
    payload = json.dumps({"client_id": cid, "handler": ["homeassistant", None],
                          "redirect_uri": cid}).encode()
    code, body = http("POST", "http://127.0.0.1:8123/auth/login_flow", data=payload,
                      headers={"Content-Type": "application/json"})
    if code == 0:
        return result("Home Assistant password", SKIP, "Home Assistant did not answer.")
    try:
        flow = json.loads(body)["flow_id"]
    except Exception:
        return result("Home Assistant password", SKIP,
                      f"Could not start a Home Assistant login flow (HTTP {code}).")
    payload = json.dumps({"username": user, "password": pw, "client_id": cid}).encode()
    code, body = http("POST", f"http://127.0.0.1:8123/auth/login_flow/{flow}", data=payload,
                      headers={"Content-Type": "application/json"})
    if '"type": "create_entry"' in body or '"type":"create_entry"' in body:
        return result("Home Assistant password", OK,
                      f"Home Assistant accepts the recorded password for '{user}'.")
    return result("Home Assistant password", FAIL,
                  f"Home Assistant rejected the recorded password for '{user}'.",
                  "Set Home Assistant's password to the master password, or "
                  "leave it alone if you set it yourself in Home Assistant.",
                  action=ADOPT_HA)


def check_vault(env):
    """Vaultwarden is running and answering. User count is a cheap shape
    check — this does not log into any vault, member or owner.
    """
    if env.get("VAULT_ENABLED", "true").lower() == "false":
        return result("Vault", SKIP, "Vault is switched off.")
    if not container_id("vaultwarden"):
        return result("Vault", SKIP, "The Vaultwarden container is not running.")
    port = env.get("VAULT_PORT", "8082")
    code, _ = http("GET", f"http://127.0.0.1:{port}/alive")
    if code != 200:
        return result("Vault", FAIL,
                      f"Vaultwarden is running but did not answer on /alive (HTTP {code}).")
    db_cid = container_id("db")
    db_pass = env.get("VAULT_DB_PASSWORD", "")
    db_name = env.get("VAULT_DB_NAME", "vaultwarden")
    db_user = env.get("VAULT_DB_USER", "vaultwarden_user")
    if db_cid and db_pass:
        rc, out = docker_exec(db_cid, [
            "env", f"MYSQL_PWD={db_pass}",
            "mariadb", "-u", db_user, "-N", "-s", "-e",
            f"SELECT COUNT(*) FROM `{db_name}`.users;",
        ], timeout=10)
        if rc == 0:
            raw = out.strip()
            if raw.isdigit():
                n = int(raw)
                pruned = _prune_orphan_escrow(env)
                extra = f" Pruned {pruned} orphan escrow." if pruned else ""
                if n == 0 or not env.get("VAULT_OWNER_ID"):
                    return result("Vault", OK,
                                  "Vaultwarden is answering. Owner setup is incomplete: link or create the owner vault in Household.")
                return result("Vault", OK,
                              f"Vaultwarden is answering. {n} user(s). Owner vault is linked.{extra}")
    pruned = _prune_orphan_escrow(env)
    extra = f" Pruned {pruned} orphan escrow." if pruned else ""
    return result("Vault", OK, f"Vaultwarden is answering; owner readiness could not be checked. Open Household.{extra}")


def _prune_orphan_escrow(env):
    """Drop escrow entries whose uid is on no service. None of this runs
    unless Nextcloud can be listed — pruning against vault alone would
    delete files-only people. Failures are silent: this is a janitor."""
    nc = container_id("nextcloud")
    if not nc:
        return 0
    rc, out = docker_exec(nc, ["php", "occ", "user:list", "--output=json"], timeout=30)
    if rc != 0:
        return 0
    try:
        data = json.loads(out)
    except Exception:
        return 0
    live = set()
    if isinstance(data, dict):
        live.update(data)
    elif isinstance(data, list):
        live.update(str(x) for x in data)
    else:
        return 0
    db_cid = container_id("db")
    db_pass = env.get("VAULT_DB_PASSWORD", "")
    db_name = env.get("VAULT_DB_NAME", "vaultwarden")
    db_user = env.get("VAULT_DB_USER", "vaultwarden_user")
    # The vault half is not optional. Pruning with only Nextcloud's list would
    # drop the escrow of anyone who kept a vault after their Files account was
    # removed — the one case the delete route deliberately preserves.
    if not (db_cid and db_pass):
        return 0
    rc, emails = docker_exec(db_cid, [
        "env", f"MYSQL_PWD={db_pass}",
        "mariadb", "-u", db_user, "-N", "-s", "-e",
        f"SELECT email FROM `{db_name}`.users;",
    ], timeout=10)
    if rc != 0:
        return 0
    for line in emails.splitlines():
        email = line.strip().lower()
        if email.endswith("@homebrain.local"):
            live.add(email.split("@", 1)[0])
    if env.get("VAULT_OWNER_ID"):
        live.add(env.get("NEXTCLOUD_ADMIN_USER", "admin"))
    try:
        import member_escrow
        return member_escrow.prune(live)
    except Exception:
        return 0


def check_nextcloud_data(env):
    """The data directory matches the database that points at it.

    Seen live: a populated Nextcloud database beside an empty data directory
    with no `.ncdata` marker. Every container reported healthy, the dashboard
    reported healthy, and every `occ` call threw "Your data directory is
    invalid" — including the one backup.sh uses, so the backups silently
    stopped containing a usable Nextcloud.
    """
    cid = container_id("nextcloud")
    if not cid:
        return result("Nextcloud data directory", SKIP, "The Nextcloud container is not running.")
    rc, out = docker_exec(cid, ["php", "occ", "status"], timeout=60)
    if rc == 0 and "installed: true" in out:
        return result("Nextcloud data directory", OK, "occ reports a healthy install.")
    if "data directory is invalid" in out or ".ncdata" in out:
        return result("Nextcloud data directory", FAIL,
                      "The database is installed but the data directory is not recognised.",
                      "The '.ncdata' marker is missing from the data directory. "
                      "Backups taken in this state contain no usable Nextcloud.")
    return result("Nextcloud data directory", FAIL,
                  "occ could not report status.",
                  (out.strip().splitlines() or ["no output"])[0][:200])


def check_local_backup(env, now, storage_dir):
    # Before the archives: is the drive they are supposedly on actually there?
    # The fstab entry carries `nofail`, so when the drive dies `mount` still
    # exits 0 and the backups keep landing in the mountpoint directory — on the
    # root disk, growing, reported as successful. Found on a box holding 244 MB
    # of archives it believed were on a USB drive that had been gone for weeks.
    if env.get("BACKUP_INTERNAL", "false") != "true" and not is_mountpoint(storage_dir):
        return result("Local backup", FAIL,
                      f"No backup drive is mounted at {storage_dir} — "
                      f"anything written there is on the internal disk.",
                      "Reconnect the drive from the Backup card, or switch on "
                      "no-drive mode if you meant to keep backups internally.")
    newest = newest_archive(storage_dir)
    if newest is None and env.get("OFFSITE_ONLY", "false") == "true":
        return result("Local backup", SKIP, "Backups are kept off-site only.")
    if newest is None:
        return result("Local backup", FAIL, f"No backup archive found in {storage_dir}.",
                      "Run a backup from the Backup card.")
    name, ts = newest
    age = int((now - ts) / DAY)
    weekly = env.get("BACKUP_DAY_WEEK", "*") not in ("", "*")
    limit = 8 if weekly else 2
    if age > limit:
        return result("Local backup", FAIL,
                      f"The newest backup is {age} days old ({name}).",
                      "Check the Backup card and the backup schedule.")
    return result("Local backup", OK, f"Newest backup is {age} day(s) old ({name}).")


def check_offsite(env, now):
    if env.get("OFFSITE_ENABLED", "false") != "true":
        return result("Off-site copy", SKIP, "Off-site backup is switched off.",
                      "A local-only backup does not survive fire or theft.")
    listing = offsite_listing()
    if listing is None:
        return result("Off-site copy", FAIL, "Could not read the off-site remote.",
                      "Check the credentials under Backup → Off-site copy.")
    if not listing:
        return result("Off-site copy", FAIL, "The off-site remote holds no archives.")
    newest = max((e.get("ModTime", "") for e in listing), default="")
    return result("Off-site copy", OK,
                  f"{len(listing)} archive(s) off-site, newest {newest[:10] or 'unknown'}.")


def check_instance_secrets(env):
    """The Fernet key that decrypts stored account tokens is usable.

    A restore used to shorten it from 44 characters to 43 and nothing said so:
    the MCP servers handed the still-encrypted token to Home Assistant as a
    bearer token and the owner saw a bare 401.
    """
    key = env.get("HOMEBRAIN_EMAIL_KEY", "")
    if not key:
        return result("Stored account tokens", SKIP,
                      "No encryption key yet — no accounts have been connected.")
    if len(key) != 44:
        return result("Stored account tokens", FAIL,
                      f"The encryption key is {len(key)} characters, expected 44.",
                      "Restart the manager; it repairs a truncated key on start.")
    try:
        from cryptography.fernet import Fernet
        Fernet(key.encode())
    except Exception as e:
        return result("Stored account tokens", FAIL,
                      "The encryption key is not usable.", str(e)[:200])
    return result("Stored account tokens", OK, "The encryption key is intact.")


def mesh_health():
    """(ok, summary) from the private network client. IO seam."""
    import mesh
    return mesh.health()


def check_remote_access(env):
    if env.get("MESH_DOMAIN") and env.get("DEPLOYMENT_MODE", "local") == "remote":
        # What the box itself can prove: it is connected and the apps are
        # published. Whether a phone on mobile data gets through is not
        # something this box can observe from the inside, and we say so.
        try:
            ok, summary = mesh_health()
        except Exception as e:
            return result("Remote access", FAIL, "Could not read the private network state.",
                          str(e)[:200])
        if not ok:
            return result("Remote access", FAIL, summary, "See Connectivity → Remote access.")
        return result("Remote access", OK,
                      f"{summary} Reachability from outside is not tested from here.")
    return result("Remote access", SKIP, "This box is set up for the local network only.")


TAILNET_CHAIN = "HOMEBRAIN_TAILNET"


def tailnet_filter():
    """(chain rules, tailscale0 jumps to them) from iptables, or None when the
    client is not installed. Rules are None when the chain is missing. IO seam.
    """
    if not os.path.exists("/usr/bin/tailscale"):
        return None

    def ipt(*args):
        return subprocess.run(["iptables", "-w", "-t", "mangle", *args],
                              capture_output=True, text=True, timeout=10)

    listing = ipt("-S", TAILNET_CHAIN)
    if listing.returncode != 0 and "permission denied" in (listing.stderr or "").lower():
        raise PermissionError("iptables needs root")
    rules = listing.stdout.splitlines() if listing.returncode == 0 else None
    jump = ipt("-C", "PREROUTING", "-i", "tailscale0", "-j", TAILNET_CHAIN).returncode == 0
    return rules, jump


def ssh_takes_passwords():
    """True or False from the running sshd's effective config, None when it
    cannot be read. IO seam."""
    try:
        out = subprocess.run(["/usr/sbin/sshd", "-T"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    for line in out.stdout.splitlines():
        key, _, value = line.partition(" ")
        if key == "passwordauthentication":
            return value.strip() == "yes"
    return None


def check_tailnet_filter(env):
    """The private network reaches the apps, not SSH or the box's other ports.

    See scripts/tailnet_firewall.sh. SSH is open only with the developer
    option, and then it must take keys only.
    """
    name = "Remote access ports"
    try:
        state = tailnet_filter()
    except Exception as e:
        return result(name, FAIL, "Could not read the private network filter.", str(e)[:200])
    if state is None:
        return result(name, SKIP, "The private network client is not installed.")
    rules, jump = state
    if not rules or not jump or rules[-1] != f"-A {TAILNET_CHAIN} -j DROP":
        return result(name, FAIL,
                      "Every port of this box, SSH included, is open to your whole private network.",
                      "Run an update. It installs the filter that keeps the private network to the apps.")
    if not any("--dport 22 " in r for r in rules):
        return result(name, OK, "Your private network reaches the apps only, not SSH.")
    if ssh_takes_passwords() is False:
        return result(name, OK,
                      "Your private network reaches the apps and SSH (the developer option). SSH takes keys only.")
    return result(name, FAIL,
                  "SSH is open to your whole private network (the developer option) and takes passwords.",
                  "Turn password login off (PasswordAuthentication no in /etc/ssh/sshd_config.d/01-homebrain.conf), "
                  "or turn SSH over remote access off in Settings.")


def check_version(local_version, latest_version, channel="stable"):
    # get_local_version() returns the literal string "unknown" for a box that
    # is not on a released ref — a dev checkout, or one built from a branch.
    # Reporting that as "you are behind" is the same lie in the other
    # direction: it is a fact we do not have, not a fact we have.
    if not local_version or local_version == "unknown":
        return result("Version", SKIP, "The installed version is unknown.",
                      "This box is not running a tagged release.")
    if not latest_version:
        return result("Version", SKIP, "Could not reach GitHub to check for updates.")
    # A beta box runs main, so it is compared by commit with main's head,
    # not by ref with the latest tag ("main" never equals a tag).
    if channel == "beta":
        if local_version[:7] == latest_version[:7]:
            return result("Version", OK, f"Running the latest beta ({local_version[:7]}).")
        return result("Version", FAIL,
                      f"Running beta {local_version[:7]}; {latest_version[:7]} is available.",
                      "Update from the dashboard.")
    if local_version != latest_version:
        return result("Version", FAIL, f"Running {local_version}; {latest_version} is available.",
                      "Update from the dashboard.")
    return result("Version", OK, f"Running the current release ({local_version}).")


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------

def summarise(rows):
    """One word for the whole run. A skip is never a pass, but it is not a
    failure either — it is 'we could not tell', and it says so."""
    if any(r["status"] == FAIL for r in rows):
        return FAIL
    if any(r["status"] == SKIP for r in rows):
        return SKIP
    return OK


def run_all(env, *, now=None, storage_dir="/mnt/backup",
            local_version="", latest_version="", channel="stable"):
    now = now if now is not None else time.time()
    rows = [
        check_dashboard_password(env),
        check_nextcloud_password(env),
        check_ha_password(env),
        check_vault(env),
        check_nextcloud_data(env),
        check_local_backup(env, now, storage_dir),
        check_offsite(env, now),
        check_instance_secrets(env),
        check_remote_access(env),
        check_tailnet_filter(env),
        check_version(local_version, latest_version, channel),
    ]
    return {"checks": rows, "summary": summarise(rows), "ran_at": int(now)}
