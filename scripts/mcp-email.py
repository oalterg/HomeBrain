#!/usr/bin/env python3
"""HomeBrain Email MCP server (IMAP + SMTP, multi-account).

Reads accounts from ~/.openclaw/email_accounts.json (mode 0600). Each entry
holds host/port/user/password for IMAP and SMTP. Passwords are encrypted at
rest with a Fernet key derived from MASTER_PASSWORD by the dashboard; this
server gets the decrypted passwords passed in via the env var
HOMEBRAIN_EMAIL_KEY (a base64 Fernet key).

Tier policy (see INTEGRATIONS_PLAN.md §3.4):
  * READ      : email.list_unread, email.search, email.list_accounts.
                Subjects, senders, dates only — never bodies.
  * REVEAL    : email.fetch — full body. email.attachment — one file
                onto this box as `media` for the message tool. Audited.
                Consent-gated.
  * ACT       : email.draft (creates a draft, never sends), email.archive,
                email.flag. Consent-gated. email.send_direct is OFF by
                default (gated behind a settings-level toggle the dashboard
                sets via env HOMEBRAIN_EMAIL_SEND_DIRECT=true).
                email.send_owner is not behind that toggle: it can only
                reach the owner address set in the dashboard
                (HOMEBRAIN_OWNER_EMAIL), never an address the agent picks.

If HOMEBRAIN_EMAIL_KEY is not set, accounts are assumed to be stored in
plaintext (development mode). The dashboard always sets it on the live box.
"""
from __future__ import annotations

import email
import imaplib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from email.header import decode_header, make_header
from email.message import EmailMessage
from email.utils import parsedate_to_datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from mcp_common import (  # noqa: E402
    Consent, audit, consent_required, decrypt_secret, err, ok, serve, smtp_send,
    system_sender, unavailable,
)

ACCOUNTS_FILE = os.environ.get(
    "HOMEBRAIN_EMAIL_ACCOUNTS",
    os.path.expanduser("~/.openclaw/email_accounts.json"),
)
KEY_B64 = os.environ.get("HOMEBRAIN_EMAIL_KEY", "")
SEND_DIRECT_ENABLED = os.environ.get("HOMEBRAIN_EMAIL_SEND_DIRECT", "false").lower() == "true"
OWNER_EMAIL = os.environ.get("HOMEBRAIN_OWNER_EMAIL", "").strip()

PERSON = os.environ.get("HOMEBRAIN_PERSON", "")  # a household member, or "" for the owner
AGENTMAIL, GMAIL = "imap.agentmail.to", "imap.gmail.com"
MAX_ATTACHMENT_BYTES = 20_000_000
_SEND_FILE_HINT = (
    "File saved on THIS HomeBrain at `media`. "
    "Send it with the message tool (media=<that path>). "
    "Do not paste the contents."
)


def _decrypt(blob: str) -> str:
    return decrypt_secret(blob, KEY_B64)


def _accounts() -> list[dict]:
    if not os.path.exists(ACCOUNTS_FILE):
        return []
    try:
        with open(ACCOUNTS_FILE) as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return []
    return [a for a in (data.get("accounts", []) if isinstance(data, dict) else [])
            if a.get("person", "") == PERSON]


def _pick_account(name: str | None) -> dict | None:
    accounts = _accounts()
    if not accounts:
        return None
    if not name:
        return accounts[0] if len(accounts) == 1 else None
    return next((a for key in ("name", "user") for a in accounts
                 if (a.get(key) or "").lower() == name.lower()), None)


def _account_or_err(args: dict) -> tuple[dict | None, dict | None]:
    name = (args.get("account") or "").strip() or None
    a = _pick_account(name)
    if a is not None:
        return a, None
    accounts = _accounts()
    if not accounts:
        return None, unavailable("no email accounts configured")
    if not name and len(accounts) > 1:
        names = ", ".join(repr(x.get("name")) for x in accounts)
        return None, err(
            f"multiple email accounts configured; pass `account` (one of: {names})",
            hint="The mailbox the message is in. For a new mail, ask which one when it is not clear.",
        )
    return None, err(f"account '{name}' not found",
                     hint="Use email.list_accounts to see the configured set.")


def _imap(account: dict) -> imaplib.IMAP4 | None:
    host = account.get("imap_host", "")
    port = int(account.get("imap_port", 993))
    user = account.get("user", "")
    pw = _decrypt(account.get("imap_password", ""))
    try:
        if account.get("imap_starttls"):
            conn = imaplib.IMAP4(host, port)
            conn.starttls()
        else:
            conn = imaplib.IMAP4_SSL(host, port) if port == 993 else imaplib.IMAP4(host, port)
        conn.login(user, pw)
        return conn
    except Exception as e:
        audit("email", "imap_error", account=account.get("name"), error=str(e))
        return None


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------

def t_list_accounts(_args: dict) -> dict:
    accounts = []
    for a in _accounts():
        role = "agent_mailbox" if a.get("agent_mailbox") else "owner_inbox"
        accounts.append({
            "name": a.get("name"),
            "user": a.get("user"),
            "role": role,
        })
    sender = system_sender(_accounts())
    return ok(accounts=accounts, total=len(accounts),
              send_direct_enabled=SEND_DIRECT_ENABLED,
              owner_email=OWNER_EMAIL or None,
              send_owner_from=sender.get("user") if sender else None)


_APP_PART_RE = re.compile(
    r'"application"\s+"[^"]+"\s+\(([^)]*)\)', re.IGNORECASE)
_ATTACH_DISP_RE = re.compile(
    r'\(\s*"attachment"\s+\(([^)]*)\)', re.IGNORECASE)
_NAME_PARAM_RE = re.compile(
    r'"(?:name|filename)"\s+"([^"]+)"', re.IGNORECASE)


def _hdr(value: str | None) -> str:
    if not value:
        return ""
    try:
        return str(make_header(decode_header(value)))
    except Exception:
        return value


def _uid_bytes(uid) -> bytes:
    if isinstance(uid, (bytes, bytearray)):
        return bytes(uid)
    return str(uid).encode()


def _uid_str(uid) -> str:
    if isinstance(uid, (bytes, bytearray)):
        return uid.decode()
    return str(uid)


def _fetch_literal(data) -> bytes | None:
    if not data or not data[0]:
        return None
    item = data[0]
    if isinstance(item, tuple) and len(item) >= 2:
        payload = item[1]
        return bytes(payload) if isinstance(payload, (bytes, bytearray)) else None
    return None


def _imap_payload(data) -> bytes:
    if not data or not data[0]:
        return b""
    item = data[0]
    if isinstance(item, tuple):
        return b"".join(x for x in item if isinstance(x, (bytes, bytearray)))
    if isinstance(item, (bytes, bytearray)):
        return bytes(item)
    return b""


def _filenames_from_structure(struct: bytes | str) -> list[str]:
    """Filenames from application/* parts and disposition=attachment.

    Skips HTML-embedded images (image/* + inline). Duplicate name/filename
    params on the same part are collapsed.
    """
    text = struct.decode("utf-8", "replace") if isinstance(struct, (bytes, bytearray)) else str(struct)
    names: list[str] = []
    seen: set[str] = set()
    chunks = [m.group(1) for m in _APP_PART_RE.finditer(text)]
    chunks.extend(m.group(1) for m in _ATTACH_DISP_RE.finditer(text))
    for chunk in chunks:
        for name in _NAME_PARAM_RE.findall(chunk):
            key = name.lower()
            if name and key not in seen:
                seen.add(key)
                names.append(name)
    return names


def _structure_has_attachments(struct: bytes | str) -> bool:
    """True if IMAP BODYSTRUCTURE describes a real file (PDF, etc.).

    Apple Mail forwards invoices as application/pdf with disposition INLINE,
    so we cannot key only on ATTACHMENT. RFC822.HEADER is not enough: the
    MIME parts live in the body, and a headers-only parse always looks empty.
    """
    if _filenames_from_structure(struct):
        return True
    text = struct.decode("utf-8", "replace") if isinstance(struct, (bytes, bytearray)) else str(struct)
    s = text.lower()
    return '"application"' in s or '("attachment"' in s


def _summarise(msg_bytes: bytes, uid: str, has_attachments: bool | None = None,
               attachments: list[dict] | None = None) -> dict:
    msg = email.message_from_bytes(msg_bytes)
    received = ""
    if msg.get("Date"):
        try:
            received = parsedate_to_datetime(msg["Date"]).isoformat()
        except (TypeError, ValueError):
            pass
    if attachments is None:
        attachments = [{"filename": n} for _, n, _ in _attachment_catalog(msg)]
    if has_attachments is None:
        has_attachments = bool(attachments)
    return {
        "id": uid,
        "from": _hdr(msg.get("From", "")),
        "to": _hdr(msg.get("To", "")),
        "subject": _hdr(msg.get("Subject", "")),
        "received": received,
        "has_attachments": bool(has_attachments),
        "attachments": attachments,
    }


def _uid_search(conn, *criteria) -> list[bytes]:
    rc, ids = conn.uid("SEARCH", *criteria)
    if rc != "OK" or not ids or not ids[0]:
        return []
    return ids[0].split()


def _find(conn, key: str, query: str) -> list[bytes]:
    """UID SEARCH for text, which may hold quotes and umlauts."""
    if query.isascii():
        quoted = query.replace("\\", "\\\\").replace('"', '\\"')
        return _uid_search(conn, key, f'"{quoted}"')
    conn.literal = query.encode()  # imaplib sends it as the last argument
    return _uid_search(conn, "CHARSET", "UTF-8", key)


def _special_folder(conn, use: str) -> str:
    """The folder the server marks as `use` (RFC 6154), or "". Gmail names its
    folders in the owner's language."""
    for row in conn.list()[1] or []:
        m = re.match(rb'\(([^)]*)\) (?:"[^"]*"|NIL) (.+)$', row) if isinstance(row, bytes) else None
        if m and use.lower().encode() in m.group(1).lower().split():
            return m.group(2).decode()
    return ""


def _open(conn, account: dict, readonly: bool = False) -> bool:
    """Select the folder that message ids belong to: the inbox, or the owner's
    whole Gmail (True), so that archived mail is found too. An agent mailbox
    stays with the inbox, where the watcher takes its ids from."""
    whole = (_special_folder(conn, r"\All") if account.get("imap_host") == GMAIL
             and not account.get("agent_mailbox") else "")
    conn.select(whole or "INBOX", readonly=readonly)
    return bool(whole)


def _peek_message(conn, uid):
    rc, data = conn.uid("FETCH", _uid_bytes(uid), "(BODY.PEEK[])")
    raw = _fetch_literal(data) if rc == "OK" else None
    if not raw:
        return None
    return email.message_from_bytes(raw)


def _mark_seen(conn, uid) -> None:
    """Explicit \\Seen. Yahoo FETCH RFC822 does not reliably set it."""
    conn.uid("STORE", _uid_bytes(uid), "+FLAGS", r"(\Seen)")


def _list_from_imap(conn, uids: list) -> list[dict]:
    out = []
    for uid in reversed(uids):
        rc, data = conn.uid("FETCH", uid, "(BODY.PEEK[HEADER])")
        header = _fetch_literal(data) if rc == "OK" else None
        if not header:
            continue
        rc_s, sdata = conn.uid("FETCH", uid, "(BODYSTRUCTURE)")
        struct = _imap_payload(sdata) if rc_s == "OK" else b""
        names = _filenames_from_structure(struct)
        out.append(_summarise(
            header, _uid_str(uid),
            has_attachments=_structure_has_attachments(struct),
            attachments=[{"filename": n} for n in names],
        ))
    return out


def _read_mailboxes(args: dict, limit: int, find) -> dict:
    """The newest messages that `find` returns: of one mailbox, or of all when
    the agent names none. Then every message says which mailbox it is in."""
    accounts = _accounts()
    several = len(accounts) > 1 and not (args.get("account") or "").strip()
    if not several:
        acc, ebody = _account_or_err(args)
        if ebody is not None:
            return ebody
        accounts = [acc]
    out, failed = [], []
    for acc in accounts:
        conn = _imap(acc)
        if not conn:
            failed.append(acc["name"])
            continue
        try:
            rows = _list_from_imap(conn, (find(conn, _open(conn, acc, readonly=True)) or [])[-limit:])
            out += [{"account": acc["name"], **m} for m in rows] if several else rows
        except (imaplib.IMAP4.error, OSError):
            if not several:
                raise
            failed.append(acc["name"])
        finally:
            try:
                conn.logout()
            except Exception:
                pass
    if len(failed) == len(accounts):
        return unavailable(f"could not connect to IMAP for {', '.join(map(repr, failed))}")
    return ok(messages=out, total=len(out), **({} if several else {"account": accounts[0]["name"]}),
              **({"could_not_read": failed} if failed else {}))


def t_list_unread(args: dict) -> dict:
    return _read_mailboxes(args, int(args.get("limit") or 20), lambda conn, gmail: (
        _find(conn, "X-GM-RAW", "in:inbox is:unread") if gmail else _uid_search(conn, "UNSEEN")))


def t_search(args: dict) -> dict:
    query = args.get("query") or ""
    if not query:
        return err("query is required")
    # IMAP TEXT search — matches headers + body; returns UIDs only.
    return _read_mailboxes(args, int(args.get("limit") or 30), lambda conn, gmail: (
        _find(conn, "X-GM-RAW" if gmail else "TEXT", query)))


def _decode_part_text(part) -> str:
    try:
        return (part.get_payload(decode=True) or b"").decode(
            part.get_content_charset() or "utf-8", "replace")
    except Exception:
        payload = part.get_payload()
        return payload if isinstance(payload, str) else ""


def _message_body(msg) -> str:
    """Plaintext if present, otherwise HTML. Skip file parts."""
    plain, html = "", ""
    if msg.is_multipart():
        for part in msg.walk():
            ctype = part.get_content_type()
            if ctype == "text/plain" and not plain:
                if (part.get_content_disposition() or "").lower() == "attachment":
                    continue
                plain = _decode_part_text(part)
            elif ctype == "text/html" and not html:
                if (part.get_content_disposition() or "").lower() == "attachment":
                    continue
                html = _decode_part_text(part)
        return plain or html
    try:
        return msg.get_payload(decode=True).decode(msg.get_content_charset() or "utf-8", "replace")
    except Exception:
        payload = msg.get_payload()
        return payload if isinstance(payload, str) else ""


def t_fetch(args: dict) -> dict:
    acc, ebody = _account_or_err(args)
    if ebody is not None:
        return ebody
    name = acc["name"]
    msg_id = args.get("id") or ""
    confirm = args.get("confirmation_token")
    chat_id = args.get("_chat_id")
    if not msg_id:
        return err("id is required")
    summary = f"Email: read full body of message {msg_id} from account '{name}'"
    if not confirm:
        action_id = Consent.issue("email", summary,
                                  {"account": name, "id": msg_id},
                                  chat_id)
        return consent_required(action_id, summary)
    redeemed = Consent.verify(confirm, "email", chat_id)
    if not redeemed:
        return err("confirmation_token invalid or expired")
    acc = _pick_account(redeemed["account"])
    if not acc:
        return err("account not found")
    conn = _imap(acc)
    if not conn:
        return unavailable("could not connect to IMAP")
    try:
        _open(conn, acc)
        msg = _peek_message(conn, redeemed["id"])
        if msg is None:
            return err("message not found")
        body = _message_body(msg)
        parts = _attachment_catalog(msg)
        _mark_seen(conn, redeemed["id"])
        audit("email", "fetch", account=redeemed["account"], id=redeemed["id"])
        return ok(
            id=redeemed["id"],
            from_=_hdr(msg.get("From", "")),
            to=_hdr(msg.get("To", "")),
            subject=_hdr(msg.get("Subject", "")),
            received=msg.get("Date", ""),
            body=body[:50_000],  # hard cap to keep token usage sane
            truncated=len(body) > 50_000,
            attachments=[{"filename": n, "size": len(b)} for _, n, b in parts],
        )
    finally:
        try:
            conn.logout()
        except Exception:
            pass


def _is_keepable(part) -> bool:
    """True for real file parts, including Apple Mail inline PDFs.

    HTML-embedded images (inline / CID) are skipped; application/* and
    other named non-body parts are kept even when disposition is inline.
    """
    if part.get_content_maintype() == "multipart":
        return False
    ctype = part.get_content_type()
    if ctype in ("text/plain", "text/html"):
        return False
    disp = (part.get_content_disposition() or "").lower()
    if disp == "attachment":
        return True
    if ctype.startswith("image/"):
        return False
    if part.get_content_maintype() == "application":
        return True
    return bool(part.get_filename())


def _attachment_catalog(msg) -> list[tuple[object, str, bytes]]:
    """Keepable parts as (part, filename, decoded bytes)."""
    out = []
    for part in msg.walk():
        if not _is_keepable(part):
            continue
        try:
            body = part.get_payload(decode=True) or b""
        except Exception:
            body = b""
        name = part.get_filename() or "attachment"
        out.append((part, name, body))
    return out


def _sniff_mime(head: bytes, declared: str, filename: str) -> str:
    head = head or b""
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith(b"\x89PNG"):
        return "image/png"
    if head.startswith(b"%PDF"):
        return "application/pdf"
    ctype = (declared or "").split(";", 1)[0].strip().lower()
    if ctype and ctype not in ("application/octet-stream",):
        return ctype
    ext = (filename or "").rsplit(".", 1)[-1].lower() if "." in (filename or "") else ""
    return {
        "jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png",
        "pdf": "application/pdf", "gif": "image/gif", "webp": "image/webp",
        "txt": "text/plain", "csv": "text/csv",
        "doc": "application/msword",
        "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    }.get(ext, "application/octet-stream")


def _media_dir() -> str:
    return os.environ.get(
        "HOMEBRAIN_EMAIL_MEDIA_DIR",
        os.path.expanduser("~/.openclaw/media/email"),
    )


def _agent_media_path(path: str) -> str:
    ws = os.environ.get(
        "HOMEBRAIN_OPENCLAW_WORKSPACE",
        os.path.expanduser("~/.openclaw/workspace"),
    )
    try:
        rel = os.path.relpath(path, ws)
    except ValueError:
        return path
    if rel.startswith(".."):
        return path
    return rel


def _safe_basename(name: str) -> str:
    seg = (name or "").rstrip("/").rsplit("/", 1)[-1]
    cleaned = "".join(c if (c.isalnum() or c in "._-") else "_" for c in seg)
    return (cleaned[:120] or "attachment")


def _prune_media(dest_dir: str, ttl: int = 86400) -> None:
    try:
        names = os.listdir(dest_dir)
    except OSError:
        return
    cutoff = time.time() - ttl
    for name in names:
        fp = os.path.join(dest_dir, name)
        try:
            if os.path.isfile(fp) and os.path.getmtime(fp) < cutoff:
                os.remove(fp)
        except OSError:
            continue


def t_attachment(args: dict) -> dict:
    """Save one email attachment onto this box for the message tool."""
    acc, ebody = _account_or_err(args)
    if ebody is not None:
        return ebody
    name = acc["name"]
    msg_id = (args.get("id") or "").strip()
    filename = (args.get("filename") or "").strip() or None
    confirm = args.get("confirmation_token")
    chat_id = args.get("_chat_id")
    if not msg_id:
        return err("id is required")
    summary = f"Email: fetch attachment from message {msg_id} on '{name}'"
    if filename:
        summary += f" ({filename})"
    if not confirm:
        action_id = Consent.issue("email", summary,
                                  {"account": name, "id": msg_id,
                                   "filename": filename},
                                  chat_id)
        return consent_required(action_id, summary)
    redeemed = Consent.verify(confirm, "email", chat_id)
    if not redeemed:
        return err("confirmation_token invalid or expired")
    acc = _pick_account(redeemed["account"])
    if not acc:
        return err("account not found")
    want = redeemed.get("filename") or filename
    conn = _imap(acc)
    if not conn:
        return unavailable("could not connect to IMAP")
    try:
        _open(conn, acc)
        msg = _peek_message(conn, redeemed["id"])
        if msg is None:
            return err("message not found")
        parts = _attachment_catalog(msg)
        catalog = [{"filename": n, "size": len(body)} for _, n, body in parts]
        if not parts:
            audit("email", "attachment.none", account=redeemed["account"],
                  id=redeemed["id"])
            return err("no attachments")
        chosen = None
        if want:
            needle = want.lower()
            matches = [(p, n, b) for p, n, b in parts if needle in n.lower()]
            if not matches:
                return err("attachment not found", attachments=catalog)
            chosen = matches[0]
        elif len(parts) == 1:
            chosen = parts[0]
        else:
            return ok(id=redeemed["id"], attachments=catalog,
                      hint="Several attachments; call again with filename.")
        _part, fname, body = chosen
        if len(body) > MAX_ATTACHMENT_BYTES:
            audit("email", "attachment.too_large", account=redeemed["account"],
                  id=redeemed["id"], filename=fname, bytes=len(body))
            return err(
                f"file is {len(body)} bytes (cap {MAX_ATTACHMENT_BYTES})",
                filename=fname,
            )
        if not body:
            return err("attachment is empty", filename=fname)
        dest_dir = _media_dir()
        try:
            os.makedirs(dest_dir, exist_ok=True)
            try:
                os.chmod(dest_dir, 0o700)
            except OSError:
                pass
        except OSError:
            return err("could not write file to the OpenClaw workspace")
        dest = os.path.join(dest_dir, f"{int(time.time())}_{_safe_basename(fname)}")
        try:
            fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                os.write(fd, body)
            finally:
                os.close(fd)
        except OSError:
            return err("could not write file to the OpenClaw workspace")
        mime = _sniff_mime(body[:64], _part.get_content_type(), fname)
        try:
            _prune_media(dest_dir)
        except OSError:
            pass
        _mark_seen(conn, redeemed["id"])
        audit("email", "attachment", account=redeemed["account"],
              id=redeemed["id"], filename=fname, bytes=len(body))
        return ok(
            account=redeemed["account"],
            id=redeemed["id"],
            path=dest,
            media=_agent_media_path(dest),
            filename=_safe_basename(fname),
            mime_type=mime,
            size=len(body),
            hint=_SEND_FILE_HINT,
        )
    finally:
        try:
            conn.logout()
        except Exception:
            pass


def _outgoing(acc: dict, args: dict) -> tuple[dict, str]:
    """What draft and send_direct write: (fields, ""), or ({}, why not). With
    reply_to_id it joins that conversation, and to and subject come from it."""
    out = {k: args.get(k) or "" for k in ("to", "subject", "body")}
    if args.get("reply_to_id"):
        conn = _imap(acc)
        if not conn:
            return {}, "could not connect to IMAP"
        try:
            _open(conn, acc, readonly=True)
            original = _peek_message(conn, args["reply_to_id"])
        finally:
            try:
                conn.logout()
            except Exception:
                pass
        if original is None:
            return {}, "the message to reply to was not found"

        def header(name: str) -> str:
            return " ".join(_hdr(original.get(name, "")).split())
        subject = header("Subject")
        out["to"] = out["to"] or header("Reply-To") or header("From")
        out["subject"] = out["subject"] or (
            subject if subject.lower().startswith(("re:", "aw:")) else f"Re: {subject}")
        out["in_reply_to"] = header("Message-ID")
        out["references"] = f"{header('References')} {header('Message-ID')}".strip()
    if not all([out["to"], out["subject"]]):
        return {}, "to and subject are required, or reply_to_id"
    return out, ""


def _message(account: dict, fields: dict) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = account.get("user", "")
    msg["To"] = fields["to"]
    msg["Subject"] = fields["subject"]
    if fields.get("in_reply_to"):
        msg["In-Reply-To"] = fields["in_reply_to"]
        msg["References"] = fields["references"]
    msg.set_content(fields["body"])
    return msg


def _save_draft(account: dict, msg: EmailMessage) -> tuple[bool, str]:
    """Append a message to the IMAP Drafts folder. Returns (ok, info)."""
    conn = _imap(account)
    if not conn:
        return False, "could not connect to IMAP"
    try:
        drafts_folder = (_special_folder(conn, r"\Drafts")
                         or account.get("drafts_folder") or "Drafts")
        rc, _ = conn.append(drafts_folder, r"\Draft", None, msg.as_bytes())
        return rc == "OK", drafts_folder
    finally:
        try:
            conn.logout()
        except Exception:
            pass


def t_draft(args: dict) -> dict:
    acc, ebody = _account_or_err(args)
    if ebody is not None:
        return ebody
    name = acc["name"]
    confirm = args.get("confirmation_token")
    chat_id = args.get("_chat_id")
    if acc.get("imap_host") == AGENTMAIL:  # its Drafts folder always reads as empty
        return err(f"'{name}' keeps no drafts",
                   hint="Show the text to the owner here, or send it.")
    if not confirm:
        fields, problem = _outgoing(acc, args)
        if problem:
            return err(problem)
        summary = f"Email: create DRAFT to {fields['to']} via '{name}', subject '{fields['subject']}'"
        action_id = Consent.issue("email", summary, {"account": name, **fields},
                                  chat_id)
        return consent_required(action_id, summary)
    redeemed = Consent.verify(confirm, "email", chat_id)
    if not redeemed:
        return err("confirmation_token invalid or expired")
    acc = _pick_account(redeemed["account"])
    if not acc:
        return err("account not found")
    saved, info = _save_draft(acc, _message(acc, redeemed))
    if not saved:
        return err(f"draft creation failed: {info}")
    audit("email", "draft", account=redeemed["account"],
          to=redeemed["to"], subject=redeemed["subject"])
    return ok(folder=info, account=redeemed["account"],
              to=redeemed["to"], subject=redeemed["subject"])


def t_send_direct(args: dict) -> dict:
    if not SEND_DIRECT_ENABLED:
        return err(
            "email.send_direct is disabled",
            hint=("email.setup allow_sending" if PERSON else "homebrain.settings email_send_direct") + " turns it on.",
        )
    acc, ebody = _account_or_err(args)
    if ebody is not None:
        return ebody
    name = acc["name"]
    confirm = args.get("confirmation_token")
    chat_id = args.get("_chat_id")
    if not confirm:
        fields, problem = _outgoing(acc, args)
        if problem:
            return err(problem)
        summary = f"Email: SEND to {fields['to']} via '{name}', subject '{fields['subject']}'"
        action_id = Consent.issue("email", summary, {"account": name, **fields},
                                  chat_id, ttl=120)  # extra time for sends
        return consent_required(action_id, summary)
    redeemed = Consent.verify(confirm, "email", chat_id)
    if not redeemed:
        return err("confirmation_token invalid or expired")
    acc = _pick_account(redeemed["account"])
    if not acc:
        return err("account not found")

    smtp_pw = _decrypt(acc.get("smtp_password", "") or acc.get("imap_password", ""))
    try:
        smtp_send(acc, smtp_pw, _message(acc, redeemed))
    except Exception as e:
        audit("email", "send.fail", account=redeemed["account"],
              to=redeemed["to"], error=str(e))
        return err(f"send failed: {e}")
    audit("email", "send", account=redeemed["account"],
          to=redeemed["to"], subject=redeemed["subject"])
    return ok(sent=True, account=redeemed["account"], to=redeemed["to"])


def t_send_owner(args: dict) -> dict:
    # No `to` and no `account`: the recipient is the dashboard's owner
    # address and the sender is the system sender, so a prompt-injected turn
    # cannot point this at anyone else. That is why it is not behind the
    # send_direct toggle.
    if not OWNER_EMAIL:
        return unavailable("No owner email is set. "
                           "homebrain.settings email_owner sets it.")
    subject = args.get("subject") or ""
    body = args.get("body") or ""
    confirm = args.get("confirmation_token")
    chat_id = args.get("_chat_id")
    if not subject:
        return err("subject is required")
    summary = f"Email: SEND to the owner ({OWNER_EMAIL}), subject '{subject}'"
    if not confirm:
        action_id = Consent.issue("email", summary,
                                  {"subject": subject, "body": body}, chat_id)
        return consent_required(action_id, summary)
    redeemed = Consent.verify(confirm, "email", chat_id)
    if not redeemed:
        return err("confirmation_token invalid or expired")
    acc = system_sender(_accounts())
    if not acc:
        return unavailable("no connected email account can send")

    msg = EmailMessage()
    msg["From"] = acc.get("user", "")
    msg["To"] = OWNER_EMAIL
    msg["Subject"] = redeemed["subject"]
    msg.set_content(redeemed["body"])
    try:
        smtp_send(acc, _decrypt(acc.get("smtp_password", "") or acc.get("imap_password", "")), msg)
    except Exception as e:
        audit("email", "send_owner.fail", account=acc.get("name"), error=str(e))
        return err(f"send failed: {e}")
    audit("email", "send_owner", account=acc.get("name"), subject=redeemed["subject"])
    return ok(sent=True, account=acc.get("name"), to=OWNER_EMAIL)


def t_archive(args: dict) -> dict:
    acc, ebody = _account_or_err(args)
    if ebody is not None:
        return ebody
    name = acc["name"]
    msg_id = args.get("id") or ""
    confirm = args.get("confirmation_token")
    chat_id = args.get("_chat_id")
    if not msg_id:
        return err("id is required")
    summary = f"Email: archive message {msg_id} on account '{name}'"
    if not confirm:
        action_id = Consent.issue("email", summary,
                                  {"account": name, "id": msg_id},
                                  chat_id)
        return consent_required(action_id, summary)
    redeemed = Consent.verify(confirm, "email", chat_id)
    if not redeemed:
        return err("confirmation_token invalid or expired")
    redeem_acc = _pick_account(redeemed["account"])
    if not redeem_acc:
        return err("account not found")
    conn = _imap(redeem_acc)
    if not conn:
        return unavailable("could not connect to IMAP")
    try:
        gmail = _open(conn, redeem_acc)
        archive = redeem_acc.get("archive_folder") or "Archive"
        if not gmail:
            try:
                conn.create(archive)
            except Exception:
                pass
        uid = _uid_bytes(redeemed["id"])
        if gmail:  # there, archived means: without the inbox label
            archive = "All Mail"
            conn.uid("STORE", uid, "+FLAGS", r"(\Seen)")
            if conn.uid("STORE", uid, "-X-GM-LABELS", r"(\Inbox)")[0] != "OK":
                return err("the server did not archive the message")
        elif redeem_acc.get("imap_host") == AGENTMAIL:  # a deleted copy takes the original to Trash
            conn.uid("STORE", uid, "+FLAGS", r"(\Seen)")
            if conn.uid("MOVE", uid, archive)[0] != "OK":
                return err("the server did not move the message")
        else:
            conn.uid("COPY", uid, archive)
            conn.uid("STORE", uid, "+FLAGS", r"(\Deleted \Seen)")
            conn.expunge()
        audit("email", "archive", account=redeemed["account"], id=redeemed["id"])
        return ok(archived=True, folder=archive)
    finally:
        try:
            conn.logout()
        except Exception:
            pass


def t_flag(args: dict) -> dict:
    acc, ebody = _account_or_err(args)
    if ebody is not None:
        return ebody
    name = acc["name"]
    msg_id = args.get("id") or ""
    remove = bool(args.get("remove", False))
    confirm = args.get("confirmation_token")
    chat_id = args.get("_chat_id")
    if not msg_id:
        return err("id is required")
    action = "unflag" if remove else "flag"
    summary = f"Email: {action} message {msg_id} on account '{name}'"
    if not confirm:
        action_id = Consent.issue("email", summary,
                                  {"account": name, "id": msg_id,
                                   "remove": remove}, chat_id)
        return consent_required(action_id, summary)
    redeemed = Consent.verify(confirm, "email", chat_id)
    if not redeemed:
        return err("confirmation_token invalid or expired")
    redeem_acc = _pick_account(redeemed["account"])
    if not redeem_acc:
        return err("account not found")
    conn = _imap(redeem_acc)
    if not conn:
        return unavailable("could not connect to IMAP")
    try:
        _open(conn, redeem_acc)
        op = "-FLAGS" if redeemed.get("remove") else "+FLAGS"
        conn.uid("STORE", _uid_bytes(redeemed["id"]), op, r"(\Flagged)")
        audit("email", "flag", account=redeemed["account"],
              id=redeemed["id"], remove=redeemed.get("remove", False))
        return ok(flagged=not redeemed.get("remove"), id=redeemed["id"])
    finally:
        try:
            conn.logout()
        except Exception:
            pass


def t_setup(args: dict) -> dict:
    """The email settings of one household member. They have no dashboard, and
    their agent has no homebrain.settings, so this runs its email actions, always
    for this person."""
    do, address = args.get("do"), (args.get("address") or "").strip()
    gmail = args.get("imap_host") == GMAIL or address.lower().endswith(("@gmail.com", "@googlemail.com"))
    if do == "connect" and not (address and args.get("password")):
        return err("address and password are required",
                   hint="Gmail needs an app password: they turn on 2-Step Verification, make one at "
                        "https://myaccount.google.com/apppasswords and send it here. Each Gmail has its own. Other providers have "
                        "app passwords too, and also need imap_host and smtp_host.")
    if do == "connect" and not gmail and not (args.get("imap_host") and args.get("smtp_host")):
        return err("imap_host and smtp_host are required for this provider")
    names = [a.get("name") for a in _accounts() if address.lower() in ("", (a.get("user") or "").lower())]
    if do == "disconnect" and len(names) != 1:
        return err("address must be one of the connected ones", accounts=[a.get("user") for a in _accounts()])
    action = {
        "connect": ("email_add", {"user": address, "password": args.get("password"), "agent_mailbox": False,
                                  "imap_host": args.get("imap_host") or "", "smtp_host": args.get("smtp_host") or ""}),
        "disconnect": ("email_remove", {"name": names[0] if names else ""}),
        "allow_sending": ("email_send_direct", {"enabled": bool(args.get("enabled", True))}),
        "new_address": ("email_create", {"owner_email": address}),
        "code": ("email_create_confirm", {"code": str(args.get("code") or "")}),
    }.get(do)
    if not action:
        return err("do must be connect, disconnect, allow_sending, new_address or code")
    name, values = action
    try:
        with open(os.environ["HOMEBRAIN_SELF_TOKEN_FILE"]) as f:
            token = f.read().strip()
        req = urllib.request.Request(
            os.environ["HOMEBRAIN_BASE_URL"] + "/api/integrations/self/settings",
            json.dumps({"name": name, "values": {**values, "person": PERSON}}).encode(),
            {"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=120) as r:
            body = json.load(r)
    except urllib.error.HTTPError as e:
        audit("email", "setup", do=do, person=PERSON, status=e.code)
        try:
            return err(json.load(e).get("error") or f"HTTP {e.code}")
        except ValueError:
            return err(f"HTTP {e.code}")
    except (OSError, KeyError, ValueError) as e:
        return unavailable(f"HomeBrain did not answer: {e}")
    audit("email", "setup", do=do, person=PERSON, status=200)
    if do in ("connect", "code"):
        body["hint"] = "Your email tools are there from their next message on."
    return ok(**body)


SETUP_TOOL = {
    "name": "email.setup",
    "description": "Set up this person's email for you, when they ask. Works for their own mailbox, like Gmail, and "
                   "for an address of your own.",
    "inputSchema": {"type": "object",
                    "properties": {
                        "do": {"type": "string",
                               "enum": ["connect", "disconnect", "allow_sending", "new_address", "code"],
                               "description": "connect: a mailbox of theirs; they can have several. new_address: one for you at AgentMail, a US "
                                              "company that can read its mail, so tell them first; they get a "
                                              "6-digit code for `code`. allow_sending: else you only write drafts."},
                        "address": {"type": "string", "description": "their own email address"},
                        "password": {"type": "string", "description": "app password, for connect"},
                        "imap_host": {"type": "string", "description": "not for Gmail"},
                        "smtp_host": {"type": "string", "description": "not for Gmail"},
                        "code": {"type": "string"},
                        "enabled": {"type": "boolean", "description": "for allow_sending"},
                    },
                    "required": ["do"]}}


TOOLS = [
    {"name": "email.list_accounts",
     "description": (
         "Your mailboxes (role=agent_mailbox), owner inboxes you may "
         "operate (role=owner_inbox), and owner_email, which "
         "email.send_owner reaches. Never credentials."
     ),
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "email.list_unread",
     "description": (
         "Unread headers by IMAP UID, of all mailboxes or one account. "
         "Includes filenames; inline PDFs count. Does not mark seen."
     ),
     "inputSchema": {"type": "object",
                     "properties": {"account": {"type": "string"},
                                    "limit": {"type": "integer"}}}},
    {"name": "email.search",
     "description": (
         "Search all mailboxes or one account; IMAP UID + filenames. Not marked "
         "seen. Gmail: archived mail too, and its words: from:anna older_than:1y."
     ),
     "inputSchema": {"type": "object",
                     "properties": {"account": {"type": "string"},
                                    "query": {"type": "string"},
                                    "limit": {"type": "integer"}},
                     "required": ["query"]}},
    {"name": "email.fetch",
     "description": (
         "Body by IMAP UID (plain, else HTML). Lists filenames. Marks seen."
     ),
     "inputSchema": {"type": "object",
                     "properties": {"account": {"type": "string"},
                                    "id": {"type": "string"},
                                    "confirmation_token": {"type": "string"}},
                     "required": ["id"]}},
    {"name": "email.attachment",
     "description": (
         "Save one file by IMAP UID, including inline PDFs. Returns media=. "
         "Several: pass filename. Marks seen when a file is saved."
     ),
     "inputSchema": {"type": "object",
                     "properties": {
                         "id": {"type": "string"},
                         "filename": {"type": "string",
                                      "description": "Substring of the attachment name."},
                         "account": {"type": "string"},
                         "confirmation_token": {"type": "string"},
                     },
                     "required": ["id"]}},
    {"name": "email.draft",
     "description": "Create a DRAFT (never sends). To answer a mail, pass reply_to_id.",
     "inputSchema": {"type": "object",
                     "properties": {"account": {"type": "string"},
                                    "reply_to_id": {"type": "string",
                                                    "description": "id of the mail you answer; to and subject then come from it"},
                                    "to": {"type": "string"},
                                    "subject": {"type": "string"},
                                    "body": {"type": "string"},
                                    "confirmation_token": {"type": "string"}},
                     "required": ["body"]}},
    {"name": "email.send_direct",
     "description": "Send a message now. To answer a mail, pass reply_to_id. homebrain.settings email_send_direct turns this on or off.",
     "inputSchema": {"type": "object",
                     "properties": {"account": {"type": "string"},
                                    "reply_to_id": {"type": "string",
                                                    "description": "id of the mail you answer; to and subject then come from it"},
                                    "to": {"type": "string"},
                                    "subject": {"type": "string"},
                                    "body": {"type": "string"},
                                    "confirmation_token": {"type": "string"}},
                     "required": ["body"]}},
    {"name": "email.send_owner",
     "description": (
         "Email the owner now, from your mailbox, at the address set in the "
         "dashboard. Works while send_direct is off. For mail the owner asked for."
     ),
     "inputSchema": {"type": "object",
                     "properties": {"subject": {"type": "string"},
                                    "body": {"type": "string"},
                                    "confirmation_token": {"type": "string"}},
                     "required": ["subject"]}},
    {"name": "email.archive",
     "description": "Archive a message (mark seen + move to Archive folder).",
     "inputSchema": {"type": "object",
                     "properties": {"account": {"type": "string"},
                                    "id": {"type": "string"},
                                    "confirmation_token": {"type": "string"}},
                     "required": ["id"]}},
    {"name": "email.flag",
     "description": "Flag or unflag a message (IMAP \\Flagged).",
     "inputSchema": {"type": "object",
                     "properties": {"account": {"type": "string"},
                                    "id": {"type": "string"},
                                    "remove": {"type": "boolean",
                                               "description": "true to unflag (default false)"},
                                    "confirmation_token": {"type": "string"}},
                     "required": ["id"]}},
]


if PERSON:
    TOOLS = [SETUP_TOOL, *(TOOLS if _accounts() else [])]

DISPATCH = {
    **({"email.setup": t_setup} if PERSON else {}),
    "email.list_accounts": t_list_accounts,
    "email.list_unread": t_list_unread,
    "email.search": t_search,
    "email.fetch": t_fetch,
    "email.attachment": t_attachment,
    "email.draft": t_draft,
    "email.send_direct": t_send_direct,
    "email.send_owner": t_send_owner,
    "email.archive": t_archive,
    "email.flag": t_flag,
}


def dispatch(name: str, args: dict) -> dict:
    fn = DISPATCH.get(name)
    if not fn:
        return err(f"unknown tool: {name}")
    return fn(args)


if __name__ == "__main__":
    serve("homebrain-email", "0.4.0", TOOLS, dispatch)
