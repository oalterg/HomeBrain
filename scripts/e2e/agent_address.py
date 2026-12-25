"""AI → Agent Integrations → Email: the box gets its agent an email address.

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


def open_jobs():
    return [s["id"] for s in client.get("/api/activation").json["remaining"]]


with sync_playwright() as pw:
    browser = pw.chromium.launch()
    page = browser.new_page(viewport={"width": 375, "height": 812})
    page.set_default_timeout(5000)
    page.route("**/*", serve)
    page.goto("https://homebrain.local/")
    page.locator("#activation-rows").get_by_text("Get an address", exact=True).click()
    message = page.locator("#conn-msg")

    page.get_by_text("Get an address…", exact=True).click()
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
    assert not it._load_email_accounts() and "email" in open_jobs()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")

    # The code can take a while: the page still waits for it after a reload.
    page.reload()
    page.locator('[data-tab="ai"]').click()
    page.get_by_text("Enter code…", exact=True).click()
    expect(page.locator("#em-create-address")).to_have_text(address)
    page.locator("#em-create-code").fill("999999")
    page.locator("#em-create-confirm-btn").click()
    expect(message).to_contain_text("Invalid OTP code")
    assert not it._load_email_accounts()
    page.locator("#em-create-code").fill("012 345")
    page.locator("#em-create-confirm-btn").click()
    expect(message).to_contain_text(f"{address} is connected")
    expect(page.locator("#conn-rows")).to_contain_text("Agent mailbox")
    expect(page.get_by_text("Get an address…", exact=True)).to_have_count(0)
    browser.close()

[account] = it._load_email_accounts()
assert account["user"] == address and account["agent_mailbox"] and KEY not in json.dumps(account)
assert it.owner_email() == OWNER and not signup.exists() and "email" not in open_jobs()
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
print("PASS agent address")
