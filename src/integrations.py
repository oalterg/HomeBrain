"""HomeBrain × OpenClaw integrations module.

Owns the dashboard side of every integration (Home Assistant, Nextcloud,
Vault, Email, Self):

  * Provisions per-integration credentials (HA LLAT, NC app password,
    Vault session token, Email account creds, Self bearer token) — all
    derived from MASTER_PASSWORD or scoped tokens generated against the
    upstream service.
  * Wires the corresponding MCP server into ~/.openclaw/openclaw.json
    via `openclaw config set mcp.servers.<name>` (see _openclaw_mcp_set). The reconciler is the only
    code that writes that file; manual edits are detected and warned but
    not silently overwritten.
  * Exposes `/api/integrations/<name>/<verb>` endpoints for the dashboard
    Connections card (status, connect, disconnect, test, logs).
  * Provides authenticated bearer-token endpoints under
    `/api/integrations/self/*` for the mcp-homebrain self-tool.

See INTEGRATIONS_PLAN.md for the full design and rationale.
"""
from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import imaplib
import json
import logging
import os
import pwd
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
from email.utils import parseaddr
from typing import Any

import requests
from flask import jsonify, request, session

import activation
import household
import household_agents
import locks
import names
import recovery

# ---------------------------------------------------------------------------
# Constants — single source of truth for paths used by the MCP servers too.
# ---------------------------------------------------------------------------

INSTALL_DIR = os.environ.get("INSTALL_DIR", "/opt/homebrain")
HOMEBRAIN_HOME = os.environ.get("HOMEBRAIN_HOME", "/home/homebrain")
OPENCLAW_DIR = os.path.join(HOMEBRAIN_HOME, ".openclaw")
LOG_DIR = "/var/log/homebrain"

# Legacy single-account files — kept for migration; new accounts live in
# the *_ACCOUNTS_FILE companions below as JSON arrays.
HA_TOKEN_FILE = os.path.join(OPENCLAW_DIR, "ha.token")
NC_TOKEN_FILE = os.path.join(OPENCLAW_DIR, "nextcloud.token")
HA_ACCOUNTS_FILE = os.path.join(OPENCLAW_DIR, "ha_accounts.json")
NC_ACCOUNTS_FILE = os.path.join(OPENCLAW_DIR, "nc_accounts.json")
EMAIL_ACCOUNTS_FILE = os.path.join(OPENCLAW_DIR, "email_accounts.json")
EMAIL_CHANNEL_FILE = os.path.join(OPENCLAW_DIR, "email_channel.json")
EMAIL_SIGNUP_FILE = os.path.join(OPENCLAW_DIR, "email_signup.json")
SELF_TOKEN_FILE = os.path.join(OPENCLAW_DIR, "homebrain.token")

PYTHON_BIN = "/usr/bin/python3"
SCRIPTS_DIR = os.path.join(INSTALL_DIR, "scripts")

# Names used in `openclaw mcp set <name>`. Keep stable — changing breaks
# OpenClaw's existing tool registrations.
MCP_NAMES = {
    "homeassistant": "homebrain-homeassistant",
    "nextcloud":     "homebrain-nextcloud",
    "vault":         "homebrain-vault",
    "email":         "homebrain-email",
    "self":          "homebrain-self",
    "browser":       "homebrain-browser",
}

# Order matters for the dashboard card.
INTEGRATION_ORDER = ["self", "homeassistant", "nextcloud", "vault", "email"]

# Channels that HomeBrain can link via the dashboard (separate from MCP
# integrations — channels are messaging bridges, not tool servers). Telegram
# is the only OpenClaw channel (ships in core, no plugin). Email prompting is
# HomeBrain-owned (`email_channel.json`); do not put "email" on this list or
# call `_write_openclaw_channel("email", …)` / `_channel_status("email")`.
CHANNEL_ORDER = ["telegram"]
TELEGRAM_API_BASE = "https://api.telegram.org/bot"


# ---------------------------------------------------------------------------
# Helpers — env, files, derivation
# ---------------------------------------------------------------------------

def _ensure_dir(path: str, mode: int = 0o700) -> None:
    os.makedirs(path, exist_ok=True)
    try:
        import pwd
        uid = pwd.getpwnam("homebrain").pw_uid
        os.chown(path, uid, uid)
        os.chmod(path, mode)
    except Exception:
        pass


def _write_secret(path: str, content: str) -> None:
    """Atomic-ish 0600 write owned by homebrain."""
    _ensure_dir(os.path.dirname(path))
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, content.encode())
    finally:
        os.close(fd)
    try:
        import pwd
        uid = pwd.getpwnam("homebrain").pw_uid
        os.chown(path, uid, uid)
    except Exception:
        pass


def _read_secret(path: str) -> str:
    try:
        return open(path).read().strip()
    except OSError:
        return ""


def _read_env() -> dict:
    env_file = os.path.join(INSTALL_DIR, ".env")
    out: dict[str, str] = {}
    try:
        with open(env_file) as f:
            for line in f:
                line = line.strip()
                if "=" in line and not line.startswith("#"):
                    k, v = line.split("=", 1)
                    out[k] = v.strip("'\"")
    except OSError:
        pass
    return out


def _master_password() -> str:
    return _read_env().get("MASTER_PASSWORD", "")


def _self_token() -> str:
    """Derive a stable bearer token for the self-MCP from MASTER_PASSWORD.
    Same pattern as the Vault admin token: HMAC the master password with a
    per-install nonce. The plain token is never written to .env; it is
    written to ~/.openclaw/homebrain.token (mode 0600) by ensure_self_token()."""
    mp = _master_password()
    nonce = _read_env().get("HOMEBRAIN_SELF_NONCE", "")
    if not mp or not nonce:
        return ""
    return hmac.new(nonce.encode(), mp.encode(), hashlib.sha256).hexdigest()


def _ensure_self_nonce() -> None:
    """Create HOMEBRAIN_SELF_NONCE in .env if missing. Idempotent."""
    env = _read_env()
    if env.get("HOMEBRAIN_SELF_NONCE"):
        return
    nonce = secrets.token_hex(16)
    env_file = os.path.join(INSTALL_DIR, ".env")
    # Never create .env here. On a box that has not been set up (first boot,
    # or just factory-reset) the append below made a one-line file, and the
    # wizard then skipped seeding it from .env.template because it "existed" —
    # no MYSQL_DATABASE, no MYSQL_USER, and a Nextcloud that never installs.
    if not os.path.exists(env_file):
        return
    try:
        with open(env_file, "a") as f:
            f.write(f"\nHOMEBRAIN_SELF_NONCE={nonce}\n")
    except OSError:
        pass


def _ensure_self_token() -> str:
    """Make sure ~/.openclaw/homebrain.token exists and matches the derivation."""
    _ensure_self_nonce()
    tok = _self_token()
    if not tok:
        return ""
    on_disk = _read_secret(SELF_TOKEN_FILE)
    if on_disk != tok:
        _write_secret(SELF_TOKEN_FILE, tok)
    return tok


def _repad_env_key(name: str, padded: str) -> None:
    """Repair a base64 key in .env that lost its padding.

    Restores made before 2026-08 split .env lines on every '=' instead of the
    first, eating the trailing '=' a Fernet key always carries. Reading the
    padded form is enough to make decryption work again, but backup.sh copies
    the raw .env value into the archive's instance_secrets.env — so leaving
    the truncated value on disk would hand the corruption to every future
    restore. Rewrite every occurrence (the key legitimately appears twice on
    some boxes, and _read_env takes the last one).
    """
    env_file = os.path.join(INSTALL_DIR, ".env")
    try:
        with open(env_file) as f:
            lines = f.readlines()
        fixed = [f"{name}={padded}\n" if ln.startswith(f"{name}=") else ln for ln in lines]
        if fixed == lines:
            return
        with open(env_file, "w") as f:
            f.writelines(fixed)
        os.chmod(env_file, 0o600)
        logging.warning("Repaired truncated %s in .env (base64 padding lost by an older restore).", name)
    except OSError:
        pass


def _email_fernet_key() -> str:
    """Derive a Fernet-format key from MASTER_PASSWORD. Stored on disk so
    the dashboard and the email MCP both reach the same value across
    restarts even if MASTER_PASSWORD is later rotated (rotation requires
    re-entering account passwords; that is by design)."""
    env = _read_env()
    existing = env.get("HOMEBRAIN_EMAIL_KEY")
    if existing:
        padded = existing + "=" * (-len(existing) % 4)
        if padded != existing:
            _repad_env_key("HOMEBRAIN_EMAIL_KEY", padded)
        return padded
    # Use PBKDF2 to derive a 32-byte key, then base64 url-safe per Fernet.
    mp = _master_password()
    if not mp:
        return ""
    salt = b"homebrain-email-fernet-v1"
    raw = hashlib.pbkdf2_hmac("sha256", mp.encode(), salt, 200_000, dklen=32)
    key = base64.urlsafe_b64encode(raw).decode()
    # Persist so future MASTER_PASSWORD reads don't recompute (and so the
    # value survives a master-password rotation if the operator chooses
    # not to also rotate stored email account passwords).
    env_file = os.path.join(INSTALL_DIR, ".env")
    try:
        with open(env_file, "a") as f:
            f.write(f"\nHOMEBRAIN_EMAIL_KEY={key}\n")
    except OSError:
        pass
    return key


def _encrypt_secret(plain: str) -> str:
    key = _email_fernet_key()
    if not key:
        return plain  # fallback — dev only
    try:
        from cryptography.fernet import Fernet  # type: ignore
        return Fernet(key.encode()).encrypt(plain.encode()).decode()
    except Exception:
        return plain


# ---------------------------------------------------------------------------
# OpenClaw MCP wiring
# ---------------------------------------------------------------------------

def _has_openclaw() -> bool:
    return shutil.which("openclaw") is not None


# Wiring state lives in ~/.openclaw/openclaw.json under .mcp.servers — a
# plain key/value map of name → server-spec. The integrations status
# endpoint only needs to know which names are present, so we read the
# JSON directly instead of shelling out to `openclaw mcp show`.
#
# Why this matters: shelling to the CLI for a read every 15 s (×5
# integrations per /api/integrations/status request) was:
#   - 15-25 s per CLI invocation in practice (gets slower under load)
#   - leaking 6+ orphaned Node child processes per call (the CLI spawns
#     each MCP server to enumerate tools, and those children detach)
#   - the direct cause of two OOM cascades on .58 today
# A file read is sub-millisecond and has no side effects.
#
# We *do* still keep `_openclaw_mcp_set` / `_openclaw_mcp_unset`
# shelling out, because those need to invoke the CLI's atomic write
# path (config validation + reconciliation), and they only run on
# explicit user action — not on every status poll.
_OPENCLAW_CONFIG_PATH = os.path.join(OPENCLAW_DIR, "openclaw.json")


def _live_openclaw_dir() -> str | None:
    """The ~/.openclaw that `sudo -u homebrain openclaw` edits, whatever
    HOMEBRAIN_HOME says. None where there is no homebrain user (CI)."""
    try:
        return os.path.join(pwd.getpwnam("homebrain").pw_dir, ".openclaw")
    except KeyError:
        return None


def _openclaw_isolated() -> bool:
    """True when HOMEBRAIN_HOME points away from the agent's real home.

    The reconciler reads the account files from OPENCLAW_DIR, but the CLI
    always edits the homebrain user's own config. An E2E run with
    HOMEBRAIN_HOME on a scratch copy therefore found no accounts and unset
    the LIVE servers: .69 lost Home Assistant, Nextcloud and email on
    2026-11-17 and nothing put them back. With the two homes apart, the
    OpenClaw side is left alone."""
    live = _live_openclaw_dir()
    return live is not None and os.path.realpath(OPENCLAW_DIR) != os.path.realpath(live)


def _redact(text: str, spec: dict | None) -> str:
    """Drop the spec's env values (tokens, Fernet keys) from CLI output that
    may end up in an API response or a log."""
    for v in ((spec or {}).get("env") or {}).values():
        if isinstance(v, str) and len(v) >= 12:
            text = text.replace(v, "***")
    return text


def _openclaw_cli(args: list[str], timeout: int) -> subprocess.CompletedProcess:
    return subprocess.run(["sudo", "-u", "homebrain", "openclaw", *args],
                          capture_output=True, text=True, timeout=timeout)


@contextlib.contextmanager
def _openclaw_config_lock():
    """One writer of openclaw.json at a time among the manager's workers."""
    with open("/tmp/homebrain-openclaw-config.lock", "w") as lock:
        locks.wait_for_lock(lock)
        yield


def _openclaw_config(args: list[str], settled=lambda: False) -> subprocess.CompletedProcess | None:
    """`openclaw config ...`, one at a time, unless `settled` says there is
    nothing left to do. OpenClaw refuses a write when the file has changed since
    it read it, and the manager's workers all connect the tools at boot. The
    agent and the gateway write there too, so a refused write is tried again."""
    with _openclaw_config_lock():
        for wait in (1, 2, 4, None):
            if settled():
                return None
            r = _openclaw_cli(["config", *args], timeout=30)
            if r.returncode == 0 or wait is None or "config changed since last load" not in _cli_tail(r):
                return r
            time.sleep(wait)


def _cli_tail(r: subprocess.CompletedProcess) -> str:
    return ((r.stdout or "") + (r.stderr or "")).strip()[-400:]


def _openclaw_servers() -> dict:
    """The MCP servers in `~/.openclaw/openclaw.json`. Empty if the file is
    missing or unreadable — callers treat that as "nothing wired," which
    matches the dashboard's existing semantics."""
    try:
        with open(_OPENCLAW_CONFIG_PATH) as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}
    servers = data.get("mcp", {}).get("servers", {})
    return servers if isinstance(servers, dict) else {}


def _openclaw_wired_names() -> set[str]:
    return set(_openclaw_servers())


# OpenClaw 2026.10 made `openclaw mcp set|unset` offline-only: with the
# gateway running they refuse ("requires exclusive offline state
# ownership") and change nothing, so every Connections change failed on a
# live box. `config set|unset` hand the write to the running gateway, which
# validates it and hot-reloads the MCP servers; with no gateway they write
# the file directly. The spec goes in a batch file rather than argv, because
# argv carries the integrations key into `ps` and sudo's journal line.
def _openclaw_mcp_set(name: str, spec: dict) -> tuple[bool, str]:
    if _openclaw_isolated():
        return False, "skipped: HOMEBRAIN_HOME is not the agent's home"
    if not _has_openclaw():
        return False, "openclaw CLI not found"
    household_agents.stamp(spec)
    batch = json.dumps([{"path": f"mcp.servers.{name}", "value": spec}])
    fd, path = tempfile.mkstemp(prefix=".mcp-set-", suffix=".json", dir=OPENCLAW_DIR)
    try:
        # The CLI runs as homebrain and must read the file; sudo's stdin
        # pipe stays root's (EACCES on /dev/stdin), hence a file.
        try:
            st = os.stat(OPENCLAW_DIR)
            os.fchown(fd, st.st_uid, st.st_gid)
        except PermissionError:
            pass
        with os.fdopen(fd, "w") as f:
            f.write(batch)
        r = _openclaw_config(["set", "--batch-file", path], lambda: _openclaw_servers().get(name) == spec)
        failed = None if r is None or r.returncode == 0 else _cli_tail(r)
    except (OSError, subprocess.SubprocessError) as e:
        failed = str(e)
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass
    if failed is not None:
        failed = f"openclaw config set failed: {_redact(failed, spec)}"
        logging.warning("%s: %s", name, failed)
        return False, failed
    return True, ""


def _openclaw_mcp_unset(name: str) -> bool:
    if _openclaw_isolated() or not _has_openclaw():
        return False
    try:
        r = _openclaw_config(["unset", f"mcp.servers.{name}"])
    except (OSError, subprocess.SubprocessError) as e:
        logging.warning("openclaw config unset mcp.servers.%s failed: %s", name, e)
        return False
    if r.returncode == 0 or "Config path not found" in _cli_tail(r):
        return True
    logging.warning("openclaw config unset mcp.servers.%s failed: %s", name, _cli_tail(r))
    return False


def _openclaw_daemon_restart() -> None:
    if _openclaw_isolated() or not _has_openclaw():
        return
    try:
        subprocess.run(
            ["sudo", "-u", "homebrain", "openclaw", "daemon", "restart"],
            capture_output=True, timeout=20,
        )
    except Exception:
        pass


# ---------------------------------------------------------------------------
# MCP server specs
# ---------------------------------------------------------------------------

def _mcp_consent_env() -> dict:
    """Return env vars that control MCP consent behavior.

    The HomeBrain MCP consent gate is disabled pending our upstream OpenClaw
    approvals PR. The flag used to live at mcp.approvals.enabled, but stock
    OpenClaw (>=2026.6) strictly validates the mcp section and rejects that
    key, so it is no longer persisted there. Until the upstream feature lands,
    consent is off (its long-standing default)."""
    return {"HOMEBRAIN_MCP_CONSENT": "false"}


def _spec_self() -> dict:
    return {
        "command": PYTHON_BIN,
        "args": [os.path.join(SCRIPTS_DIR, "mcp-homebrain.py")],
        "env": {
            "HOMEBRAIN_BASE_URL": "http://127.0.0.1:8000",
            "HOMEBRAIN_SELF_TOKEN_FILE": SELF_TOKEN_FILE,
            "HOMEBRAIN_AUDIT_DIR": LOG_DIR,
            "HA_ACCOUNTS_FILE": HA_ACCOUNTS_FILE,
            "HOMEBRAIN_INTEGRATIONS_KEY": _email_fernet_key(),
            **_mcp_consent_env(),
        },
    }


def _spec_homeassistant() -> dict | None:
    # The HA MCP now reads a per-account list at runtime, so the spec
    # only points it at the file. Returning None when there are no
    # accounts leaves the integration "configured: false" in the UI.
    _migrate_legacy_ha_token()  # one-shot; cheap if already done
    if not _load_ha_accounts():
        return None
    return {
        "command": PYTHON_BIN,
        "args": [os.path.join(SCRIPTS_DIR, "mcp-homeassistant.py")],
        "env": {
            "HA_ACCOUNTS_FILE": HA_ACCOUNTS_FILE,
            "HOMEBRAIN_INTEGRATIONS_KEY": _email_fernet_key(),
            "HOMEBRAIN_AUDIT_DIR": LOG_DIR,
            **_mcp_consent_env(),
        },
    }


def _of(accounts: list[dict], person: str) -> list[dict]:
    """The accounts of one household member's agent, or of the owner's ("")."""
    return [a for a in accounts if a.get("person", "") == person]


def _spec_nextcloud(person: str = "") -> dict | None:
    _migrate_legacy_nc_token()
    if not _of(_load_nc_accounts(), person):
        return None
    return {
        "command": PYTHON_BIN,
        "args": [os.path.join(SCRIPTS_DIR, "mcp-nextcloud.py")],
        "env": {
            "NC_ACCOUNTS_FILE": NC_ACCOUNTS_FILE,
            "HOMEBRAIN_PERSON": person,
            "HOMEBRAIN_INTEGRATIONS_KEY": _email_fernet_key(),
            "HOMEBRAIN_AUDIT_DIR": LOG_DIR,
            "HOMEBRAIN_OPENCLAW_WORKSPACE": os.path.join(OPENCLAW_DIR, "workspace"),
            # NC MCP writes downloads here so the agent can send them with
            # the message tool's media= parameter. OpenClaw lets every agent
            # send from media/, but only `main` from workspace/.
            "HOMEBRAIN_NC_MEDIA_DIR": os.path.join(OPENCLAW_DIR, "media", "nextcloud"),
            # Telegram inbound files land here (not under the workspace).
            # nc.files_upload reads from this allowlisted root.
            "HOMEBRAIN_OC_MEDIA_INBOUND": os.path.join(OPENCLAW_DIR, "media", "inbound"),
            **_mcp_consent_env(),
        },
    }


def vault_session_file(person: str) -> str:
    """The open session of a member's vault, next to the Bitwarden CLI's data
    for it: the CLI holds one login per folder."""
    return os.path.join(OPENCLAW_DIR, household_agents.server("vault", person), "session")


def forget_vault(person: str) -> None:
    shutil.rmtree(os.path.dirname(vault_session_file(person)), ignore_errors=True)


def _spec_vault(person: str = "") -> dict | None:
    """Reuses the pattern already established by app.py's vault_mcp_wire_up.
    Wired only when an unlocked session file exists OR when the user
    explicitly clicks Connect — the existing endpoint handles unlock.
    A member's server has HomeBrain open their vault when it needs it."""
    session_file = vault_session_file(person) if person else os.path.join(OPENCLAW_DIR, "vault.session")
    env = _read_env()
    public_url = env.get("VAULT_DOMAIN", "") or "http://127.0.0.1:8082"
    return {
        "command": PYTHON_BIN,
        "args": [os.path.join(SCRIPTS_DIR, "mcp-vault.py")],
        "env": {
            "VAULT_URL": public_url,
            "VAULT_SESSION_FILE": session_file,
            # audit() in mcp_common reads HOMEBRAIN_AUDIT_DIR; VAULT_AUDIT_LOG
            # was read by nothing (grep mcp-vault.py: 0 hits) and every other
            # spec already passes the dir form.
            "HOMEBRAIN_AUDIT_DIR": LOG_DIR,
            # vault-homebrain.local is this box's Caddy (`tls internal`);
            # Node rejects the untrusted CA. Loopback via /etc/hosts —
            # a MITM there already implies code execution as root. Same
            # reasoning as _vault_bw() in app.py, which sets it for the
            # dashboard's own bw calls; this spec is the other writer of the
            # vault MCP env and had drifted from it.
            #
            # Its absence was masked on reads: _sync() is best-effort, so a
            # failed sync silently fell through to the stale local cache and
            # only writes (bw edit/create) surfaced the error.
            "NODE_TLS_REJECT_UNAUTHORIZED": "0",
            # Was the one spec that omitted this. mcp_common defaults
            # HOMEBRAIN_MCP_CONSENT to "true" when unset, so vault.reveal
            # returned a requires_confirmation envelope and there is no way to
            # redeem it — the dashboard-confirm path for critical actions is
            # still unbuilt (INTEGRATIONS_PLAN P6), so the user was handed a
            # token they could not approve from Telegram. Every other server
            # got the flag and auto-confirmed.
            **_mcp_consent_env(),
            **({"VAULT_PERSON": person, "BITWARDENCLI_APPDATA_DIR": os.path.dirname(session_file),
                **_manager_env()} if person else {}),
        },
    }


def _manager_env() -> dict:
    """What an MCP server needs to call this manager."""
    return {k: v for k, v in _spec_self()["env"].items()
            if k in ("HOMEBRAIN_BASE_URL", "HOMEBRAIN_SELF_TOKEN_FILE")}


def _spec_email(person: str = "") -> dict | None:
    """A member's agent has this server also without an account: it can then
    only connect one. The owner's agent does that with homebrain.settings."""
    accounts = _load_email_accounts(person)
    if not accounts and not person:
        return None
    env = _read_env()
    send_direct = env.get("HOMEBRAIN_EMAIL_SEND_DIRECT", "false")
    address = normalize_email(env.get("NOTIFY_EMAIL", ""))
    setup = {}
    if person:
        channel = _load_email_channel(person)
        send_direct = "true" if channel["send_direct"] else "false"
        address = (channel["allow_from"] or [""])[0]
        setup = _manager_env()
        # OpenClaw lists a server's tools again only when its config changes.
        setup["HOMEBRAIN_EMAIL_CONNECTED"] = str(bool(accounts)).lower()
    return {
        "command": PYTHON_BIN,
        "args": [os.path.join(SCRIPTS_DIR, "mcp-email.py")],
        "env": {
            "HOMEBRAIN_EMAIL_ACCOUNTS": EMAIL_ACCOUNTS_FILE,
            "HOMEBRAIN_EMAIL_KEY": _email_fernet_key(),
            "HOMEBRAIN_EMAIL_SEND_DIRECT": send_direct,
            "HOMEBRAIN_OWNER_EMAIL": address,
            "HOMEBRAIN_PERSON": person,
            **setup,
            "HOMEBRAIN_AUDIT_DIR": LOG_DIR,
            "HOMEBRAIN_OPENCLAW_WORKSPACE": os.path.join(OPENCLAW_DIR, "workspace"),
            # Email MCP writes attachments here so the agent can send them
            # with the message tool's media= parameter.
            "HOMEBRAIN_EMAIL_MEDIA_DIR": os.path.join(OPENCLAW_DIR, "media", "email"),
            **_mcp_consent_env(),
        },
    }


def _spec_browser(person: str = "") -> dict | None:
    """The agent's web browser, wired while the camofox image is installed
    (scripts/common.sh: ensure_camofox, AI boxes only). Not a Connections card:
    nothing for the owner to configure, so not in INTEGRATION_ORDER either.
    Without its access key the container would take requests from any local
    process, so no key means not wired."""
    key = _read_env().get("CAMOFOX_ACCESS_KEY", "")
    if not key or shutil.which("docker") is None:
        return None
    try:
        installed = subprocess.run(
            ["docker", "image", "inspect", "homebrain-camofox:current"],
            capture_output=True, timeout=15).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return None
    if not installed:
        return None
    return {
        "command": PYTHON_BIN,
        "args": [os.path.join(SCRIPTS_DIR, "mcp-browser.py")],
        "env": {
            "CAMOFOX_URL": "http://127.0.0.1:9377",
            "CAMOFOX_ACCESS_KEY": key,
            # Each person's own cookies and logins.
            "CAMOFOX_USER": household_agents.server("homebrain-agent", person) if person else "homebrain-agent",
            **_manager_env(),
            "HOMEBRAIN_AUDIT_DIR": LOG_DIR,
        },
    }


SPEC_BUILDERS = {
    "self":          _spec_self,
    "homeassistant": _spec_homeassistant,
    "nextcloud":     _spec_nextcloud,
    "vault":         _spec_vault,
    "email":         _spec_email,
    "browser":       _spec_browser,
}


def reconcile_all_mcp() -> dict:
    """Idempotent — push every wired integration's MCP spec into OpenClaw.
    Self is always wired. The rest are wired iff their credentials exist;
    those of the box's own services are created here.

    Called at provision time (from `provision.sh` via app.py) and whenever
    the user clicks "Apply" on the Connections card."""
    _ensure_dir(OPENCLAW_DIR)
    _ensure_self_token()
    connect_own_services(again=True)
    results = {}
    for key in [*INTEGRATION_ORDER, "browser"]:
        spec = SPEC_BUILDERS[key]()
        name = MCP_NAMES[key]
        if spec is None:
            _openclaw_mcp_unset(name)
            results[key] = "not_configured"
            continue
        ok, msg = _openclaw_mcp_set(name, spec)
        results[key] = "wired" if ok else f"failed: {msg}"
    # No gateway restart: `config set|unset` reach the running gateway, which
    # stops the changed MCP server and starts it fresh on next use (measured
    # on OpenClaw 2026.10.33). A restart only cost the owner a dropped chat.
    return results


def _personal_servers(config: dict, user: str) -> None:
    """Give a member's agent the servers that open their own accounts. In the
    same write as the rules that keep the other agents out."""
    servers = config.setdefault("mcp", {}).setdefault("servers", {})
    for key in ("nextcloud", "email", "browser", "vault"):
        name = household_agents.server(MCP_NAMES[key], user)
        if spec := SPEC_BUILDERS[key](user):
            servers[name] = spec
        else:
            servers.pop(name, None)


def reconcile_one(key: str) -> dict:
    """Targeted reconcile for a single integration after an account-list
    mutation. Skips the heavy `openclaw mcp set` when the integration is
    already wired — the MCP server reads the accounts file fresh on each
    tool call, so adding/removing a non-first / non-last account never
    needs a registry change.

    Use this from /api/integrations/<k>/add and /remove instead of
    `reconcile_all_mcp()` — running the full sweep on every account
    mutation can blow past gunicorn's worker timeout (5 × CLI calls @
    1-5 s each).
    """
    _ensure_dir(OPENCLAW_DIR)
    name = MCP_NAMES[key]
    spec = SPEC_BUILDERS[key]()
    wired = name in _openclaw_wired_names()
    if spec is None:
        if wired:
            _openclaw_mcp_unset(name)
            return {key: "unwired"}
        return {key: "not_configured"}
    if not wired:
        ok, msg = _openclaw_mcp_set(name, spec)
        if ok:
            return {key: "wired"}
        return {key: f"failed: {msg}"}
    return {key: "wired (no-op; file change visible to MCP on next call)"}


# ---------------------------------------------------------------------------
# Home Assistant + Nextcloud account stores (multi-account)
# ---------------------------------------------------------------------------
# Each integration keeps a JSON file under ~/.openclaw with a list of
# accounts. Tokens are Fernet-encrypted at rest using the same key as
# email account passwords (HOMEBRAIN_INTEGRATIONS_KEY in MCP env, aka
# HOMEBRAIN_EMAIL_KEY in .env — same value, name kept for compat). Users
# may add as many accounts as they want, each pointing at a different
# domain. The MCP server-side dispatches tools by `account` parameter.

def _load_ha_accounts() -> list[dict]:
    if not os.path.exists(HA_ACCOUNTS_FILE):
        return []
    try:
        with open(HA_ACCOUNTS_FILE) as f:
            d = json.load(f)
        return d.get("accounts", []) if isinstance(d, dict) else []
    except (OSError, json.JSONDecodeError):
        return []


def _save_ha_accounts(accounts: list[dict]) -> None:
    blob = json.dumps({"accounts": accounts}, indent=2)
    _write_secret(HA_ACCOUNTS_FILE, blob)


def add_ha_account(name: str, base_url: str, token: str) -> tuple[bool, str]:
    if not all([name, base_url, token]):
        return False, "name, base_url, and token are required"
    accounts = _load_ha_accounts()
    if any(a.get("name") == name for a in accounts):
        return False, f"account '{name}' already exists"
    accounts.append({
        "name": name,
        "base_url": base_url.rstrip("/"),
        "token": _encrypt_secret(token),
    })
    _save_ha_accounts(accounts)
    return True, "added"


def remove_ha_account(name: str) -> bool:
    accounts = _load_ha_accounts()
    new = [a for a in accounts if a.get("name") != name]
    if len(new) == len(accounts):
        return False
    if new:
        _save_ha_accounts(new)
    else:
        os.remove(HA_ACCOUNTS_FILE)
    return True


def _load_nc_accounts() -> list[dict]:
    if not os.path.exists(NC_ACCOUNTS_FILE):
        return []
    try:
        with open(NC_ACCOUNTS_FILE) as f:
            d = json.load(f)
        return d.get("accounts", []) if isinstance(d, dict) else []
    except (OSError, json.JSONDecodeError):
        return []


def _save_nc_accounts(accounts: list[dict]) -> None:
    blob = json.dumps({"accounts": accounts}, indent=2)
    _write_secret(NC_ACCOUNTS_FILE, blob)


def add_nc_account(name: str, base_url: str, user: str, token: str) -> tuple[bool, str]:
    if not all([name, base_url, user, token]):
        return False, "name, base_url, user, and token are required"
    accounts = _load_nc_accounts()
    if any(a.get("name") == name for a in accounts):
        return False, f"account '{name}' already exists"
    accounts.append({
        "name": name,
        "base_url": base_url.rstrip("/"),
        "user": user,
        "token": _encrypt_secret(token),
    })
    _save_nc_accounts(accounts)
    return True, "added"


def remove_nc_account(name: str) -> bool:
    accounts = _load_nc_accounts()
    new = [a for a in accounts if a.get("name") != name]
    if len(new) == len(accounts):
        return False
    if new:
        _save_nc_accounts(new)
    else:
        os.remove(NC_ACCOUNTS_FILE)
    return True


# --- Migration from legacy single-account token files ----------------------

def _migrate_legacy_ha_token() -> None:
    """If the legacy `~/.openclaw/ha.token` exists, fold it into the new
    accounts store as account 'home' (the user's primary HA install) and
    delete the file. One-shot; safe to call on every spec build."""
    if not os.path.exists(HA_TOKEN_FILE):
        return
    if _load_ha_accounts():
        # Already migrated or user added accounts manually; just drop the
        # stale token file so the migration check stops firing.
        try:
            os.remove(HA_TOKEN_FILE)
        except OSError:
            pass
        return
    try:
        token = open(HA_TOKEN_FILE).read().strip()
    except OSError:
        return
    env = _read_env()
    ha_port = env.get("HA_PORT", "8123")
    base = env.get("HA_BASE_URL") or f"http://127.0.0.1:{ha_port}"
    add_ha_account("home", base, token)
    try:
        os.remove(HA_TOKEN_FILE)
    except OSError:
        pass


def _migrate_legacy_nc_token() -> None:
    """Mirror of _migrate_legacy_ha_token for Nextcloud. The legacy
    single-account flow always pointed at the HomeBrain-shipped NC, so we
    name the migrated entry 'homebrain'."""
    if not os.path.exists(NC_TOKEN_FILE):
        return
    if _load_nc_accounts():
        try:
            os.remove(NC_TOKEN_FILE)
        except OSError:
            pass
        return
    try:
        token = open(NC_TOKEN_FILE).read().strip()
    except OSError:
        return
    env = _read_env()
    nc_port = env.get("NEXTCLOUD_PORT", "8080")
    base = env.get("NC_BASE_URL") or f"http://127.0.0.1:{nc_port}"
    user = env.get("NEXTCLOUD_ADMIN_USER", "admin")
    add_nc_account("homebrain", base, user, token)
    try:
        os.remove(NC_TOKEN_FILE)
    except OSError:
        pass


# --- HomeBrain-NC convenience bootstrap ------------------------------------
# Auto-creates an app password against the LOCAL HomeBrain-shipped Nextcloud
# and stores it as account 'homebrain'. Used by the dashboard's one-click
# "Add this HomeBrain's Nextcloud" button. External NCs go through
# add_nc_account directly with a user-supplied app password.

def _nc_container_id() -> str:
    """Resolve the running Nextcloud container's id, or '' if not running."""
    try:
        return subprocess.check_output(
            ["docker", "compose", "-f",
             os.path.join(INSTALL_DIR, "docker-compose.yml"), "ps", "-q", "nextcloud"],
            stderr=subprocess.DEVNULL, timeout=10,
        ).decode().strip()
    except Exception:
        return ""


def list_local_nc_users() -> tuple[list[dict] | None, str]:
    """Enumerate on-device Nextcloud users via `occ user:list`, annotating
    which are already wired up as accounts so the dashboard can dim them.
    Returns ([{id, displayname, configured}], "") on success or (None, err)."""
    env = _read_env()
    if not env.get("NEXTCLOUD_ADMIN_USER"):
        return None, "NEXTCLOUD_ADMIN_USER not in .env"
    nc_cid = _nc_container_id()
    if not nc_cid:
        return None, "Nextcloud container not running"
    try:
        proc = subprocess.run(
            ["docker", "exec", "-u", "www-data", nc_cid,
             "php", "occ", "user:list", "--output=json"],
            capture_output=True, text=True, timeout=20,
        )
        if proc.returncode != 0:
            return None, f"occ user:list failed: {proc.stderr.strip()[:200]}"
        data = json.loads(proc.stdout)
    except (subprocess.TimeoutExpired, json.JSONDecodeError) as e:
        return None, f"could not list users: {e}"

    base = _local_nc_base(env)
    taken = {(a.get("base_url", "").rstrip("/"), a.get("user"))
             for a in _load_nc_accounts()}
    users = [{"id": uid, "displayname": disp or uid,
              "configured": (base, uid) in taken}
             for uid, disp in data.items()]
    users.sort(key=lambda u: (u["configured"], u["id"]))
    return users, ""


def _local_nc_base(env: dict) -> str:
    return (env.get("NC_BASE_URL")
            or f"http://127.0.0.1:{env.get('NEXTCLOUD_PORT', '8080')}").rstrip("/")


def _local_nc_accounts(user: str) -> list[dict]:
    """The agent's accounts for this user of the box's own Nextcloud."""
    base = _local_nc_base(_read_env())
    return [a for a in _load_nc_accounts()
            if a.get("base_url", "").rstrip("/") == base and a.get("user") == user]


def bootstrap_local_nextcloud(user: str | None = None,
                              password: str | None = None) -> tuple[bool, str]:
    """Mint an app password on the on-device NC and store it as an account.
    `user` defaults to NEXTCLOUD_ADMIN_USER; `password` defaults to
    NEXTCLOUD_ADMIN_PASSWORD when (and only when) targeting that admin.
    It is used once to mint the app password and then discarded. For any
    other user Nextcloud also mints one without it: their files work, only
    what needs the login password itself does not."""
    env = _read_env()
    admin_user = env.get("NEXTCLOUD_ADMIN_USER", "")
    if not admin_user:
        return False, "NEXTCLOUD_ADMIN_USER not in .env"
    target_user = (user or admin_user).strip()
    if not target_user:
        return False, "user is required"

    target_pass = password
    if not password and target_user == admin_user:
        target_pass = env.get("NEXTCLOUD_ADMIN_PASSWORD", "")
        if not target_pass:
            return False, "NEXTCLOUD_ADMIN_PASSWORD not in .env"

    base = _local_nc_base(env)
    existing = _load_nc_accounts()
    if _local_nc_accounts(target_user):
        return False, f"local user '{target_user}' is already added"

    # Pick a unique account name. The username is the natural choice;
    # only fall back to a suffix on collision (e.g. an external NC also
    # named 'alice'). Legacy installs keep their 'homebrain' account.
    account_name = target_user
    taken_names = {a.get("name") for a in existing}
    if account_name in taken_names:
        i = 2
        while f"{account_name}-{i}" in taken_names:
            i += 1
        account_name = f"{account_name}-{i}"

    nc_cid = _nc_container_id()
    if not nc_cid:
        return False, "Nextcloud container not running"
    try:
        proc = subprocess.run(
            ["docker", "exec", "-i", "-u", "www-data",
             "-e", f"OC_PASS={target_pass or ''}", nc_cid,
             "php", "occ", "user:add-app-password", target_user,
             "--password-from-env" if target_pass else "--no-interaction"],
            capture_output=True, text=True, timeout=20,
        )
        out = proc.stdout.strip().splitlines()
        if proc.returncode != 0 or not out:
            return False, f"occ failed: {proc.stderr.strip()[:200]}"
        token = out[-1].split()[-1]
        if not token or len(token) < 20:
            return False, f"unexpected occ output: {proc.stdout.strip()[:200]}"
        return add_nc_account(account_name, base, target_user, token)
    except Exception as e:
        return False, str(e)


def _is_local_ha(account: dict) -> bool:
    urls = {household.HA_URL, names.HOME_URLS["homeassistant"], _read_env().get("HA_BASE_URL") or household.HA_URL}
    return account.get("name") == "home" or (account.get("base_url") or "").rstrip("/") in urls


def connect_local_homeassistant() -> tuple[bool, str]:
    """Create access to the box's own Home Assistant and store it as account 'home'."""
    env = _read_env()
    if env.get("HA_PASSWORD_MANAGED") != "true":
        return False, "Home Assistant manages its own login"
    client = "HomeBrain assistant"  # Home Assistant wants the name to be unique
    try:
        token = household.ha_mint_token(env.get("HA_ADMIN_USER") or "admin",
                                        env.get("HA_ADMIN_PASSWORD") or env.get("MASTER_PASSWORD") or "")
        old = household.ha_ws_call(token, [{"type": "auth/refresh_tokens"}])[0]
        *_, access = household.ha_ws_call(token, [
            *({"type": "auth/delete_refresh_token", "refresh_token_id": t["id"]}
              for t in old if t.get("client_name") == client),
            {"type": "auth/long_lived_access_token", "client_name": client, "lifespan": 3650}])
    except Exception as e:
        return False, str(e)
    return add_ha_account("home", household.HA_URL, access)


def connect_own_services(again: bool = False) -> bool:
    """Connect the owner's agent to the files and the Home Assistant of this
    box. Once only: what the owner disconnects later stays off, unless they
    ask for it with `again`. True when nothing is left to do."""
    with open("/tmp/homebrain-own-services.lock", "w") as lock:
        locks.wait_for_lock(lock)
        env = _read_env()
        if env.get("AGENT_SERVICES_CONNECTED") == "true" and not again:
            return True
        _migrate_legacy_nc_token()
        _migrate_legacy_ha_token()
        done = True
        if not _local_nc_accounts(env.get("NEXTCLOUD_ADMIN_USER", "")):
            ok_, msg = bootstrap_local_nextcloud()
            done = ok_
            logging.info("agent: own Nextcloud: %s", msg)
        if env.get("HA_PASSWORD_MANAGED") == "true" and not any(map(_is_local_ha, _load_ha_accounts())):
            ok_, msg = connect_local_homeassistant()
            done = done and ok_
            logging.info("agent: own Home Assistant: %s", msg)
        if done:
            from app import update_env_var
            update_env_var("AGENT_SERVICES_CONNECTED", "true")
        return done


def disconnect_homeassistant_all() -> None:
    if os.path.exists(HA_ACCOUNTS_FILE):
        os.remove(HA_ACCOUNTS_FILE)
    if os.path.exists(HA_TOKEN_FILE):
        os.remove(HA_TOKEN_FILE)
    _openclaw_mcp_unset(MCP_NAMES["homeassistant"])


def disconnect_nextcloud_all() -> None:
    if os.path.exists(NC_ACCOUNTS_FILE):
        os.remove(NC_ACCOUNTS_FILE)
    if os.path.exists(NC_TOKEN_FILE):
        os.remove(NC_TOKEN_FILE)
    _openclaw_mcp_unset(MCP_NAMES["nextcloud"])


# ---------------------------------------------------------------------------
# Email account store
# ---------------------------------------------------------------------------

def normalize_email(value: str) -> str:
    """parseaddr + lowercase. Empty if there is no address."""
    _, addr = parseaddr((value or "").strip())
    return addr.strip().lower()


def migrate_email_agent_mailbox(accounts: list[dict]) -> tuple[list[dict], bool]:
    """Fill missing agent_mailbox. One account → true; two or more → false.

    Missing key is not true. Writes are the caller's job.
    """
    if not any("agent_mailbox" not in a for a in accounts):
        return accounts, False
    default = len(accounts) == 1
    out = []
    for a in accounts:
        b = dict(a)
        if "agent_mailbox" not in b:
            b["agent_mailbox"] = default
        else:
            b["agent_mailbox"] = bool(b["agent_mailbox"])
        out.append(b)
    return out, True


def _load_email_accounts(person: str = "") -> list[dict]:
    return _of(_all_email_accounts(), person)


def _all_email_accounts() -> list[dict]:
    if not os.path.exists(EMAIL_ACCOUNTS_FILE):
        return []
    try:
        with open(EMAIL_ACCOUNTS_FILE) as f:
            d = json.load(f)
        raw = d.get("accounts", []) if isinstance(d, dict) else []
    except (OSError, json.JSONDecodeError):
        return []
    accounts, changed = migrate_email_agent_mailbox(raw)
    if changed:
        _save_email_accounts(accounts)
    return accounts


def _save_email_accounts(accounts: list[dict]) -> None:
    blob = json.dumps({"accounts": accounts}, indent=2)
    _write_secret(EMAIL_ACCOUNTS_FILE, blob)


def agent_mailbox_addrs(accounts: list[dict] | None = None) -> set[str]:
    acc = accounts if accounts is not None else _load_email_accounts()
    return {normalize_email(a.get("user") or "")
            for a in acc if a.get("agent_mailbox") and normalize_email(a.get("user") or "")}


def add_email_account(name: str, user: str, imap_host: str, imap_port: int,
                      smtp_host: str, smtp_port: int, password: str,
                      agent_mailbox: bool | None = None,
                      created_at: float = 0, person: str = "") -> tuple[bool, str]:
    if not all([name, user, imap_host, smtp_host, password]):
        return False, "missing required fields"
    accounts = _all_email_accounts()
    enc = _encrypt_secret(password)
    for a in _of(accounts, person):
        if (normalize_email(a.get("user", "")), a.get("imap_host")) == (normalize_email(user), imap_host):
            # The same mailbox again, with its new password.
            a.update(imap_port=int(imap_port or 993), smtp_host=smtp_host, smtp_port=int(smtp_port or 587),
                     imap_password=enc, smtp_password=enc)
            _save_email_accounts(accounts)
            return True, "updated"
    if any(a.get("name") == name for a in _of(accounts, person)):
        return False, f"account '{name}' already exists"
    if agent_mailbox is None:
        flagged = bool(agent_mailbox_addrs(_of(accounts, person)))
        agent_mailbox = not flagged
    accounts.append({
        "name": name,
        "user": user,
        "imap_host": imap_host,
        "imap_port": int(imap_port or 993),
        "smtp_host": smtp_host,
        "smtp_port": int(smtp_port or 587),
        "imap_password": enc,
        "smtp_password": enc,
        "drafts_folder": "Drafts",
        "archive_folder": "Archive",
        "agent_mailbox": bool(agent_mailbox),
        **({"created_at": created_at} if created_at else {}),
        **({"person": person} if person else {}),
    })
    _save_email_accounts(accounts)
    return True, "added"


def _gmail_login_problem(user: str, password: str) -> str:
    """"" when Gmail lets us in. Most people try their normal password first."""
    try:
        conn = imaplib.IMAP4_SSL("imap.gmail.com", 993, timeout=15)
        try:
            conn.login(user, password)
        finally:
            conn.logout()
    except (OSError, imaplib.IMAP4.abort) as e:
        return f"Could not reach Gmail: {e}"
    except imaplib.IMAP4.error:
        return ("Gmail refused this login. It needs an app password, not your normal password: "
                "make one at https://myaccount.google.com/apppasswords, signed in to this account. "
                "Google offers that only when 2-Step Verification is on.")
    return ""


def set_email_agent_mailbox(name: str, agent_mailbox: bool) -> tuple[bool, str]:
    accounts = _all_email_accounts()
    found = False
    out = []
    for a in accounts:
        b = dict(a)
        if b.get("name") == name and not b.get("person"):
            b["agent_mailbox"] = bool(agent_mailbox)
            found = True
        out.append(b)
    if not found:
        return False, "account not found"
    _save_email_accounts(out)
    return True, "updated"


def remove_email_account(name: str, person: str = "") -> bool:
    accounts = _all_email_accounts()
    new = [a for a in accounts if (a.get("name"), a.get("person", "")) != (name, person)]
    if len(new) == len(accounts):
        return False
    if new:
        _save_email_accounts(new)
    else:
        os.remove(EMAIL_ACCOUNTS_FILE)
    return True


def normalize_allow_from(raw) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        parts = [p.strip() for p in raw.replace(";", ",").split(",")]
    elif isinstance(raw, list):
        parts = [str(p).strip() for p in raw]
    else:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for p in parts:
        addr = normalize_email(p)
        if addr and addr not in seen:
            seen.add(addr)
            out.append(addr)
    return out


def email_channel_from_to_ok(allow_from: list[str],
                             accounts: list[dict] | None = None) -> bool:
    """True if at least one allow_from is not an agent-mailbox address."""
    agents = agent_mailbox_addrs(accounts)
    return any(a not in agents for a in allow_from)


def prompting_ready(channel: dict, accounts: list[dict] | None = None) -> bool:
    acc = accounts if accounts is not None else _load_email_accounts()
    if not channel.get("enabled"):
        return False
    if not agent_mailbox_addrs(acc):
        return False
    allow = normalize_allow_from(channel.get("allow_from"))
    return email_channel_from_to_ok(allow, acc)


def _email_people() -> dict:
    """What the household members set for their own agents."""
    try:
        with open(EMAIL_CHANNEL_FILE) as f:
            return json.load(f).get("people", {})
    except (OSError, json.JSONDecodeError):
        return {}


def _default_allow_from() -> list[str]:
    env = _read_env()
    return normalize_allow_from(env.get("NOTIFY_EMAIL") or env.get("CLOUD_EMAIL", ""))


def _load_email_channel(person: str = "") -> dict:
    if person:
        d = _email_people().get(person, {})
        return {"enabled": bool(d.get("enabled")), "allow_from": normalize_allow_from(d.get("allow_from")),
                "send_direct": bool(d.get("send_direct"))}
    if not os.path.exists(EMAIL_CHANNEL_FILE):
        return {"enabled": False, "allow_from": _default_allow_from()}
    try:
        with open(EMAIL_CHANNEL_FILE) as f:
            d = json.load(f)
    except (OSError, json.JSONDecodeError):
        return {"enabled": False, "allow_from": _default_allow_from()}
    if not isinstance(d, dict):
        return {"enabled": False, "allow_from": _default_allow_from()}
    allow = normalize_allow_from(d.get("allow_from"))
    if not allow:
        allow = _default_allow_from()
    return {"enabled": bool(d.get("enabled")), "allow_from": allow}


def _save_email_channel(channel: dict | None, person: str = "") -> None:
    """Who may write to an agent. For a member also whether theirs may send;
    None forgets them."""
    try:
        with open(EMAIL_CHANNEL_FILE) as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        data = {}
    people = _email_people()
    if channel:
        channel = {**channel, "enabled": bool(channel.get("enabled")),
                   "allow_from": normalize_allow_from(channel.get("allow_from"))}
    if person:
        people = {**people, person: channel}
        if not channel:
            del people[person]
    else:
        data = channel
    _write_secret(EMAIL_CHANNEL_FILE, json.dumps({**data, **({"people": people} if people else {})}, indent=2))


def email_channel_enable_error(enabled: bool, allow_from: list[str],
                               accounts: list[dict] | None = None) -> str:
    """Empty if the requested state is legal. Reason string otherwise."""
    if not enabled:
        return ""
    acc = accounts if accounts is not None else _load_email_accounts()
    if not agent_mailbox_addrs(acc):
        return "Add an agent mailbox in Settings first."
    if not allow_from:
        return "Add at least one owner From address."
    if not email_channel_from_to_ok(allow_from, acc):
        return ("Prompting needs a From that is not an agent mailbox. "
                "Use a dedicated agent address and your personal email as From.")
    return ""


def email_channel_status() -> dict:
    accounts = _load_email_accounts()
    channel = _load_email_channel()
    to_addrs = sorted(agent_mailbox_addrs(accounts))
    allow = channel.get("allow_from") or []
    configured = bool(to_addrs)
    err = email_channel_enable_error(True, allow, accounts)
    saved = bool(channel.get("enabled"))
    ready = prompting_ready(channel, accounts)
    info: dict[str, Any] = {
        "key": "email",
        "configured": configured,
        "enabled": saved,
        "ready": ready,
        "allow_from": allow,
        "to_addresses": to_addrs,
    }
    if err:
        info["block_reason"] = err
    return info


# ---------------------------------------------------------------------------
# Owner email: where HomeBrain, Nextcloud and the agent reach the owner
# ---------------------------------------------------------------------------
# NOTIFY_EMAIL in .env is the one source. System mail goes out through a
# connected account (mcp_common.system_sender: the agent mailbox first), so
# no mail server runs on the box and nothing new holds the owner's personal
# credentials. Vaultwarden and Home Assistant stay without SMTP: neither can
# reset a password by email, and with SMTP on, Vaultwarden mails invite
# tokens to @homebrain.local addresses instead of accepting HomeBrain's
# server-side invite + register.

def owner_email() -> str:
    return normalize_email(_read_env().get("NOTIFY_EMAIL", ""))


def _system_sender(accounts: list[dict] | None = None) -> dict | None:
    from mcp_common import system_sender  # scripts/ is on sys.path via app.py
    return system_sender(accounts if accounts is not None else _load_email_accounts())


def _sender_password(sender: dict) -> str:
    from mcp_common import decrypt_secret
    return decrypt_secret(sender.get("smtp_password", "") or sender.get("imap_password", ""),
                          _email_fernet_key())


def nextcloud_mail_config(sender: dict, password: str) -> tuple[dict, str]:
    """Nextcloud system config for sending through `sender`. ({}, why) if it can't."""
    host = (sender.get("smtp_host") or "").strip()
    port = int(sender.get("smtp_port") or 587)
    stream: dict = {}
    if host in ("127.0.0.1", "localhost") and port == 12025:
        # Proton Bridge: the email form stores its host-loopback port; the
        # Nextcloud container reaches it on the compose network. Its STARTTLS
        # certificate is self-signed, and the hop never leaves the box.
        host, port = "proton-bridge", 25
        stream = {"ssl": {"allow_self_signed": True, "verify_peer": False,
                          "verify_peer_name": False}}
    elif host in ("127.0.0.1", "localhost", "::1"):
        return {}, f"Nextcloud cannot reach an SMTP server on this box's loopback ({host}:{port})"
    local, _, domain = (sender.get("user") or "").partition("@")
    return {
        "mail_smtpmode": "smtp",
        "mail_smtphost": host,
        "mail_smtpport": port,
        "mail_smtpsecure": "ssl" if port == 465 else "",
        "mail_smtpauth": True,
        "mail_smtpname": sender.get("user"),
        "mail_smtppassword": password,
        "mail_from_address": local,
        "mail_domain": domain,
        "mail_smtpstreamoptions": stream,
    }, ""


def apply_nextcloud_mail() -> str:
    """Point Nextcloud's outgoing mail and the admin's address at the owner
    setup. Returns "" on success, else why not.

    The lost-password link goes off either way: the master password and
    recovery phrase own Nextcloud's passwords, and an email reset would change
    one behind HomeBrain's back.
    """
    env = _read_env()
    owner = normalize_email(env.get("NOTIFY_EMAIL", ""))
    sender = _system_sender()
    problem = ""
    system: dict = {"mail_smtpmode": "null", "mail_smtppassword": ""}
    if owner and sender:
        password = _sender_password(sender)
        if password:
            mail, problem = nextcloud_mail_config(sender, password)
            system = mail or system
        else:
            problem = "the sending account's stored password could not be decrypted"
    system["lost_password_link"] = "disabled"
    nc_cid = _nc_container_id()
    if not nc_cid:
        return "Nextcloud is not running"
    admin = env.get("NEXTCLOUD_ADMIN_USER", "admin")
    email_args = [owner] if owner else ["--delete"]
    for argv, stdin in (
        (["config:import"], json.dumps({"system": system})),
        (["user:setting", admin, "settings", "email", *email_args], None),
    ):
        try:
            proc = subprocess.run(
                ["docker", "exec", "-i", "-u", "www-data", nc_cid, "php", "occ", *argv],
                input=stdin, capture_output=True, text=True, timeout=60)
        except subprocess.TimeoutExpired:
            return f"occ {argv[0]} timed out"
        if proc.returncode != 0:
            # occ prints some refusals on stdout.
            return f"occ {argv[0]}: " + (proc.stderr.strip() or proc.stdout.strip())[:200]
    return problem


def _apply_nextcloud_mail_in_background() -> None:
    """After an account change the sender may be another account, or gone —
    and Nextcloud must not keep a removed account's password."""
    if not owner_email():
        return

    def run() -> None:
        problem = apply_nextcloud_mail()
        if problem:
            logging.warning("Nextcloud mail not updated: %s", problem)
    threading.Thread(target=run, daemon=True).start()


def _refresh_email_mcp() -> None:
    """Re-push the email MCP spec. OpenClaw copies a spec's env into
    openclaw.json at `mcp set` time, so a restart alone keeps serving the old
    values; the running gateway restarts the server with the new spec on its
    own."""
    spec = _spec_email()
    if spec and MCP_NAMES["email"] in _openclaw_wired_names():
        _openclaw_mcp_set(MCP_NAMES["email"], spec)


def send_owner_test(owner: str, sender: dict, person: str = "") -> str:
    """One message from the system sender to the owner, or from a member's
    agent to them. "" or the error."""
    from email.message import EmailMessage

    from mcp_common import smtp_send
    password = _sender_password(sender)
    if not password:
        return "the sending account's stored password could not be decrypted"
    msg = EmailMessage()
    msg["From"] = sender.get("user", "")
    msg["To"] = owner
    msg["Subject"] = "HomeBrain will email you here"
    whose = "your agent's mailbox" if sender.get("agent_mailbox") else "a connected inbox"
    channel = _load_email_channel(person)
    reply = ("\n\nReply to this email to give your agent a task."
             if sender.get("agent_mailbox") and prompting_ready(channel, _load_email_accounts(person))
             and owner in channel["allow_from"] else "")
    what = ("your assistant" if person else "HomeBrain",
            "" if person else ": health alerts, Nextcloud notifications and "
            "calendar invites, and anything your agent emails you")
    msg.set_content(
        f"This is the address {what[0]} uses to reach you{what[1]}.\n\nIt was sent from {sender.get('user')}, {whose}.{reply}\n")
    try:
        smtp_send(sender, password, msg, timeout=20)
    except Exception as e:
        return str(e)[:200]
    return ""


# ---------------------------------------------------------------------------
# An address of the agent's own, made by the box
# ---------------------------------------------------------------------------
# AgentMail creates a mailbox over its API. The account is the owner's: it is
# tied to their email address, and HomeBrain holds nothing. Until they enter the
# code AgentMail sends them, the mailbox can neither be read nor write to anyone
# else, so it is only connected after that.

AGENTMAIL_API = "https://api.agentmail.to/v0"


def _agentmail(path: str, body: dict, key: str = "", method: str = "POST") -> tuple[int, dict]:
    try:
        r = requests.request(method, f"{AGENTMAIL_API}/{path}", json=body, timeout=20,
                             headers={"Authorization": f"Bearer {key}"} if key else {})
        reply = r.json()
    except (requests.RequestException, ValueError) as e:
        return 0, {"message": f"no usable answer ({type(e).__name__})"}
    return r.status_code, reply if isinstance(reply, dict) else {}


def _signup_file(person: str) -> str:
    return household_agents.server(EMAIL_SIGNUP_FILE, person) if person else EMAIL_SIGNUP_FILE


def pending_agent_address(person: str = "") -> dict:
    """The address that waits for its code, or {}."""
    try:
        with open(_signup_file(person)) as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}


def create_agent_address(owner: str, person: str = "") -> str:
    """Make a mailbox under a random name and have the code sent to `owner`.
    "" or the error."""
    for _ in range(3):  # a name can be taken
        name = "-".join([*recovery.generate_words()[:2], str(secrets.randbelow(9000) + 1000)])
        status, reply = _agentmail("agent/sign-up", {"username": name, "human_email": owner})
        if reply.get("code") != "resource_taken":
            break
    if reply.get("code") == "already_exists":  # another box, or this one before a reset
        return (f"{owner} already has an AgentMail account. To use its mailbox here, sign in at "
                "console.agentmail.to, create an API key, and connect it with Another mailbox: "
                "imap.agentmail.to, smtp.agentmail.to, and the API key as the password. "
                "Or enter another address of yours.")
    if status != 200 or not reply.get("api_key"):
        logging.warning("AgentMail sign-up: HTTP %s %s", status, reply)
        return f"AgentMail did not create the address: {reply.get('message') or status}"
    # The only copy of the key, so it is stored before anything else happens.
    _write_secret(_signup_file(person), json.dumps({
        "address": reply["inbox_id"], "owner_email": owner,
        "password": _encrypt_secret(reply["api_key"])}))
    return ""


def confirm_agent_address(code: str, person: str = "") -> str:
    """Enter the owner's code and connect the mailbox. "" or the error."""
    from mcp_common import decrypt_secret
    pending = pending_agent_address(person)
    if not pending:
        return "No address is waiting for a code."
    code = "".join(c for c in code if c.isdigit())
    if not code:
        return "Enter the 6-digit code from the email."
    key = decrypt_secret(pending["password"], _email_fernet_key())
    status, reply = _agentmail("agent/verify", {"otp_code": code.zfill(6)}, key)
    if status != 200 or not reply.get("verified"):
        logging.warning("AgentMail verify: HTTP %s %s", status, reply)
        return f"AgentMail did not accept the code: {reply.get('message') or status}"
    address = pending["address"]
    taken = any(a.get("name") == "Agent" for a in _load_email_accounts(person))
    add_email_account(address if taken else "Agent", address, "imap.agentmail.to", 993,
                      "smtp.agentmail.to", 465, key, agent_mailbox=True, created_at=time.time(),
                      person=person)
    channel = _load_email_channel(person)
    _save_email_channel({**channel, "enabled": True,
                         "allow_from": [*channel["allow_from"], pending["owner_email"]]}, person)
    os.remove(_signup_file(person))
    # Its mail would come from "AgentMail" otherwise.
    _agentmail(f"inboxes/{address}", {"display_name": "HomeBrain"}, key, "PATCH")
    return ""


# ---------------------------------------------------------------------------
# Status aggregation
# ---------------------------------------------------------------------------

def _wired_in_openclaw(name: str) -> bool:
    return name in _openclaw_wired_names()


def integration_status(key: str) -> dict:
    name = MCP_NAMES[key]
    info: dict[str, Any] = {"key": key, "mcp_name": name,
                            "wired": _wired_in_openclaw(name),
                            "configured": False}
    if key == "self":
        info["configured"] = bool(_self_token())
    elif key == "homeassistant":
        _migrate_legacy_ha_token()
        accounts = _load_ha_accounts()
        info["configured"] = bool(accounts)
        info["accounts"] = [{"name": a.get("name"), "base_url": a.get("base_url"),
                             "is_local": _is_local_ha(a)} for a in accounts]
        info["managed"] = _read_env().get("HA_PASSWORD_MANAGED") == "true"
    elif key == "nextcloud":
        _migrate_legacy_nc_token()
        accounts = _of(_load_nc_accounts(), "")
        info["configured"] = bool(accounts)
        # is_local: a person of this box, whom Household manages.
        env = _read_env()
        nc_port = env.get("NEXTCLOUD_PORT", "8080")
        local_base = (env.get("NC_BASE_URL")
                      or f"http://127.0.0.1:{nc_port}").rstrip("/")
        info["accounts"] = [{"name": a.get("name"), "base_url": a.get("base_url"),
                             "user": a.get("user"),
                             "is_local": (a.get("base_url") or "").rstrip("/") == local_base}
                            for a in accounts]
    elif key == "vault":
        # Match the existing dashboard logic — vault is "configured" once
        # the admin token has been derived in .env.
        info["configured"] = bool(_read_env().get("VAULT_ADMIN_TOKEN"))
        info["unlocked"] = os.path.exists(
            os.path.join(OPENCLAW_DIR, "vault.session"))
    elif key == "email":
        accounts = _load_email_accounts()
        info["configured"] = bool(accounts)
        info["accounts"] = [{"name": a.get("name"), "user": a.get("user"),
                             "imap_host": a.get("imap_host"),
                             "agent_mailbox": bool(a.get("agent_mailbox"))}
                            for a in accounts]
        info["send_direct_enabled"] = (
            _read_env().get("HOMEBRAIN_EMAIL_SEND_DIRECT", "false").lower() == "true"
        )
        info["prompting_enabled"] = prompting_ready(_load_email_channel(),
                                                    accounts)
        sender = _system_sender(accounts)
        info["owner_email"] = owner_email()
        info["pending_address"] = {k: v for k, v in pending_agent_address().items()
                                   if k != "password"}
        info["system_sender"] = ({"name": sender.get("name"), "user": sender.get("user"),
                                  "agent_mailbox": bool(sender.get("agent_mailbox"))}
                                 if sender else None)
    return info


# ---------------------------------------------------------------------------
# Bearer-token auth (for the self-MCP)
# ---------------------------------------------------------------------------

def _check_bearer() -> bool:
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        return False
    given = auth[len("Bearer "):].strip()
    expected = _self_token()
    if not expected:
        return False
    return hmac.compare_digest(given, expected)


def _require_session_or_bearer() -> bool:
    return session.get("authenticated") or _check_bearer()


# ---------------------------------------------------------------------------
# Channel linking — Telegram
# ---------------------------------------------------------------------------
# Channels are messaging bridges (not MCP tool servers). Their config lives
# directly in openclaw.json under .channels.<id> and .plugins.entries.<id>.
# We read/write the JSON file directly — channels don't need the heavy
# `openclaw mcp set` path.

import urllib.request
import urllib.error


def _read_openclaw_config() -> dict:
    try:
        with open(_OPENCLAW_CONFIG_PATH) as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}


def _write_openclaw_channel(channel_id: str, channel_cfg: dict,
                            enable_plugin: bool = True) -> None:
    _ensure_dir(OPENCLAW_DIR)
    try:
        with open(_OPENCLAW_CONFIG_PATH) as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        data = {}

    channels = data.setdefault("channels", {})
    channels[channel_id] = channel_cfg

    if enable_plugin:
        plugins = data.setdefault("plugins", {})
        entries = plugins.setdefault("entries", {})
        entries[channel_id] = {"enabled": True}

    # Sync allowFrom → commands.ownerAllowFrom so the user can run
    # /approve and other owner commands from the same channel.
    allow_from = channel_cfg.get("allowFrom", [])
    if allow_from:
        commands = data.setdefault("commands", {})
        existing = set(commands.get("ownerAllowFrom", []))
        existing.update(allow_from)
        commands["ownerAllowFrom"] = sorted(existing)

    with open(_OPENCLAW_CONFIG_PATH, "w") as f:
        json.dump(data, f, indent=2)
        f.write("\n")


def _remove_openclaw_channel(channel_id: str) -> None:
    try:
        with open(_OPENCLAW_CONFIG_PATH) as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return
    channels = data.get("channels", {})
    channels.pop(channel_id, None)
    plugins = data.get("plugins", {})
    entries = plugins.get("entries", {})
    entries.pop(channel_id, None)
    with open(_OPENCLAW_CONFIG_PATH, "w") as f:
        json.dump(data, f, indent=2)
        f.write("\n")


def _channel_status(channel_id: str) -> dict:
    data = _read_openclaw_config()
    ch = data.get("channels", {}).get(channel_id, {})
    plugin = data.get("plugins", {}).get("entries", {}).get(channel_id, {})
    configured = bool(ch)
    enabled = ch.get("enabled", False) and plugin.get("enabled", False)
    info: dict[str, Any] = {
        "key": channel_id,
        "configured": configured,
        "enabled": enabled,
    }
    if channel_id == "telegram" and configured:
        info["has_token"] = bool(ch.get("botToken"))
        info["paired"] = activation.telegram_is_paired(data, _OPENCLAW_CONFIG_PATH)
        info["ready"] = bool(enabled and info["has_token"] and info["paired"])
    return info


def _validate_telegram_token(token: str) -> dict:
    url = f"{TELEGRAM_API_BASE}{token}/getMe"
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=15) as resp:
            body = json.loads(resp.read())
        if body.get("ok") and body.get("result"):
            bot = body["result"]
            return {"ok": True,
                    "bot_name": bot.get("first_name", ""),
                    "bot_username": bot.get("username", "")}
        return {"ok": False, "error": body.get("description", "Unknown error")}
    except urllib.error.HTTPError as e:
        try:
            body = json.loads(e.read())
            return {"ok": False, "error": body.get("description", f"HTTP {e.code}")}
        except Exception:
            return {"ok": False, "error": f"HTTP {e.code}"}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _telegram_call(token: str, method: str, **values):
    req = urllib.request.Request(f"{TELEGRAM_API_BASE}{token}/{method}", json.dumps(values).encode(),
                                 {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read())["result"]


def _telegram_start(token: str, start: str) -> str:
    """The chat that opened the bot with this secret, or "" after a few seconds."""
    try:
        updates = _telegram_call(token, "getUpdates", timeout=8, allowed_updates=["message"])
        if not updates:
            return ""
        found = next((u for u in updates if (u.get("message") or {}).get("text") == f"/start {start}"), None)
    except (OSError, ValueError, KeyError):
        time.sleep(1)  # OpenClaw still listens for a moment after it is switched off
        return ""
    chat = str(found["message"]["chat"]["id"]) if found else ""
    with contextlib.suppress(OSError):
        # Telegram forgets what is before the offset, so OpenClaw does not get it again.
        _telegram_call(token, "getUpdates", offset=(found or updates[-1])["update_id"] + 1, limit=1, timeout=0)
        if chat:
            _telegram_call(token, "sendMessage", chat_id=chat,
                           text="You are connected. Your assistant is starting: say hi in about half a minute.")
    return chat


def telegram_bot() -> dict:
    channel = (_read_openclaw_config().get("channels") or {}).get("telegram") or {}
    return _validate_telegram_token(channel.get("botToken", ""))


def _clean_openclaw_error(stderr: str, stdout: str) -> str:
    """Distil a user-facing message from OpenClaw CLI error output.

    The CLI prints boilerplate around the actual cause, e.g.:
        [openclaw] Could not start the CLI.
        [openclaw] Reason: No pending pairing request found for code "X".
        [openclaw] Debug: set OPENCLAW_DEBUG=1 ...
        [openclaw] Try: openclaw doctor
    Prefer the "Reason:" line; otherwise fall back to the first meaningful
    line, then to the raw text.
    """
    text = (stderr or stdout or "").strip()
    for line in text.splitlines():
        line = line.strip()
        marker = "Reason:"
        if marker in line:
            return line.split(marker, 1)[1].strip()
    for line in text.splitlines():
        line = line.strip()
        if line and "Could not start the CLI" not in line:
            return line.removeprefix("[openclaw]").strip()
    return text or "Approval failed"


def _approve_pairing(channel: str, code: str) -> tuple[dict, int]:
    """Run `openclaw pairing approve <channel> <code>` as the homebrain user.

    Returns (json_body, http_status).
    """
    code = (code or "").strip().upper()
    if not code or not (4 <= len(code) <= 16) or not code.isalnum():
        return {"error": "Invalid pairing code"}, 400
    try:
        proc = subprocess.run(
            ["sudo", "-u", "homebrain", "openclaw",
             "pairing", "approve", channel, code, "--notify"],
            capture_output=True, text=True, timeout=15,
        )
    except subprocess.TimeoutExpired:
        return {"error": "Pairing approval timed out"}, 504
    except Exception as e:  # pragma: no cover - defensive
        return {"error": str(e)}, 500
    if proc.returncode == 0:
        if channel == "telegram":
            _sync_paired_chats()
        return {"status": "approved", "output": proc.stdout.strip()}, 200
    return {"error": _clean_openclaw_error(proc.stderr, proc.stdout)}, 400


def _sync_paired_chats() -> None:
    """patch_openclaw_config writes the paired chats on every update; this
    covers a pairing made in between."""
    if config := _read_openclaw_config():
        household_agents.write(config, OPENCLAW_DIR, activation.telegram_paired_ids(OPENCLAW_DIR))


def connect_member(user: str, name: str, code: str) -> tuple[dict, int]:
    """Give a household member their own agent, and let in the Telegram chat
    that got this pairing code. The bot tells them when they are in.
    Returns (json_body, http_status)."""
    paired = activation.telegram_paired_ids(OPENCLAW_DIR)
    if not paired:
        return {"error": "Pair your own Telegram first, in the AI tab."}, 409
    others = household_agents.chats(OPENCLAW_DIR)
    if user in others or user == owner_person():
        return {"error": f"{name} already has an assistant."}, 409
    if household_agents.agent_id(user) in map(household_agents.agent_id, others):
        return {"error": f"The sign-in name {user} is too close to another person's."}, 409
    code = (code or "").strip().upper()
    chat = household_agents.pending_chat(OPENCLAW_DIR, code)
    if not chat:
        return {"error": f"The bot does not know this code. If it is over an hour old, "
                         f"{name} gets a new one by writing to the bot again."}, 400
    if not _local_nc_accounts(user):
        ok_, msg = bootstrap_local_nextcloud(user)
        if not ok_:
            return {"error": f"Could not connect {name}'s files: {msg}"}, 502
    _give_files(user)
    config = _read_openclaw_config()
    household_agents.bind(config, user, name, chat)
    _personal_servers(config, user)
    household_agents.write(config, OPENCLAW_DIR, [*paired, chat])
    threading.Thread(target=_let_in, args=(user, code), daemon=True).start()
    return {"status": "connecting", "hint": f"The bot tells {name} in a moment that they can write. Do not wait for it."}, 202


def _give_files(user: str) -> None:
    """A member's files on this box belong to their agent only."""
    accounts = _load_nc_accounts()
    ours = _local_nc_accounts(user)
    for account in accounts:
        if account in ours:
            account["person"] = user
    _save_nc_accounts(accounts)


def _let_in(user: str, code: str) -> None:
    """Approve a member once the gateway knows their agent. It takes the new
    openclaw.json only when no agent is answering, and the owner's is while
    they connect somebody by chat. Until then the member's messages would
    reach the owner's agent."""
    agent = household_agents.agent_id(user)
    for _ in range(100):
        try:
            running = _openclaw_cli(["gateway", "call", "agents.list", "--json"], timeout=30).stdout
        except subprocess.TimeoutExpired:
            continue
        if f'"{agent}"' in running:
            body, status = _approve_pairing("telegram", code)
            if status == 200:
                return
            logging.warning("could not let %s in: %s", user, body)
            break
        time.sleep(2)
    disconnect_member(user)


def owner_person() -> str:
    """The household member who is also the owner, by sign-in name, or ""."""
    return next((a["user"] for a in _load_nc_accounts() if a.get("owner")), "")


def connect_owner(user: str, name: str) -> tuple[dict, int]:
    """The owner is also this household member. A Telegram account can talk to
    one agent only, so the owner's own agent gets the member's files."""
    if user in household_agents.people(_read_openclaw_config()):
        return {"error": f"{name} already has an assistant. Disconnect it first."}, 409
    if owner_person() not in ("", user):
        return {"error": f"You are {owner_person()} already. Disconnect that first."}, 409
    if not _local_nc_accounts(user):
        ok_, msg = bootstrap_local_nextcloud(user)
        if not ok_:
            return {"error": f"Could not connect {name}'s files: {msg}"}, 502
    accounts = _load_nc_accounts()
    ours = _local_nc_accounts(user)
    for account in accounts:
        if account in ours:
            account["owner"] = True
    _save_nc_accounts(accounts)
    reconcile_one("nextcloud")
    return {"status": "connected", "hint": f"Your files are now those of {user} too."}, 200


def disconnect_member(user: str, forget: bool = False) -> None:
    """End a member's Telegram chat. `forget` also deletes what their agent
    knows; without it, a later connect_member finds it again."""
    config = _read_openclaw_config()
    forget_vault(user)
    if chat := household_agents.people(config).get(user):
        household_agents.revoke(OPENCLAW_DIR, chat)
        household_agents.unbind(config, user)
        household_agents.write(config, OPENCLAW_DIR, activation.telegram_paired_ids(OPENCLAW_DIR))
    for account in _local_nc_accounts(user):
        remove_nc_account(account["name"])
    if forget:
        for account in _load_email_accounts(user):
            remove_email_account(account["name"], user)
        if user in _email_people():
            _save_email_channel(None, user)
        with contextlib.suppress(FileNotFoundError):
            os.remove(_signup_file(user))
    agent = household_agents.agent_id(user)
    if forget and os.path.isdir(os.path.join(OPENCLAW_DIR, f"workspace-{agent}")):
        # OpenClaw's delete also ends their reminders. It moves files to a
        # trash folder, so the files go first.
        for folder in (f"workspace-{agent}", os.path.join("agents", agent)):
            shutil.rmtree(os.path.join(OPENCLAW_DIR, folder), ignore_errors=True)
        if not _openclaw_isolated():
            _openclaw_cli(["agents", "delete", agent, "--force"], timeout=60)


# ---------------------------------------------------------------------------
# Flask routes
# ---------------------------------------------------------------------------

def register_integrations(app, limiter) -> None:  # noqa: C901
    """Bolt every integration endpoint onto the existing Flask app.

    Called from src/app.py once at import time. We add routes via
    `app.add_url_rule` so we keep the existing single-file Flask app
    pattern without forcing a Blueprint refactor."""

    # ---- Status (session-auth) ---------------------------------------------
    def status_all():
        if not session.get("authenticated"):
            return jsonify({"error": "unauthenticated"}), 401
        return jsonify({
            "openclaw_available": _has_openclaw(),
            "integrations": [integration_status(k) for k in INTEGRATION_ORDER],
        })

    def status_self_bearer():
        """Same payload, but bearer-token-auth so the self-MCP can call it."""
        if not _check_bearer():
            return jsonify({"error": "unauthorised"}), 401
        return jsonify({
            "openclaw_available": _has_openclaw(),
            "integrations": [integration_status(k) for k in INTEGRATION_ORDER],
        })

    # ---- Reconcile (push every spec into openclaw) ------------------------
    # Fire-and-forget. Each `openclaw mcp set` is a Node CLI invocation
    # taking ~5-10 s under 2026.5; multiplied across the 4-5 configured
    # integrations plus the daemon restart, the full sweep regularly
    # exceeds gunicorn's 30 s worker timeout and returns 500 even though
    # the underlying work succeeds. Async + immediate ack mirrors the
    # backup / restore pattern.
    def reconcile():
        if not session.get("authenticated"):
            return jsonify({"error": "unauthenticated"}), 401
        threading.Thread(target=reconcile_all_mcp, daemon=True).start()
        return jsonify({"status": "started",
                        "message": "Reconcile running in the background."})

    # ---- Home Assistant (multi-account) ------------------------------------
    def ha_add():
        if not session.get("authenticated"):
            return jsonify({"error": "unauthenticated"}), 401
        body = request.get_json(silent=True) or {}
        ok_, msg = add_ha_account(
            name=(body.get("name") or "").strip(),
            base_url=(body.get("base_url") or "").strip(),
            token=(body.get("token") or "").strip(),
        )
        if not ok_:
            return jsonify({"error": msg}), 400
        reconcile_one("homeassistant")
        return jsonify({"status": "added"})

    def ha_remove():
        if not session.get("authenticated"):
            return jsonify({"error": "unauthenticated"}), 401
        body = request.get_json(silent=True) or {}
        if not remove_ha_account((body.get("name") or "").strip()):
            return jsonify({"error": "account not found"}), 404
        reconcile_one("homeassistant")
        return jsonify({"status": "removed"})

    def ha_test():
        if not session.get("authenticated"):
            return jsonify({"error": "unauthenticated"}), 401
        return jsonify(_ping_mcp("homeassistant"))

    # ---- Nextcloud (multi-account) -----------------------------------------
    def nc_add():
        """Add an EXTERNAL Nextcloud account. For the HomeBrain-shipped NC,
        use nc_add_local which auto-creates an app password."""
        if not session.get("authenticated"):
            return jsonify({"error": "unauthenticated"}), 401
        body = request.get_json(silent=True) or {}
        ok_, msg = add_nc_account(
            name=(body.get("name") or "").strip(),
            base_url=(body.get("base_url") or "").strip(),
            user=(body.get("user") or "").strip(),
            token=(body.get("token") or "").strip(),
        )
        if not ok_:
            return jsonify({"error": msg}), 400
        reconcile_one("nextcloud")
        return jsonify({"status": "added"})

    def nc_add_local():
        """Mint an app password against the HomeBrain-shipped Nextcloud and
        store it as an account. With no body, defaults to admin (one-click
        legacy flow). Body `{user, password?}` targets any local user;
        admin's password is read from .env, everyone else must supply
        theirs (used once to mint the app password, never stored)."""
        if not session.get("authenticated"):
            return jsonify({"error": "unauthenticated"}), 401
        body = request.get_json(silent=True) or {}
        user = (body.get("user") or "").strip() or None
        password = body.get("password") or None
        if user and not password and user != _read_env().get("NEXTCLOUD_ADMIN_USER"):
            return jsonify({"error": f"password is required for non-admin user '{user}'"}), 400
        ok_, msg = bootstrap_local_nextcloud(user=user, password=password)
        if not ok_:
            return jsonify({"error": msg}), 400
        reconcile_one("nextcloud")
        return jsonify({"status": "added"})

    def nc_local_users():
        """List on-device NC users so the dashboard can populate the
        "Add HomeBrain user" picker, marking which are already wired up."""
        if not session.get("authenticated"):
            return jsonify({"error": "unauthenticated"}), 401
        users, err_msg = list_local_nc_users()
        if users is None:
            return jsonify({"error": err_msg}), 400
        env = _read_env()
        admin_user = env.get("NEXTCLOUD_ADMIN_USER", "")
        return jsonify({"users": users, "admin_user": admin_user,
                        "admin_password_stored": bool(env.get("NEXTCLOUD_ADMIN_PASSWORD"))})

    def nc_remove():
        if not session.get("authenticated"):
            return jsonify({"error": "unauthenticated"}), 401
        body = request.get_json(silent=True) or {}
        if not remove_nc_account((body.get("name") or "").strip()):
            return jsonify({"error": "account not found"}), 404
        reconcile_one("nextcloud")
        return jsonify({"status": "removed"})

    def nc_test():
        if not session.get("authenticated"):
            return jsonify({"error": "unauthenticated"}), 401
        return jsonify(_ping_mcp("nextcloud"))

    def vault_test():
        if not session.get("authenticated"):
            return jsonify({"error": "unauthenticated"}), 401
        return jsonify(_ping_mcp("vault"))

    def email_test():
        if not session.get("authenticated"):
            return jsonify({"error": "unauthenticated"}), 401
        return jsonify(_ping_mcp("email"))

    def self_test():
        if not session.get("authenticated"):
            return jsonify({"error": "unauthenticated"}), 401
        return jsonify(_ping_mcp("self"))

    # ---- Email -------------------------------------------------------------
    def _whose(body: dict) -> tuple[str, str]:
        """(household member whose agent this is for, or "" for the owner's; error)"""
        user = str(body.get("person") or "").strip()
        if user in ("", owner_person()):
            return "", ""
        if user not in household_agents.people(_read_openclaw_config()):
            return "", f"{user} has no assistant. Connect one in Household first."
        return user, ""

    def _email_changed(person: str) -> None:
        if person:
            config = _read_openclaw_config()
            _personal_servers(config, person)
            household_agents.write(config, OPENCLAW_DIR, activation.telegram_paired_ids(OPENCLAW_DIR))
        else:
            reconcile_one("email")
            _apply_nextcloud_mail_in_background()

    def email_add():
        if not session.get("authenticated"):
            return jsonify({"error": "unauthenticated"}), 401
        body = request.get_json(silent=True) or {}
        person, err = _whose(body)
        if err:
            return jsonify({"error": err}), 400
        flag = body.get("agent_mailbox")
        user, imap_host = body.get("user", "").strip(), body.get("imap_host", "").strip()
        password = body.get("password", "")
        if not imap_host and normalize_email(user).endswith(("@gmail.com", "@googlemail.com")):
            imap_host = "imap.gmail.com"
        gmail = imap_host == "imap.gmail.com"
        if gmail:
            password = "".join(password.split())  # Google shows it in groups of four
            flag = bool(flag)  # nobody said it is the agent's own: it is the owner's
            problem = _gmail_login_problem(user, password)
            if problem:
                return jsonify({"error": problem}), 400
        ok_, msg = add_email_account(
            name=body.get("name", "").strip() or user,
            user=user,
            imap_host=imap_host,
            imap_port=int(body.get("imap_port") or 993),
            smtp_host=body.get("smtp_host", "").strip() or ("smtp.gmail.com" if gmail else ""),
            smtp_port=int(body.get("smtp_port") or 587),
            password=password,
            agent_mailbox=None if flag is None else bool(flag),
            person=person,
        )
        if not ok_:
            return jsonify({"error": msg}), 400
        _email_changed(person)
        return jsonify({"status": msg})

    def email_remove():
        if not session.get("authenticated"):
            return jsonify({"error": "unauthenticated"}), 401
        body = request.get_json(silent=True) or {}
        person, err = _whose(body)
        if err:
            return jsonify({"error": err}), 400
        if not remove_email_account(body.get("name", ""), person):
            return jsonify({"error": "account not found"}), 404
        _email_changed(person)
        return jsonify({"status": "removed"})

    def email_agent_mailbox():
        if not session.get("authenticated"):
            return jsonify({"error": "unauthenticated"}), 401
        body = request.get_json(silent=True) or {}
        name = (body.get("name") or "").strip()
        if not name:
            return jsonify({"error": "name required"}), 400
        if "agent_mailbox" not in body:
            return jsonify({"error": "agent_mailbox required"}), 400
        ok_, msg = set_email_agent_mailbox(name, bool(body.get("agent_mailbox")))
        if not ok_:
            return jsonify({"error": msg}), 404
        _apply_nextcloud_mail_in_background()
        return jsonify({"status": "updated"})

    def email_send_direct_toggle():
        if not session.get("authenticated"):
            return jsonify({"error": "unauthenticated"}), 401
        body = request.get_json(silent=True) or {}
        enabled = bool(body.get("enabled"))
        person, err = _whose(body)
        if err:
            return jsonify({"error": err}), 400
        if person:
            _save_email_channel({**_load_email_channel(person), "send_direct": enabled}, person)
            _email_changed(person)
            return jsonify({"status": "ok", "enabled": enabled})
        # One-key write through app.update_env_var so a PHC hash already
        # quoted in .env is not round-tripped unquoted. A full-file dump
        # via _read_env() (which strips quotes) is what made
        # VAULT_ADMIN_TOKEN=$argon2id$… abort `source` under set -u and
        # painted the AI agent as "not installed".
        from app import update_env_var
        if not update_env_var(
                "HOMEBRAIN_EMAIL_SEND_DIRECT",
                "true" if enabled else "false"):
            return jsonify({"error": "could not update .env"}), 500
        # The email MCP server reads this env var at spawn time, and its
        # spawn env is the copy in openclaw.json: re-push it.
        _refresh_email_mcp()
        return jsonify({"status": "ok", "enabled": enabled})

    def _owner_address(raw: str) -> tuple[str, str]:
        """(address, "") or ("", why not)."""
        addr = normalize_email(raw)
        if raw and ("@" not in addr or "." not in addr.rsplit("@", 1)[-1]):
            return "", "That is not an email address."
        if addr and addr in agent_mailbox_addrs(_all_email_accounts()):
            return "", "That is the agent's own mailbox. Use your personal address."
        return addr, ""

    def email_create():
        if not session.get("authenticated"):
            return jsonify({"error": "unauthenticated"}), 401
        body = request.get_json(silent=True) or {}
        person, err = _whose(body)
        if err:
            return jsonify({"error": err}), 400
        owner, err = _owner_address((body.get("owner_email") or "").strip() or ("" if person else owner_email()))
        err = err or ("" if owner else "Enter your own email address. The code goes there.")
        err = err or create_agent_address(owner, person)
        if err:
            return jsonify({"error": err}), 400
        return jsonify({"status": "code_sent", "owner_email": owner,
                        "address": pending_agent_address(person)["address"]})

    def email_create_confirm():
        if not session.get("authenticated"):
            return jsonify({"error": "unauthenticated"}), 401
        body = request.get_json(silent=True) or {}
        person, err = _whose(body)
        pending = pending_agent_address(person)
        err = err or confirm_agent_address(str(body.get("code") or ""), person)
        if err:
            return jsonify({"error": err}), 400
        if not person:
            from app import update_env_var
            update_env_var("NOTIFY_EMAIL", pending["owner_email"])
            _refresh_email_mcp()  # when another account had it wired already
        _email_changed(person)
        return jsonify({"status": "connected", "address": pending["address"],
                        "owner_email": pending["owner_email"],
                        "test_error": send_owner_test(pending["owner_email"],
                                                      _system_sender(_load_email_accounts(person)), person)})

    def email_owner_set():
        if not session.get("authenticated"):
            return jsonify({"error": "unauthenticated"}), 401
        body = request.get_json(silent=True) or {}
        addr, err = _owner_address((body.get("owner_email") or "").strip())
        if err:
            return jsonify({"error": err}), 400
        accounts = _load_email_accounts()
        from app import update_env_var
        if not update_env_var("NOTIFY_EMAIL", addr):
            return jsonify({"error": "could not update .env"}), 500
        sender = _system_sender(accounts)
        result = {
            "status": "ok",
            "owner_email": addr,
            "sender": sender.get("user") if sender else None,
            "nextcloud_error": apply_nextcloud_mail(),
            "test_error": (send_owner_test(addr, sender) if addr and sender else ""),
        }
        threading.Thread(target=_refresh_email_mcp, daemon=True).start()
        return jsonify(result)

    # ---- Self MCP — bearer-auth endpoints ---------------------------------
    def _proxy_view(view_name: str):
        """Re-invoke a session-protected view inside a fake authenticated
        request. The bearer token has already been verified by the caller."""
        from flask import current_app
        view = current_app.view_functions.get(view_name)
        if view is None:
            return jsonify({"error": f"view '{view_name}' not registered"}), 500
        # The view reads `session` directly; populate it for this call only.
        session["authenticated"] = True
        try:
            return view()
        finally:
            session.pop("authenticated", None)

    def self_status():
        if not _check_bearer():
            return jsonify({"error": "unauthorised"}), 401
        return _proxy_view("system_status")

    def self_health():
        if not _check_bearer():
            return jsonify({"error": "unauthorised"}), 401
        return _proxy_view("health_status")

    def self_gpu():
        if not _check_bearer():
            return jsonify({"error": "unauthorised"}), 401
        return _proxy_view("system_capabilities")

    def self_version():
        if not _check_bearer():
            return jsonify({"error": "unauthorised"}), 401
        return _proxy_view("check_manager_update")

    def self_backup_now():
        if not _check_bearer():
            return jsonify({"error": "unauthorised"}), 401
        return _proxy_view("trigger_backup")

    def self_logs(target):
        if not _check_bearer():
            return jsonify({"error": "unauthorised"}), 401
        from flask import current_app
        view = current_app.view_functions.get("get_logs")
        if view is None:
            return jsonify({"error": "logs view missing"}), 500
        session["authenticated"] = True
        try:
            return view(target)
        finally:
            session.pop("authenticated", None)

    def self_integrations_status():
        if not _check_bearer():
            return jsonify({"error": "unauthorised"}), 401
        return jsonify({
            "openclaw_available": _has_openclaw(),
            "integrations": [integration_status(k) for k in INTEGRATION_ORDER],
        })

    def self_restart_service():
        if not _check_bearer():
            return jsonify({"error": "unauthorised"}), 401
        body = request.get_json(silent=True) or {}
        name = (body.get("name") or "").strip()
        if not name:
            return jsonify({"error": "name required"}), 400
        try:
            proc = subprocess.run(
                ["docker", "compose", "-f",
                 os.path.join(INSTALL_DIR, "docker-compose.yml"), "restart", "--", name],
                capture_output=True, text=True, timeout=60,
            )
        except Exception as e:
            return jsonify({"error": str(e)}), 500
        if proc.returncode != 0:
            return jsonify({"error": proc.stderr.strip()[-300:] or "restart failed"}), 400
        logging.info("Self-MCP restarted service: %s", name)
        return jsonify({"status": "restarted", "service": name})

    def self_activation():
        if not _check_bearer():
            return jsonify({"error": "unauthorised"}), 401
        from app import activation_status
        return jsonify(activation_status())

    def self_backup_config():
        if not _check_bearer():
            return jsonify({"error": "unauthorised"}), 401
        import activation as act
        from app import get_env_config
        return jsonify({"ok": True, **act.backup_snapshot(get_env_config())})

    def self_nighttime():
        if not _check_bearer():
            return jsonify({"error": "unauthorised"}), 401
        from app import nighttime_response
        return nighttime_response("status" if request.method == "GET" else "configure")

    def self_nighttime_skip():
        if not _check_bearer():
            return jsonify({"error": "unauthorised"}), 401
        from app import nighttime_response
        return nighttime_response("skip")

    def self_backup_schedule():
        if not _check_bearer():
            return jsonify({"error": "unauthorised"}), 401
        from app import apply_backup_schedule
        body = request.get_json(silent=True) or {}
        payload, code = apply_backup_schedule(
            body.get("retention", "8"),
            body.get("hour", "3"),
            body.get("minute", "0"),
            body.get("day_week", "*"),
            body.get("day_month", "*"),
        )
        return jsonify(payload), code

    def self_setup_skip():
        if not _check_bearer():
            return jsonify({"error": "unauthorised"}), 401
        import activation as act
        from app import activation_status
        step = ((request.get_json(silent=True) or {}).get("step") or "").strip()
        ok, err = act.set_skip(step)
        if not ok:
            return jsonify({"error": err}), 400
        return jsonify({"status": "ok", **activation_status()})

    def self_household_list():
        if not _check_bearer():
            return jsonify({"error": "unauthorised"}), 401
        from app import activation_household_list
        payload, code = activation_household_list()
        return jsonify(payload), code

    def self_settings():
        if not _check_bearer():
            return jsonify({"error": "unauthorised"}), 401
        from flask import current_app
        import agent_settings
        if request.method == "GET":
            return jsonify(agent_settings.catalog())
        body = request.get_json(silent=True) or {}
        payload, code = agent_settings.run(current_app, body.get("name"), body.get("values"))
        return jsonify(payload), code

    def self_ca():
        if not _check_bearer():
            return jsonify({"error": "unauthorised"}), 401
        import names
        from app import caddy_ca_pem
        pem, err, status = caddy_ca_pem()
        if status != 200:
            return jsonify({"ok": False, "error": err}), status
        return jsonify({
            "ok": True,
            "pem": pem.decode(),
            "names": names.HOME,
            "ios_hint": (
                "After install, enable full trust in Settings → General → "
                "About → Certificate Trust Settings."
            ),
        })

    # ---- Pending consent inspection (for dashboard) -----------------------
    def pending_actions():
        """List currently outstanding consent tokens. The dashboard surfaces
        these so a user can approve/deny from the browser when they don't
        want to confirm by chat message."""
        if not session.get("authenticated"):
            return jsonify({"error": "unauthenticated"}), 401
        path = os.path.join(OPENCLAW_DIR, "pending_actions.json")
        try:
            with open(path) as f:
                data = json.load(f)
        except (OSError, json.JSONDecodeError):
            return jsonify({"actions": []})
        now = time.time()
        out = []
        for aid, rec in (data or {}).items():
            if rec.get("expires_at", 0) <= now:
                continue
            out.append({"action_id": aid, "server": rec.get("server"),
                        "summary": rec.get("summary"),
                        "expires_at": rec.get("expires_at"),
                        "issued_at": rec.get("issued_at")})
        return jsonify({"actions": out})

    # ---- Audit log tail ---------------------------------------------------
    def audit_tail(server: str):
        if not session.get("authenticated"):
            return jsonify({"error": "unauthenticated"}), 401
        if server not in {"homeassistant", "nextcloud", "vault", "email", "homebrain"}:
            return jsonify({"error": "unknown server"}), 404
        path = os.path.join(LOG_DIR, f"mcp-{server}-audit.log")
        if not os.path.exists(path):
            return jsonify({"lines": []})
        try:
            with open(path) as f:
                lines = f.readlines()[-200:]
        except OSError:
            lines = []
        return jsonify({"lines": [ln.strip() for ln in lines]})

    # ---- Wire up Flask URL rules ------------------------------------------
    def self_media_capabilities():
        if not _check_bearer():
            return jsonify({"error": "unauthorised"}), 401
        from app import media_capabilities
        return jsonify(media_capabilities())

    def self_media_generate():
        if not _check_bearer():
            return jsonify({"error": "unauthorised"}), 401
        from app import submit_media
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify({"error": "Send a generation request."}), 400
        body = dict(body)
        kind = body.pop("kind", "picture")
        result, code = submit_media(body, kind, source="mcp", person=body.pop("person", None))
        return jsonify(result), code

    def self_media_job(job_id):
        if not _check_bearer():
            return jsonify({"error": "unauthorised"}), 401
        import media_jobs
        import picture
        if not picture.ID_RE.fullmatch(job_id):
            return jsonify({"error": "Unknown media job."}), 404
        job = media_jobs.get(job_id)
        if not job:
            return jsonify({"error": "Unknown media job."}), 404
        return jsonify(media_jobs.public(job))

    app.add_url_rule("/api/integrations/self/media/capabilities", "self_media_capabilities",
                     self_media_capabilities, methods=["GET"])
    app.add_url_rule("/api/integrations/self/media/generate", "self_media_generate",
                     limiter.limit("5 per minute")(self_media_generate), methods=["POST"])
    app.add_url_rule("/api/integrations/self/media/jobs/<job_id>", "self_media_job",
                     self_media_job, methods=["GET"])

    app.add_url_rule("/api/integrations/status", "integrations_status",
                     status_all, methods=["GET"])
    app.add_url_rule("/api/integrations/self/status",
                     "integrations_self_status",
                     status_self_bearer, methods=["GET"])
    app.add_url_rule("/api/integrations/reconcile",
                     "integrations_reconcile",
                     limiter.limit("10 per minute")(reconcile),
                     methods=["POST"])

    app.add_url_rule("/api/integrations/homeassistant/add",
                     "ha_add",
                     limiter.limit("10 per minute")(ha_add),
                     methods=["POST"])
    app.add_url_rule("/api/integrations/homeassistant/remove",
                     "ha_remove", ha_remove, methods=["POST"])
    app.add_url_rule("/api/integrations/homeassistant/test",
                     "ha_test", ha_test, methods=["POST"])

    app.add_url_rule("/api/integrations/nextcloud/add",
                     "nc_add",
                     limiter.limit("10 per minute")(nc_add),
                     methods=["POST"])
    app.add_url_rule("/api/integrations/nextcloud/add_local",
                     "nc_add_local",
                     limiter.limit("5 per minute")(nc_add_local),
                     methods=["POST"])
    app.add_url_rule("/api/integrations/nextcloud/local_users",
                     "nc_local_users", nc_local_users, methods=["GET"])
    app.add_url_rule("/api/integrations/nextcloud/remove",
                     "nc_remove", nc_remove, methods=["POST"])
    app.add_url_rule("/api/integrations/nextcloud/test",
                     "nc_test", nc_test, methods=["POST"])
    app.add_url_rule("/api/integrations/vault/test",
                     "vault_ping_test", vault_test, methods=["POST"])
    app.add_url_rule("/api/integrations/email/test",
                     "email_test", email_test, methods=["POST"])
    app.add_url_rule("/api/integrations/self/test",
                     "self_test", self_test, methods=["POST"])

    app.add_url_rule("/api/integrations/email/add",
                     "email_add",
                     limiter.limit("5 per minute")(email_add),
                     methods=["POST"])
    app.add_url_rule("/api/integrations/email/create",
                     "email_create",
                     limiter.limit("5 per minute")(email_create),
                     methods=["POST"])
    app.add_url_rule("/api/integrations/email/create/confirm",
                     "email_create_confirm",
                     limiter.limit("10 per minute")(email_create_confirm),
                     methods=["POST"])
    app.add_url_rule("/api/integrations/email/remove",
                     "email_remove", email_remove, methods=["POST"])
    app.add_url_rule("/api/integrations/email/send-direct-toggle",
                     "email_send_direct_toggle",
                     email_send_direct_toggle, methods=["POST"])
    app.add_url_rule("/api/integrations/email/owner",
                     "email_owner_set",
                     limiter.limit("10 per minute")(email_owner_set),
                     methods=["POST"])
    app.add_url_rule("/api/integrations/email/agent-mailbox",
                     "email_agent_mailbox",
                     limiter.limit("20 per minute")(email_agent_mailbox),
                     methods=["POST"])

    app.add_url_rule("/api/integrations/self/restart-service",
                     "self_restart_service", self_restart_service,
                     methods=["POST"])
    app.add_url_rule("/api/integrations/self/integrations",
                     "self_integrations_status",
                     self_integrations_status, methods=["GET"])
    app.add_url_rule("/api/integrations/self/system-status",
                     "self_system_status",
                     self_status, methods=["GET"])
    app.add_url_rule("/api/integrations/self/health",
                     "self_health", self_health, methods=["GET"])
    app.add_url_rule("/api/integrations/self/gpu",
                     "self_gpu", self_gpu, methods=["GET"])
    app.add_url_rule("/api/integrations/self/version",
                     "self_version_proxy", self_version, methods=["GET"])
    app.add_url_rule("/api/integrations/self/backup-now",
                     "self_backup_now", self_backup_now, methods=["POST"])
    app.add_url_rule("/api/integrations/self/logs/<target>",
                     "self_logs", self_logs, methods=["GET"])
    app.add_url_rule("/api/integrations/self/activation",
                     "self_activation", self_activation, methods=["GET"])
    app.add_url_rule("/api/integrations/self/backup-config",
                     "self_backup_config", self_backup_config, methods=["GET"])
    app.add_url_rule("/api/integrations/self/nighttime",
                     "self_nighttime", limiter.limit("30 per minute")(self_nighttime),
                     methods=["GET", "POST"])
    app.add_url_rule("/api/integrations/self/nighttime/skip",
                     "self_nighttime_skip", self_nighttime_skip, methods=["POST"])
    app.add_url_rule("/api/integrations/self/backup-schedule",
                     "self_backup_schedule",
                     limiter.limit("10 per minute")(self_backup_schedule),
                     methods=["POST"])
    app.add_url_rule("/api/integrations/self/skip",
                     "self_setup_skip",
                     limiter.limit("20 per minute")(self_setup_skip),
                     methods=["POST"])
    app.add_url_rule("/api/integrations/self/household",
                     "self_household_list", self_household_list, methods=["GET"])
    app.add_url_rule("/api/integrations/self/settings",
                     "self_settings", self_settings, methods=["GET", "POST"])
    app.add_url_rule("/api/integrations/self/ca",
                     "self_ca", self_ca, methods=["GET"])

    app.add_url_rule("/api/integrations/pending-actions",
                     "integrations_pending_actions",
                     pending_actions, methods=["GET"])
    app.add_url_rule("/api/integrations/audit/<server>",
                     "integrations_audit_tail",
                     audit_tail, methods=["GET"])

    # ---- Channel linking (Telegram) ---------------------------------------

    def channels_status():
        if not session.get("authenticated"):
            return jsonify({"error": "unauthenticated"}), 401
        return jsonify({
            "channels": [_channel_status(k) for k in CHANNEL_ORDER]
            + [email_channel_status()],
        })

    def email_channel_update():
        if not session.get("authenticated"):
            return jsonify({"error": "unauthenticated"}), 401
        body = request.get_json(silent=True) or {}
        current = _load_email_channel()
        if "allow_from" in body:
            allow = normalize_allow_from(body.get("allow_from"))
        else:
            allow = list(current.get("allow_from") or [])
        enabled = bool(body.get("enabled")) if "enabled" in body \
            else bool(current.get("enabled"))
        err = email_channel_enable_error(enabled, allow)
        if err:
            return jsonify({"error": err}), 400
        _save_email_channel({"enabled": enabled, "allow_from": allow})
        return jsonify({"status": "ok", **email_channel_status()})

    def telegram_add():
        """Link a bot. With nobody paired, the owner also proves which Telegram
        account is theirs: the first call returns a link with a secret, and
        the calls with that `start` wait until somebody has opened it."""
        if not session.get("authenticated"):
            return jsonify({"error": "unauthenticated"}), 401
        body = request.get_json(silent=True) or {}
        token, start = (body.get("token") or "").strip(), body.get("start") or ""
        paired = activation.telegram_paired_ids(OPENCLAW_DIR)
        linked = (_read_openclaw_config().get("channels") or {}).get("telegram") or {}
        if start and paired:
            return jsonify({"status": "linked"})
        if start:
            chat = _telegram_start(linked.get("botToken", ""), start)
            if not chat:
                return jsonify({"status": "waiting"})
            household_agents.allow(OPENCLAW_DIR, chat)
            _write_openclaw_channel("telegram", {**linked, "enabled": True})
            _sync_paired_chats()
            _openclaw_daemon_restart()
            return jsonify({"status": "linked"})
        token = token or linked.get("botToken", "")
        if not token:
            return jsonify({"error": "Bot token is required"}), 400
        bot = _validate_telegram_token(token)
        if not bot["ok"]:
            return jsonify({"error": bot["error"]}), 400
        # Off until the owner is in: Telegram gives messages to one listener only.
        _write_openclaw_channel("telegram", {**linked, "enabled": bool(paired), "botToken": token,
                                             "dmPolicy": "pairing"})
        if paired:
            _openclaw_daemon_restart()
            return jsonify({"status": "linked"})
        start = secrets.token_urlsafe(24)
        url = f"https://t.me/{bot['bot_username']}?start={start}"
        from app import NextcloudError, qr_code
        try:
            qr = qr_code(url)
        except NextcloudError as e:
            return jsonify({"error": str(e)}), 502
        return jsonify({"status": "open", "url": url, "qr": qr, "start": start,
                        "hint": "The owner opens url and taps Start. Then call again with start."})

    def telegram_remove():
        if not session.get("authenticated"):
            return jsonify({"error": "unauthenticated"}), 401
        _remove_openclaw_channel("telegram")
        _openclaw_daemon_restart()
        return jsonify({"status": "removed"})

    app.add_url_rule("/api/channels/status",
                     "channels_status", channels_status, methods=["GET"])
    app.add_url_rule("/api/channels/telegram/add",
                     "telegram_add",
                     limiter.limit("60 per minute")(telegram_add),
                     methods=["POST"])
    app.add_url_rule("/api/channels/telegram/remove",
                     "telegram_remove", telegram_remove, methods=["POST"])
    app.add_url_rule("/api/channels/email",
                     "email_channel_update",
                     limiter.limit("10 per minute")(email_channel_update),
                     methods=["POST"])

    # Post-provision self-heal: reconcile_all_mcp() was historically only
    # triggered by the user clicking "Apply" in Connections, which left
    # self-MCP + vault-MCP unwired on fresh installs and after upgrades that
    # introduced new INTEGRATION_ORDER entries. Now we run it on app boot when
    # the registry is missing the canonical self-MCP entry. Multi-worker safe
    # via an exclusive flock on a tmpfs lockfile — at most one worker per host
    # does the work, the rest no-op. Idempotent on subsequent boots once the
    # self-MCP is wired.
    threading.Thread(target=_startup_wire_if_needed, daemon=True).start()
    threading.Thread(target=_startup_personal_servers, daemon=True).start()
    threading.Thread(target=_startup_connect_own_services, daemon=True).start()
    # Write agent_mailbox onto existing email_accounts.json so MCP / the
    # watcher see the migrated flag without waiting for a dashboard click.
    try:
        _load_email_accounts()
    except Exception as e:
        logging.warning("email account migrate failed: %s", e)


def _startup_sync_self_token() -> None:
    """Repair a stale ~/.openclaw/homebrain.token on boot.

    That file caches HMAC(nonce, MASTER_PASSWORD); the dashboard recomputes the
    same value on every request. Anything that rotates the master password
    without rewriting the file — or a restore that drops in another box's copy
    — leaves the agent 401ing on every homebrain-self__* call. The wiring check
    below cannot see this, because a stale token is still a wired token, so
    compare the value itself. Only ever repairs a file that already exists;
    creating it is reconcile_all_mcp()'s job."""
    try:
        if not os.path.exists(SELF_TOKEN_FILE):
            return
        if _self_token() and _read_secret(SELF_TOKEN_FILE) != _self_token():
            _ensure_self_token()
            logging.info("startup self-heal: refreshed stale self-MCP token")
    except Exception as e:
        logging.warning("self-MCP token sync failed: %s", e)


def _browser_wiring_stale() -> bool:
    """True when the agent's browser is wired but its image is gone, the
    other way round, or with other settings than now. An update builds the
    image and then restarts this manager, so boot is where an existing box
    picks the browser up."""
    try:
        want = SPEC_BUILDERS["browser"]()
        if want:
            household_agents.stamp(want)
        return want != _openclaw_servers().get(MCP_NAMES["browser"])
    except Exception:
        return False


def _startup_personal_servers() -> None:
    """An older version let all agents open the accounts of everybody, another
    one shared the browser, and another one had no vault for members."""
    if not _has_openclaw():
        return
    own = [MCP_NAMES["email"], MCP_NAMES["vault"], *([MCP_NAMES["browser"]] if _spec_browser() else [])]
    with _openclaw_config_lock():
        config = _read_openclaw_config()
        wired = (config.get("mcp") or {}).get("servers") or {}
        old = [user for user in household_agents.people(config)
               if any(household_agents.server(name, user) not in wired for name in own)]
        if not old:
            return
        for user in old:
            _give_files(user)
            _personal_servers(config, user)
        household_agents.write(config, OPENCLAW_DIR, activation.telegram_paired_ids(OPENCLAW_DIR))


def _startup_connect_own_services() -> None:
    """At boot, the services of the box can need some minutes. Also gives a
    connected service its server if OpenClaw does not have it."""
    if not _has_openclaw():
        return
    for _ in range(20):
        try:
            if connect_own_services():
                missing = [key for key in ("homeassistant", "nextcloud")
                           if MCP_NAMES[key] not in _openclaw_wired_names()]
                if not any(reconcile_one(key)[key].startswith("failed") for key in missing):
                    return
        except Exception as e:
            logging.warning("agent: could not connect the box's services: %s", e)
        time.sleep(30)


def _startup_wire_if_needed() -> None:
    if not _has_openclaw():
        return
    _startup_sync_self_token()
    try:
        if _self_token() and _wired_in_openclaw(MCP_NAMES["self"]):
            if not _browser_wiring_stale():
                return
            self_wired = True
        else:
            self_wired = False
    except Exception:
        self_wired = False
    import fcntl
    lock_path = "/tmp/homebrain-startup-reconcile.lock"
    try:
        fd = open(lock_path, "w")
    except OSError:
        return
    try:
        try:
            fcntl.flock(fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        # Re-check inside the lock: a sibling worker may just have finished.
        if self_wired:
            if _browser_wiring_stale():
                # Not reconcile_one: it leaves a wired server's settings alone.
                name, spec = MCP_NAMES["browser"], SPEC_BUILDERS["browser"]()
                logging.info("startup: browser: %s",
                             _openclaw_mcp_set(name, spec) if spec else _openclaw_mcp_unset(name))
            return
        if _self_token() and _wired_in_openclaw(MCP_NAMES["self"]):
            return
        logging.info("startup self-heal: wiring missing MCP servers")
        try:
            reconcile_all_mcp()
        except Exception as e:
            logging.warning("startup reconcile failed: %s", e)
    finally:
        try:
            fcntl.flock(fd.fileno(), fcntl.LOCK_UN)
        except Exception:
            pass
        fd.close()


# ---------------------------------------------------------------------------
# Smoke test against an MCP server (used by integration_test endpoints)
# ---------------------------------------------------------------------------

def _ping_mcp(key: str) -> dict:
    """Spawn the MCP server, send tools/list, return tool count or error."""
    spec = SPEC_BUILDERS[key]()
    if spec is None:
        return {"ok": False, "error": "not configured"}
    cmd = [spec["command"]] + spec["args"]
    env = {**os.environ, **(spec.get("env") or {})}
    try:
        proc = subprocess.Popen(
            cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, env=env, text=True,
        )
    except FileNotFoundError as e:
        return {"ok": False, "error": str(e)}
    try:
        msgs = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "2025-06-18"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        ]
        proc.stdin.write("\n".join(json.dumps(m) for m in msgs) + "\n")
        proc.stdin.flush()
        proc.stdin.close()
        # Read up to two responses (initialize + tools/list)
        out_lines = []
        deadline = time.time() + 5
        while time.time() < deadline and len(out_lines) < 2:
            line = proc.stdout.readline()
            if not line:
                break
            out_lines.append(line)
        proc.terminate()
        proc.wait(timeout=2)
        for line in out_lines:
            try:
                resp = json.loads(line)
            except json.JSONDecodeError:
                continue
            res = resp.get("result", {})
            if "tools" in res:
                return {"ok": True, "tool_count": len(res["tools"]),
                        "tools": [t["name"] for t in res["tools"]]}
        return {"ok": False, "error": "no tools/list response"}
    except Exception as e:
        try:
            proc.kill()
        except Exception:
            pass
        return {"ok": False, "error": str(e)}
