"""Settings -> Owner email -> Your Gmail: the agent works in the owner's mailbox.

Real dashboard in Chromium, real email MCP tools over a real IMAP connection.
The server is a stand-in for Gmail with German folder names; it answers BAD to
anything that Gmail would not understand. Run with requirements.txt, Playwright
and its Chromium browser installed.
"""
import email
import imaplib
import importlib.util
import json
import logging
import os
from pathlib import Path
import re
import socketserver
import sys
import tempfile
import threading
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

logging.basicConfig(level=logging.ERROR)
sandbox = tempfile.TemporaryDirectory()
root = Path(sandbox.name)
os.environ.update(INSTALL_DIR=str(root), HOMEBRAIN_STATE_DIR=str(root), HOMEBRAIN_HOME=str(root),
                  HOMEBRAIN_AUDIT_DIR=str(root / "audit"))
repo = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(repo / "src"))
import app as hb  # noqa: E402
import integrations as it  # noqa: E402

OWNER, APP_PASSWORD = "owner@gmail.com", "abcdefghijklmnop"
ALL, DRAFTS = '"[Google Mail]/Alle Nachrichten"', '"[Google Mail]/Entw&APw-rfe"'


def mail(sender, subject, body, message_id):
    return (f"From: {sender}\r\nTo: {OWNER}\r\nSubject: {subject}\r\nMessage-ID: {message_id}\r\n"
            f"Date: Fri, 25 Dec 2026 10:00:00 +0100\r\n\r\n{body}\r\n").encode()


class Gmail:
    user, password = OWNER, APP_PASSWORD
    # uid: [mail, flags, labels]. Mail 7 was archived long ago.
    mails = {7: [mail("Anna <anna@example.org>", "Boiler invoice", "240 euros", "<seven@example.org>"), {r"\Seen"}, set()],
             9: [mail("Bert <bert@example.org>", "Dinner?", "Friday at 7?", "<nine@example.org>"), set(), {r"\Inbox"}]}
    drafts, searches = [], []

    @classmethod
    def search(cls, words):
        """The part of Gmail's search that this test needs."""
        cls.searches.append(words)
        uids = set(cls.mails)
        for word in words.split():
            uids &= {u for u, (raw, flags, labels) in cls.mails.items()
                     if (r"\Inbox" in labels if word == "in:inbox"
                         else r"\Seen" not in flags if word == "is:unread"
                         else word.removeprefix("from:").encode().lower() in raw.lower())}
        return " ".join(map(str, sorted(uids)))


class Work(Gmail):
    user, password = "owner.work@gmail.com", "ponmlkjihgfedcba"
    mails = {9: [mail("Cleo <cleo@example.org>", "Boiler offer", "300 euros", "<work@example.org>"), set(), {r"\Inbox"}]}
    drafts, searches = [], []


class Imap(socketserver.StreamRequestHandler):
    def handle(self):
        self.wfile.write(b"* OK Gimap ready\r\n")
        selected = box = None
        while line := self.rfile.readline():
            literal = b""
            if size := re.search(rb"\{(\d+)\}\r\n$", line):
                self.wfile.write(b"+ go ahead\r\n")
                literal = self.rfile.read(int(size[1]))
                self.rfile.readline()
            tag, command = line.decode().rstrip().split(" ", 1)
            reply, out = "OK", b""
            number = re.match(r"UID (?:FETCH|STORE) (\d+) ", command)
            uid = box.mails.get(int(number[1])) if number else None
            if command == "CAPABILITY":
                out = b"* CAPABILITY IMAP4REV1 X-GM-EXT-1 UIDPLUS MOVE\r\n"
            elif command.startswith("LOGIN"):
                box = next((b for b in (Gmail, Work) if command == f'LOGIN {b.user} "{b.password}"'), None)
                if not box:
                    reply = "NO [AUTHENTICATIONFAILED] Invalid credentials"
            elif command.startswith("LIST"):
                out = (f'* LIST (\\HasNoChildren) "/" "INBOX"\r\n* LIST (\\All \\HasNoChildren) "/" {ALL}\r\n'
                       f'* LIST (\\Drafts \\HasNoChildren) "/" {DRAFTS}\r\n').encode()
            elif command in (f"SELECT {ALL}", f"EXAMINE {ALL}"):
                selected, out = ALL, b"* 2 EXISTS\r\n"
            elif command.startswith(f"APPEND {DRAFTS} "):
                box.drafts.append(email.message_from_bytes(literal))
            elif command == "LOGOUT":
                out = b"* BYE\r\n"
            elif selected != ALL:
                reply = "BAD wrong folder"
            elif m := re.fullmatch(r'UID SEARCH X-GM-RAW "(.*)"', command):
                out = f"* SEARCH {box.search(m[1])}\r\n".encode()
            elif re.fullmatch(r"UID SEARCH CHARSET UTF-8 X-GM-RAW \{\d+\}", command):
                out = f"* SEARCH {box.search(literal.decode())}\r\n".encode()
            elif number and not uid:
                pass  # Gmail answers OK, without a message
            elif uid and "BODY.PEEK[" in command:
                part = uid[0].split(b"\r\n\r\n")[0] + b"\r\n\r\n" if "HEADER" in command else uid[0]
                out = b"* 1 FETCH (UID %s BODY[] {%d}\r\n%s)\r\n" % (number[1].encode(), len(part), part)
            elif uid and "BODYSTRUCTURE" in command:
                out = b'* 1 FETCH (BODYSTRUCTURE ("TEXT" "PLAIN" NIL NIL NIL "7BIT" 9 1))\r\n'
            elif uid and (m := re.search(r"([+-])(FLAGS|X-GM-LABELS) \((.+)\)$", command)):
                change = uid[1 if m[2] == "FLAGS" else 2]
                (change.add if m[1] == "+" else change.discard)(m[3])
            else:
                reply = f"BAD {command}"
            self.wfile.write(out + f"{tag} {reply} done\r\n".encode())
            if command == "LOGOUT":
                return


socketserver.ThreadingTCPServer.allow_reuse_address = True
server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Imap)
server.daemon_threads = True
threading.Thread(target=server.serve_forever, daemon=True).start()


def connect(host, port, timeout=None):
    assert (host, port) == ("imap.gmail.com", 993)
    return imaplib.IMAP4("127.0.0.1", server.server_address[1])


imaplib.IMAP4_SSL = connect
hb.is_setup_complete = lambda: True
hb.has_gpu = lambda: True
hb.limiter.enabled = False
hb.activation.STATE_DIR = str(root)
hb.update_env_var = lambda key, value: (root / ".env").open("a").write(f"{key}={value}\n") > 0
(root / ".openclaw").mkdir()
(root / ".env").write_text(f"MASTER_PASSWORD=master-password\nNOTIFY_EMAIL={OWNER}\n")
client = hb.app.test_client()
with client.session_transaction() as session:
    session["authenticated"] = True


def serve(route):
    req = route.request
    path = urlsplit(req.url).path
    if path == "/" or path.startswith(("/static/", "/api/integrations/", "/api/channels/", "/api/activation")):
        result = client.open(path, method=req.method, json=req.post_data_json if req.method == "POST" else None)
        route.fulfill(status=result.status_code, content_type=result.content_type, body=result.data)
    else:
        route.fulfill(json={})


with sync_playwright() as pw:
    browser = pw.chromium.launch()
    page = browser.new_page(viewport={"width": 375, "height": 812})
    page.set_default_timeout(5000)
    page.route("**/*", serve)
    page.goto("https://homebrain.local/")
    page.locator('[data-tab="settings"]').click()
    page.locator("#owner-email-card > summary").click()
    page.get_by_text("Your Gmail…", exact=True).click()
    expect(page.locator("#em-gmail-user")).to_have_value(OWNER)
    page.locator("#em-gmail-pass").fill("my normal password")
    page.locator("#em-gmail-btn").click()
    expect(page.locator("#em-msg")).to_contain_text("needs an app password")
    assert not it._load_email_accounts()
    page.locator("#em-gmail-pass").fill("abcd efgh ijkl mnop")
    page.locator("#em-gmail-send").check()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.locator("#em-gmail-btn").click()
    expect(page.locator("#em-msg")).to_contain_text(f"{OWNER} is connected. Your agent can send mail from it.")
    expect(page.locator("#em-accounts")).to_contain_text("Owner inbox")
    expect(page.get_by_text("An address for your agent…", exact=True)).to_be_visible()
    [account] = it._load_email_accounts()
    assert account["agent_mailbox"] is False and APP_PASSWORD not in json.dumps(account)

    page.get_by_text("Your Gmail…", exact=True).click()
    expect(page.locator("#em-gmail-user")).to_have_value("")
    page.locator("#em-gmail-user").fill(Work.user)
    page.locator("#em-gmail-pass").fill(Work.password)
    page.locator("#em-gmail-btn").click()
    expect(page.locator("#em-msg")).to_contain_text(f"{Work.user} is connected")
    expect(page.locator("#em-accounts")).to_contain_text(Work.user)
    expect(page.locator("#em-accounts")).to_contain_text(OWNER)
    browser.close()

# The agent connects one in chat and does not say whose it is: the owner's.
it._save_email_accounts([])
added = client.post("/api/integrations/email/add", json={
    "user": OWNER, "password": APP_PASSWORD})
assert added.status_code == 200 and it._load_email_accounts()[0]["agent_mailbox"] is False

os.environ.update(it._spec_email()["env"])
assert os.environ["HOMEBRAIN_EMAIL_SEND_DIRECT"] == "true"
spec = importlib.util.spec_from_file_location("mcp_email", repo / "scripts/mcp-email.py")
tools = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tools)
sent = []
tools.smtp_send = lambda account, password, msg: sent.append((account["smtp_host"], password, msg))


def call(name, **args):
    result = tools.dispatch(f"email.{name}", args)
    if token := result.get("action_id"):
        result = tools.dispatch(f"email.{name}", {**args, "confirmation_token": token})
    return result


assert call("list_accounts")["accounts"] == [{"name": OWNER, "user": OWNER, "role": "owner_inbox"}]
assert [m["id"] for m in call("list_unread")["messages"]] == ["9"]
assert [m["id"] for m in call("search", query="from:anna boiler")["messages"]] == ["7"], "archived mail is found"
assert call("search", query="Müller")["messages"] == [] and Gmail.searches[-1] == "Müller"
assert call("fetch", id="7")["body"].strip() == "240 euros"

assert call("draft", reply_to_id="9", body="Yes.")["ok"], "a draft in the folder that Gmail calls Entwürfe"
[draft] = Gmail.drafts
assert (draft["To"], draft["Subject"], draft["In-Reply-To"]) == ("Bert <bert@example.org>", "Re: Dinner?", "<nine@example.org>")
assert call("send_direct", reply_to_id="9", body="See you on Friday.")["ok"]
[(host, password, answer)] = sent
assert (host, password, answer["From"], answer["References"]) == ("smtp.gmail.com", APP_PASSWORD, OWNER, "<nine@example.org>")
assert "not found" in call("send_direct", reply_to_id="8", body="x")["error"] and len(sent) == 1
assert "required" in call("draft", body="to nobody")["error"]

assert call("archive", id="9")["ok"] and call("flag", id="7")["ok"]
assert Gmail.mails[9][1:] == [{r"\Seen"}, set()] and r"\Flagged" in Gmail.mails[7][1], Gmail.mails
assert call("list_unread")["messages"] == []

# A second Gmail. The agent looks into both, and has to say which one it writes from.
assert client.post("/api/integrations/email/add", json={"user": Work.user, "password": Work.password}).status_code == 200
assert [(m["account"], m["id"]) for m in call("list_unread")["messages"]] == [(Work.user, "9")]
found = call("search", query="boiler")["messages"]
assert [(m["account"], m["id"]) for m in found] == [(OWNER, "7"), (Work.user, "9")], found
assert Work.user in call("fetch", id="9")["error"]
assert call("fetch", account=Work.user.upper(), id="9")["body"].strip() == "300 euros"
assert "which one" in call("draft", to="cleo@example.org", body="Hi")["hint"]
assert call("send_direct", account=Work.user, reply_to_id="9", body="Too much.")["ok"]
assert (sent[-1][1], sent[-1][2]["From"], sent[-1][2]["To"]) == (Work.password, Work.user, "Cleo <cleo@example.org>")

# Google ends app passwords when the Google password changes. One mailbox out does not hide the other.
Work.password = "zzzzyyyyxxxxwwww"
half = call("search", query="boiler")
assert [m["account"] for m in half["messages"]] == [OWNER] and half["could_not_read"] == [Work.user], half
again = client.post("/api/integrations/email/add", json={"user": Work.user, "password": "zzzz yyyy xxxx wwww"})
assert again.json == {"status": "updated"} and [a["user"] for a in it._load_email_accounts()] == [OWNER, Work.user]
assert len(call("search", query="boiler")["messages"]) == 2
print("PASS owner's Gmail")
