"""Settings -> Owner email -> An address for your agent: the box gets its agent an email address.

Real dashboard in Chromium, real email MCP tools; AgentMail's API and the mail
servers are stand-ins. Run with requirements.txt, Playwright and its Chromium
browser installed.
"""
import importlib.util
import json
import logging
import os
from pathlib import Path
import sys
import tempfile
import time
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
import mcp_common  # noqa: E402

hb.is_setup_complete = lambda: True
hb.has_gpu = lambda: True
hb.limiter.enabled = False
hb.activation.STATE_DIR = str(root)
(root / ".openclaw").mkdir()
(root / ".env").write_text("MASTER_PASSWORD=master-password\n")
OWNER, KEY, CODE = "owner@example.org", "am_us_secret", "012345"
calls, sent = [], []


class AgentMail:
    """https://www.agentmail.to/docs/api-reference/agent, as far as the box uses it."""
    RequestException = OSError

    @staticmethod
    def request(method, url, json, timeout, headers):
        path = url.removeprefix("https://api.agentmail.to/v0/")
        calls.append((path, json))
        reply, status = {"message": "Not found"}, 404
        if path == "agent/sign-up" and json["human_email"].startswith("reset"):
            reply, status = {"code": "already_exists", "message": "Organization already exists"}, 403
        elif path == "agent/sign-up" and len(calls) == 1:
            reply, status = {"code": "resource_taken", "message": "Inbox is taken"}, 403
        elif path == "agent/sign-up":
            reply, status = {"organization_id": "o", "inbox_id": json["username"] + "@agentmail.to", "api_key": KEY}, 200
        elif path == "agent/verify" and headers["Authorization"] == f"Bearer {KEY}":
            reply, status = ({"verified": True}, 200) if json["otp_code"] == CODE else ({"message": "Invalid OTP code"}, 400)

        elif method == "PATCH" and json == {"display_name": "HomeBrain"}:
            reply, status = {}, 200

        class Response:
            status_code = status
            json = staticmethod(lambda: reply)
        return Response


it.requests = AgentMail
mcp_common.smtp_send = lambda account, password, msg, timeout=15: sent.append((account, password, msg))
client = hb.app.test_client()
for path in ("create", "create/confirm"):
    assert client.post(f"/api/integrations/email/{path}", json={}).status_code == 401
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
    message = page.locator("#em-msg")

    assert not calls and "email" not in client.get("/api/activation").get_data(as_text=True), "nobody has to do it"
    page.get_by_text("An address for your agent…", exact=True).click()
    page.locator("#em-create-btn").click()
    expect(message).to_contain_text("Enter your own email address")
    assert not calls
    page.locator("#em-create-owner").fill(f"Owner <{OWNER}>".split("<")[1].rstrip(">").upper())
    page.locator("#em-create-btn").click()
    expect(page.locator("#em-create-code-label")).to_contain_text(OWNER)
    address = page.locator("#em-create-address").inner_text()
    assert [c[1]["human_email"] for c in calls] == [OWNER, OWNER] and calls[0] != calls[1], calls
    assert address == calls[1][1]["username"] + "@agentmail.to"
    signup = Path(it.EMAIL_SIGNUP_FILE)
    assert signup.stat().st_mode & 0o777 == 0o600 and KEY not in signup.read_text()
    assert not it._load_email_accounts()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")

    # The code can take a while: the page still waits for it after a reload.
    page.reload()
    page.locator('[data-tab="settings"]').click()
    page.locator("#owner-email-card > summary").click()
    page.get_by_text("Enter email code…", exact=True).click()
    expect(page.locator("#em-create-address")).to_have_text(address)
    page.locator("#em-create-code").fill("999999")
    page.locator("#em-create-confirm-btn").click()
    expect(message).to_contain_text("Invalid OTP code")
    assert not it._load_email_accounts()
    page.locator("#em-create-code").fill("012 345")
    page.locator("#em-create-confirm-btn").click()
    expect(message).to_contain_text(f"{address} is connected")
    expect(page.locator("#em-accounts")).to_contain_text("Agent mailbox")
    expect(page.locator("#em-create-open")).to_be_hidden()
    browser.close()

[account] = it._load_email_accounts()
assert account["user"] == address and account["agent_mailbox"] and KEY not in json.dumps(account)
assert it.owner_email() == OWNER and not signup.exists()
assert it._load_email_channel() == {"enabled": True, "allow_from": [OWNER]}
[(sender, password, mail)] = sent
assert (sender["user"], password, mail["To"]) == (address, KEY, OWNER) and "Reply to this email" in mail.get_content()

os.environ.update({k: v for k, v in it._spec_email()["env"].items()})
spec = importlib.util.spec_from_file_location("mcp_email", repo / "scripts/mcp-email.py")
tools = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tools)
listed = tools.t_list_accounts({})
assert listed["accounts"] == [{"name": "Agent", "user": address, "role": "agent_mailbox"}] and listed["owner_email"] == OWNER
assert "keeps no drafts" in tools.t_draft({"to": "x@example.org", "subject": "s", "body": "b"})["error"]
assert client.post("/api/integrations/email/create/confirm", json={"code": CODE}).status_code == 400
again = client.post("/api/integrations/email/create", json={"owner_email": "reset@example.org"})
assert again.status_code == 400 and "create an API key" in again.json["error"] and not signup.exists()

# A household member's agent gets one of its own. The owner's stays as it is.
state = root / ".openclaw"
(state / "openclaw.json").write_text(json.dumps({"agents": {"defaults": {}, "entries": {"member-sam": {"name": "Sam"}}}, "bindings": [
    {"agentId": "member-sam", "comment": "homebrain-member:sam", "match": {"channel": "telegram", "peer": {"id": "7"}}}]}))
before = it._load_email_accounts(), it._load_email_channel(), it.owner_email()
nobody = client.post("/api/integrations/email/create", json={"owner_email": "tom@example.org", "person": "tom"})
assert nobody.status_code == 400 and "no assistant" in nobody.json["error"]
assert client.post("/api/integrations/email/create", json={"owner_email": "sam@example.org", "person": "sam"}).status_code == 200
done = client.post("/api/integrations/email/create/confirm", json={"code": CODE, "person": "sam"})
assert done.status_code == 200 and done.json["test_error"] == "", done.json
[sams] = it._load_email_accounts("sam")
assert before == (it._load_email_accounts(), it._load_email_channel(), it.owner_email())
assert sent[-1][0]["user"] == sams["user"] and sent[-1][2]["To"] == "sam@example.org"
assert "health alerts" not in sent[-1][2].get_content() and "Reply to this email" in sent[-1][2].get_content()
servers = json.loads((state / "openclaw.json").read_text())["mcp"]["servers"]
assert servers[it.household_agents.server("homebrain-email", "sam")]["env"]["HOMEBRAIN_OWNER_EMAIL"] == "sam@example.org"

# Mail from Sam starts Sam's agent, mail from the owner the owner's.
sys.path.insert(0, str(repo / "scripts"))
import email_watch  # noqa: E402

email_watch.OPENCLAW_DIR, email_watch.EMAIL_CHANNEL_FILE = str(state), it.EMAIL_CHANNEL_FILE
email_watch.EMAIL_ACCOUNTS_FILE, email_watch.ENV_FILE = it.EMAIL_ACCOUNTS_FILE, str(root / ".env")
email_watch.household_agents.chats = lambda _: {"sam": "7"}
email_watch.resolve_push_target = lambda: ("telegram", "1")
email_watch.POLL_S, polls, started = 0, [], []
email_watch.integrations_key = lambda: ""
email_watch.save_state = lambda state: None
email_watch.run_openclaw = started.append


def poll(account, channel, *_):
    polls.append((email_watch.account_key(account), channel["allow_from"]))
    if len(polls) == 2:
        raise KeyboardInterrupt


email_watch.poll_account = poll
email_watch.main()
assert polls == [("Agent", [OWNER]), ("sam/Agent", ["sam@example.org"])], polls
for person in ("", "sam"):
    email_watch._wake_async("hi", person)
    while email_watch._in_flight.is_set():
        time.sleep(0.01)
owners, theirs = started
assert "--agent" not in owners and owners[-1] == "1", owners
assert theirs[theirs.index("--agent") + 1] == "member-sam" and theirs[-1] == "7", theirs
print("PASS agent address")
