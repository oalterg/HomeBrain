#!/usr/bin/env python3
"""HomeBrain Vault MCP server — exposes the local Vaultwarden as an MCP tool
to OpenClaw (or any MCP-compatible agent).

Design tenets
-------------
* The LLM never sees the master password. Unlock is performed *out of band*
  by the dashboard's `/api/vault/unlock` endpoint, which runs `bw unlock`
  and persists the resulting session token at $VAULT_SESSION_FILE
  (mode 0600, owned by the calling user).
* This MCP server reads that session token at every call. If the file is
  missing or the token is stale (`bw status` returns "locked"), the tool
  returns an `unavailable` envelope rather than prompting — letting
  the agent decide how to ask the user.
* Only metadata is returned by `vault.search` (name, username, URI, login
  notes). Full secrets require explicit `vault.reveal` with a per-item ID,
  which is consent-gated and audited.

Wire-up
-------
Run as a stdio subprocess from OpenClaw's MCP launcher. Example fragment
for ~/.openclaw/openclaw.json:

  "mcp": {
    "servers": [
      {
        "name": "homebrain-vault",
        "command": "/usr/bin/python3",
        "args": ["/opt/homebrain/scripts/mcp-vault.py"],
        "env": {
          "VAULT_URL": "https://vault.example.com",
          "VAULT_SESSION_FILE": "/home/homebrain/.openclaw/vault.session"
        }
      }
    ]
  }

Dependencies
------------
* Bitwarden CLI, the `bw` binary (scripts/common.sh: ensure_bw)
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from mcp_common import (  # noqa: E402
    Consent, audit, consent_required, err, ok, serve, unavailable,
)

VAULT_URL = os.environ.get("VAULT_URL", "")
VAULT_BW_BIN = os.environ.get("VAULT_BW_BIN", "bw")
VAULT_SESSION_FILE = os.environ.get(
    "VAULT_SESSION_FILE",
    os.path.expanduser("~/.openclaw/vault.session"),
)


# The household member whose vault this is, or "" for the admin's.
VAULT_PERSON = os.environ.get("VAULT_PERSON", "")


def _open() -> dict | None:
    """Have HomeBrain open the member's vault. Returns an error body or None."""
    if not VAULT_PERSON:
        return unavailable("vault is locked — homebrain.settings vault_unlock opens it")
    try:
        with open(os.environ["HOMEBRAIN_SELF_TOKEN_FILE"]) as f:
            token = f.read().strip()
        req = urllib.request.Request(
            os.environ["HOMEBRAIN_BASE_URL"] + "/api/integrations/self/vault/unlock",
            data=json.dumps({"person": VAULT_PERSON}).encode(),
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=180).close()
        return None
    except urllib.error.HTTPError as e:
        try:
            return unavailable(json.loads(e.read())["error"])
        except (ValueError, KeyError):
            return unavailable(f"The vault does not open (HTTP {e.code}).")
    except (KeyError, OSError) as e:
        return unavailable(f"HomeBrain does not answer: {e}")


def _read_session() -> str | None:
    try:
        with open(VAULT_SESSION_FILE) as f:
            tok = f.read().strip()
        return tok or None
    except OSError:
        return None


def _bw(*args: str, session: str | None = None) -> tuple[int, str, str]:
    env = os.environ.copy()
    if VAULT_URL:
        env["BW_SERVE_URL"] = VAULT_URL
    if session:
        env["BW_SESSION"] = session
    try:
        proc = subprocess.run(
            [VAULT_BW_BIN, *args],
            capture_output=True, text=True, env=env, timeout=15,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except FileNotFoundError:
        return 127, "", f"{VAULT_BW_BIN} not found — install `@bitwarden/cli`"
    except subprocess.TimeoutExpired:
        return 124, "", "bw command timed out"


def _unlocked(session: str | None) -> bool:
    if not session:
        return False
    rc, out, _ = _bw("status", session=session)
    try:
        return rc == 0 and json.loads(out).get("status") == "unlocked"
    except json.JSONDecodeError:
        return False


def _session_or_unavail() -> tuple[str | None, dict | None]:
    """The open vault, up to date. The sync comes first: it also ends a
    session whose password has changed since."""
    session = _read_session()
    if session:
        _sync(session)
    if not _unlocked(session):
        if problem := _open():
            return None, problem
        session = _read_session()
        _sync(session)
    return session, None


def _sync(session: str) -> None:
    """Pull the latest vault state from the server into the local CLI cache.

    The `bw` CLI serves reads (`list`, `get`) from a local encrypted cache,
    not from the server. Items created or edited in the web vault only live
    server-side until a sync, so without this every read path would silently
    miss them. Best-effort: a transient sync failure falls back to the cache
    rather than failing the whole call.
    """
    _bw("sync", session=session)


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------

def t_status(_args: dict) -> dict:
    return ok(unlocked=_unlocked(_read_session()), url=VAULT_URL)


ITEM_TYPES = {1: "login", 2: "note", 3: "card", 4: "identity"}


def t_search(args: dict) -> dict:
    session, ebody = _session_or_unavail()
    if ebody is not None:
        return ebody
    q = (args.get("query") or "").strip()
    if q:
        rc, out, bw_err = _bw("list", "items", "--search", q, session=session)
    else:
        # No query → list every item. Lets the agent answer "show me all my
        # logins" instead of being limited to keyword search.
        rc, out, bw_err = _bw("list", "items", session=session)
    if rc != 0:
        return err(bw_err.strip() or "search failed")
    try:
        items = json.loads(out)
    except json.JSONDecodeError:
        return err("could not parse bw output")
    results = []
    for it in items:
        login = it.get("login") or {}
        uris = [u.get("uri", "") for u in (login.get("uris") or [])]
        results.append({
            "id": it.get("id"),
            "name": it.get("name"),
            "type": ITEM_TYPES.get(it.get("type")),
            "username": login.get("username"),
            "uris": uris,
            "folder_id": it.get("folderId"),
        })
    audit("vault", "search", query=q or "(all)", hits=len(results))
    return ok(results=results, total=len(results))


def t_reveal(args: dict) -> dict:
    session, ebody = _session_or_unavail()
    if ebody is not None:
        return ebody
    item_id = (args.get("item_id") or "").strip()
    reason = args.get("reason") or "(unspecified)"
    confirm = args.get("confirmation_token")
    chat_id = args.get("_chat_id")
    if not item_id:
        return err("item_id is required")

    summary = f"Vault: reveal password for item {item_id} (reason: {reason})"
    payload = {"item_id": item_id, "reason": reason}

    if not confirm:
        action_id = Consent.issue("vault", summary, payload, chat_id)
        return consent_required(action_id, summary)

    redeemed = Consent.verify(confirm, "vault", chat_id)
    if not redeemed:
        return err("confirmation_token invalid or expired")

    rid = redeemed["item_id"]
    rc, out, bw_err = _bw("get", "item", rid, session=session)
    if rc != 0:
        return err(bw_err.strip() or "item not found")
    try:
        item = json.loads(out)
    except json.JSONDecodeError:
        return err("could not parse bw output")
    login = item.get("login") or {}
    code = _bw("get", "totp", rid, session=session)[1].strip() if login.get("totp") else ""
    audit("vault", "reveal", item_id=rid,
          item_name=item.get("name"), reason=redeemed["reason"])
    return ok(
        id=item.get("id"),
        name=item.get("name"),
        username=login.get("username"),
        password=login.get("password"),
        notes=item.get("notes"),
        **({"one_time_code": code} if code else {}),
        **{k: item[k] for k in ("card", "identity") if item.get(k)},
    )


def t_list_folders(_args: dict) -> dict:
    session, ebody = _session_or_unavail()
    if ebody is not None:
        return ebody
    rc, out, bw_err = _bw("list", "folders", session=session)
    if rc != 0:
        return err(bw_err.strip() or "list_folders failed")
    try:
        folders = json.loads(out)
    except json.JSONDecodeError:
        return err("could not parse bw output")
    return ok(folders=[{"id": f.get("id"), "name": f.get("name")}
                       for f in folders])


def t_create_login(args: dict) -> dict:
    session, ebody = _session_or_unavail()
    if ebody is not None:
        return ebody
    item_name = args.get("name") or "(unnamed)"
    username = args.get("username") or ""
    password = args.get("password") or ""
    uri = args.get("uri") or ""
    folder_id = args.get("folder_id") or ""
    confirm = args.get("confirmation_token")
    chat_id = args.get("_chat_id")
    if not password and not confirm:
        rc, out, bw_err = _bw("generate", "-ulns", "--length", "20", "--minNumber", "1", "--minSpecial", "1")
        password = out.strip()
        if rc != 0 or not password:
            return err(bw_err.strip() or "could not make a password")

    summary = (f"Vault: save new login '{item_name}' (user: {username}, "
               f"uri: {uri or 'none'})")
    payload = {"name": item_name, "username": username,
               "password": password, "uri": uri, "folder_id": folder_id}

    if not confirm:
        action_id = Consent.issue("vault", summary, payload, chat_id)
        return consent_required(action_id, summary)

    redeemed = Consent.verify(confirm, "vault", chat_id)
    if not redeemed:
        return err("confirmation_token invalid or expired")

    rc, tmpl_out, _ = _bw("get", "template", "item", session=session)
    if rc != 0:
        return err("could not fetch item template")
    try:
        tmpl = json.loads(tmpl_out)
    except json.JSONDecodeError:
        return err("could not parse item template")
    tmpl["type"] = 1  # login
    tmpl["name"] = redeemed["name"]
    tmpl["folderId"] = redeemed.get("folder_id") or None
    tmpl["login"] = {
        "username": redeemed["username"],
        "password": redeemed["password"],
        "uris": ([{"uri": redeemed["uri"], "match": None}]
                 if redeemed.get("uri") else []),
    }
    encoded = subprocess.run(
        [VAULT_BW_BIN, "encode"],
        input=json.dumps(tmpl), capture_output=True, text=True, timeout=10,
    )
    if encoded.returncode != 0:
        return err("bw encode failed")
    rc, out, bw_err = _bw("create", "item", encoded.stdout.strip(),
                           session=session)
    if rc != 0:
        return err(bw_err.strip() or "create failed")
    try:
        created = json.loads(out)
    except json.JSONDecodeError:
        return err("could not parse bw output")
    audit("vault", "create_login", item_id=created.get("id"),
          item_name=redeemed["name"], username=redeemed["username"],
          uri=redeemed.get("uri"))
    made = {} if args.get("password") else {"password": redeemed["password"]}
    return ok(id=created.get("id"), name=created.get("name"), **made)


def t_update_login(args: dict) -> dict:
    """Edit an existing login in place.

    Partial by design: only the fields actually supplied are changed and the
    rest of the item is preserved. The alternative — make the caller send a
    whole item — would force the agent to `vault.reveal` the existing password
    just to correct a username, putting a secret into the model's context for
    no reason.
    """
    session, ebody = _session_or_unavail()
    if ebody is not None:
        return ebody
    item_id = (args.get("item_id") or "").strip()
    if not item_id:
        return err("item_id is required")

    editable = ("name", "username", "password", "uri", "folder_id")
    fields = {k: args[k] for k in editable if args.get(k) is not None}
    if not fields:
        return err(f"supply at least one of: {', '.join(editable)}")

    confirm = args.get("confirmation_token")
    chat_id = args.get("_chat_id")
    # Name the fields, never the values — this summary is shown to the user and
    # may be echoed into a chat transcript.
    summary = (f"Vault: update {', '.join(sorted(fields))} "
               f"on item {item_id}")
    payload = {"item_id": item_id, "fields": fields}

    if not confirm:
        action_id = Consent.issue("vault", summary, payload, chat_id)
        return consent_required(action_id, summary)

    redeemed = Consent.verify(confirm, "vault", chat_id)
    if not redeemed:
        return err("confirmation_token invalid or expired")

    rc, out, bw_err = _bw("get", "item", redeemed["item_id"], session=session)
    if rc != 0:
        return err(bw_err.strip() or "item not found")
    try:
        item = json.loads(out)
    except json.JSONDecodeError:
        return err("could not parse item")
    if item.get("type") != 1:
        return err("not a login item")

    f = redeemed["fields"]
    if "name" in f:
        item["name"] = f["name"]
    if "folder_id" in f:
        item["folderId"] = f["folder_id"] or None
    login = item.get("login") or {}
    if "username" in f:
        login["username"] = f["username"]
    if "password" in f:
        login["password"] = f["password"]
    if "uri" in f:
        login["uris"] = ([{"uri": f["uri"], "match": None}]
                         if f["uri"] else [])
    item["login"] = login

    encoded = subprocess.run(
        [VAULT_BW_BIN, "encode"],
        input=json.dumps(item), capture_output=True, text=True, timeout=10,
    )
    if encoded.returncode != 0:
        return err("bw encode failed")
    rc, out, bw_err = _bw("edit", "item", redeemed["item_id"],
                          encoded.stdout.strip(), session=session)
    if rc != 0:
        return err(bw_err.strip() or "edit failed")

    # Field names only. An audit line that carried the new password would put
    # the secret in a plaintext log, which is the thing the vault exists to avoid.
    audit("vault", "update_login", item_id=redeemed["item_id"],
          item_name=item.get("name"), fields=sorted(f))
    return ok(id=redeemed["item_id"], name=item.get("name"),
              updated=sorted(f))


TOOLS = [
    {"name": "vault.status",
     "description": "Check whether the vault is currently unlocked.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "vault.search",
     "description": (
         "List vault items: logins, cards, identities, notes (no secrets). "
         "Omit query to list all."
     ),
     "inputSchema": {
         "type": "object",
         "properties": {
             "query": {"type": "string",
                       "description": "Free-text filter; omit to list all."},
         },
     }},
    {"name": "vault.reveal",
     "description": "Get an item's login with its current one-time code, card or address, to fill it in "
                    "for the user or to send it as `code` when asked.",
     "inputSchema": {
         "type": "object",
         "properties": {
             "item_id": {"type": "string", "description": "Vault item UUID"},
             "reason": {"type": "string",
                        "description": "Why this reveal is needed (audit log)."},
             "confirmation_token": {"type": "string"},
         },
         "required": ["item_id", "reason"],
     }},
    {"name": "vault.list_folders",
     "description": "List vault folders (id + name).",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "vault.create_login",
     "description": "Create a login. Leave the password out for a random one: it is made, saved and returned.",
     "inputSchema": {
         "type": "object",
         "properties": {
             "name": {"type": "string"},
             "username": {"type": "string"},
             "password": {"type": "string"},
             "uri": {"type": "string"},
             "folder_id": {"type": "string"},
             "confirmation_token": {"type": "string"},
         },
         "required": ["name", "username"],
     }},
    {"name": "vault.update_login",
     "description": (
         "Patch a login by item_id. Send only fields to change — do not "
         "reveal the password to edit other fields."
     ),
     "inputSchema": {
         "type": "object",
         "properties": {
             "item_id": {"type": "string",
                         "description": "id from vault.search"},
             "name": {"type": "string"},
             "username": {"type": "string"},
             "password": {"type": "string"},
             "uri": {"type": "string"},
             "folder_id": {"type": "string"},
             "confirmation_token": {"type": "string"},
         },
         "required": ["item_id"],
     }},
]


DISPATCH = {
    "vault.status": t_status,
    "vault.search": t_search,
    "vault.reveal": t_reveal,
    "vault.list_folders": t_list_folders,
    "vault.create_login": t_create_login,
    "vault.update_login": t_update_login,
}


def dispatch(name: str, args: dict) -> dict:
    fn = DISPATCH.get(name)
    if not fn:
        return err(f"unknown tool: {name}")
    return fn(args)


if __name__ == "__main__":
    serve("homebrain-vault", "0.4.0", TOOLS, dispatch)
