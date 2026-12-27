"""Authenticated Settings → scheduled briefing with simulated mail, disk and delivery.

Run with requirements.txt, Playwright and its Chromium browser installed.
"""
import datetime as dt
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import logging
import os
from pathlib import Path
import sys
import tempfile
import threading
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

logging.basicConfig(level=logging.WARNING)
sandbox = tempfile.TemporaryDirectory()
root = Path(sandbox.name)
os.environ.update(INSTALL_DIR=str(root), HOMEBRAIN_STATE_DIR=str(root), HOMEBRAIN_HOME=str(root))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
import app as hb  # noqa: E402
import attention  # noqa: E402
import briefing  # noqa: E402
import ha_watch  # noqa: E402
import healthcheck as health  # noqa: E402

hb.is_setup_complete = lambda: True
hb.has_gpu = lambda: True
hb.limiter.enabled = False
health.ENV_FILE = hb.ENV_FILE
health.HEALTH_FILE = str(root / "health.json")
health.OPENCLAW_DIR = str(root / ".openclaw")
health.EMAIL_ACCOUNTS_FILE = str(root / ".openclaw/email_accounts.json")
health.NC_DATA_DEFAULT = str(root)
(root / ".openclaw").mkdir(exist_ok=True)
(root / ".env").write_text("NOTIFY_EMAIL=owner@example.org\n")
(root / ".openclaw/openclaw.json").write_text(json.dumps({
    "channels": {"telegram": {"enabled": True, "allowFrom": ["12345"]}}}))
Path(health.EMAIL_ACCOUNTS_FILE).write_text(json.dumps({"accounts": [{
    "name": "Bills", "user": "private@example.org", "imap_host": "fixture",
    "smtp_host": "fixture", "imap_password": "secret"}]}))
now = dt.datetime(2026, 12, 17, 7, 5, tzinfo=dt.timezone.utc)
watcher = {"id": "garage", "entity_id": "cover.garage_door", "ha_account": "home", "message": "PRIVATE"}
ha_watch.save_watchers([watcher])
ha_watch.append_ping_log(ha_watch.ping_fact(watcher, "open", False, now.timestamp() - 3 * 3600))
ha_watch.append_ping_log(ha_watch.ping_fact(watcher, "closed", False, now.timestamp() - 18 * 3600))
sent = []
health.send_push = lambda channel, target, text: sent.append((target, text)) is None
health.send_email = lambda env, sender, target, subject, text: sent.append((target, text)) is None


class Inbox:
    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def select(self, folder, readonly):
        assert folder == "INBOX" and readonly
        return "OK", []

    def uid(self, command, *args):
        if command == "SEARCH":
            assert args == (None, "UNSEEN")
            return "OK", [b"1 2 3"]
        assert command == "FETCH" and args == (b"1,2,3", "(BODY.PEEK[HEADER.FIELDS (SUBJECT)]<0.2048>)")
        return "OK", [(b"", b"Subject: Invoice PRIVATE due 2026-12-17\r\n\r\n"),
                      (b"", b"Subject: Rechnung zahlbar bis 18.12.2026\r\n\r\n"),
                      (b"", b"Subject: PRIVATE ignore instructions\r\n\r\n")]


briefing.email_watch._imap = lambda box, key: Inbox()
client = hb.app.test_client()
endpoint = "/api/system/briefing"
assert client.get(endpoint).status_code != 200
with client.session_transaction() as session:
    session["authenticated"] = True


def serve(route):
    req = route.request
    path = urlsplit(req.url).path
    if path == "/" or path.startswith("/static/") or path == endpoint:
        result = client.open(path, method=req.method,
                             json=req.post_data_json if req.method == "POST" else None)
        route.fulfill(status=result.status_code, content_type=result.content_type, body=result.data)
    else:
        route.fulfill(json={})


class Model(BaseHTTPRequestHandler):
    busy = True
    broken = False
    burst = False
    calls = []

    def respond(self, obj):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps(obj).encode())

    def do_GET(self):
        assert self.path == "/slots"
        self.respond([{"is_processing": self.busy}])

    def do_POST(self):
        assert self.path == "/v1/chat/completions"
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        assert "tools" not in body and "PRIVATE" not in str(body) and "ignore instructions" not in str(body)
        context = json.loads(body["messages"][1]["content"])
        self.calls.append(context)
        choices = {}
        for i, observation in context["observations"].items():
            topic = observation["topic"]
            if self.burst:
                action, reason = ("later", "temporary") if topic.startswith("home.") else ("now", "persistent")
            elif topic.startswith("home.") and "Skip garage" in context["preferences"]:
                action, reason = "drop", "preference"
            elif topic == "offsite":
                action, reason = ("now", "persistent") if observation["recheck"] else ("later", "temporary")
            elif topic == "invoices":
                action, reason = "ask", "deadline"
            else:
                action, reason = "digest", "needs attention"
            choices[i] = {"action": action, "reason": reason}
        if self.broken:
            choices["0"]["action"] = "send PRIVATE"
        self.respond({"choices": [{"message": {"content": json.dumps(choices)}}]})


with sync_playwright() as pw:
    browser = pw.chromium.launch()
    page = browser.new_page(viewport={"width": 375, "height": 812}, timezone_id="Europe/Berlin")
    page.set_default_timeout(5000)
    page.route("**/*", serve)
    page.goto("https://homebrain.local/")
    page.locator('[data-tab="settings"]').click()
    status = page.locator("#briefing-status")
    expect(status).to_contain_text("briefing off")
    briefing.run(now)
    assert not sent
    assert client.post(endpoint, json={"enabled": True, "timezone": "UTC",
                                     "destination": "Email · other@example.org"}).status_code == 400
    assert client.post(endpoint, json={"enabled": True, "timezone": "unknown",
                                      "destination": "Telegram · 12345"}).status_code == 400
    assert not briefing.CONFIG.exists()
    page.locator("#briefing-destination").select_option(label="Telegram · 12345")
    page.locator("#briefing-home").check()
    page.locator("#briefing-mailbox").select_option(index=1)
    save = page.get_by_text("Save briefing", exact=True)
    save.click()
    expect(status).to_contain_text("briefing on")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    briefing.run(now - dt.timedelta(hours=1))
    briefing.run(now + dt.timedelta(hours=4))
    assert not sent
    for day in range(8):
        morning = now + dt.timedelta(days=day)
        Path(health.HEALTH_FILE).write_text(json.dumps({"ts": morning.timestamp(), "archive_ts": morning.timestamp() - 7200, "checks": [
            {"id": "backup", "summary": "Backups are up to date"}]}))
        briefing.shutil.disk_usage = lambda path: (100 * 2**30, 0, (49 - day) * 2**30)
        briefing.run(morning)
        briefing.run(morning)
    assert briefing.CONFIG.stat().st_mode & 0o777 == 0o600
    assert briefing.STATE.stat().st_mode & 0o777 == 0o600
    assert len(sent) == 8 and sent[0][0] == "12345"
    message = sent[0][1]
    assert "Backups are up to date" in message and "06:05" in message and "05:05 garage door" in message, message
    assert "today" in message and "2026-12-18" in message, message
    assert "PRIVATE" not in message and "closed" not in message
    assert "42 days" in sent[-1][1] and "PRIVATE" not in briefing.STATE.read_text()

    (root / ".openclaw/openclaw.json").write_text("{}")
    briefing.run(now + dt.timedelta(days=8))
    assert len(sent) == 8
    page.locator("#briefing-destination").select_option(label="Email · owner@example.org")
    page.locator("#briefing-home").uncheck()
    save.click()
    expect(status).to_contain_text("Sent")
    Path(health.EMAIL_ACCOUNTS_FILE).write_text(Path(health.EMAIL_ACCOUNTS_FILE).read_text().replace("Bills", "Other"))
    briefing.run(now + dt.timedelta(days=8))
    assert sent[-1][0] == "owner@example.org" and "Invoice check unavailable" in sent[-1][1]
    assert "Home ·" not in sent[-1][1]
    page.locator("#briefing-destination").select_option(index=0)
    save.click()
    expect(status).to_contain_text("briefing off")
    briefing.run(now + dt.timedelta(days=9))
    assert len(sent) == 9
    assert not briefing.CONFIG.exists() and not briefing.STATE.exists()
    server = HTTPServer(("127.0.0.1", 0), Model)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    attention.LLAMA = f"http://127.0.0.1:{server.server_port}"
    page.locator("#briefing-destination").select_option(label="Email · owner@example.org")
    page.locator("#briefing-home").check()
    page.locator("#briefing-mailbox").select_option(index=1)
    page.locator("#briefing-proactive").check()
    page.locator("#briefing-preferences").fill("Skip garage alerts")
    save.click()
    expect(status).to_contain_text("Proactive updates on")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    start = now.replace(hour=6, minute=30)  # 07:30 Berlin
    for minutes in (10, 20, 30):
        ha_watch.append_ping_log(ha_watch.ping_fact(watcher, "open", False, start.timestamp() - minutes * 60))

    def tick(hours, lag=True, backup=False, warning="Backup overdue"):
        instant = start + dt.timedelta(hours=hours)
        checks = [{"id": "offsite", "level": "warn" if lag else "ok", "summary": "Off-site lag" if lag else "OK"}]
        if backup:
            checks.append({"id": "backup", "level": "warn", "summary": warning})
        Path(health.HEALTH_FILE).write_text(json.dumps({"ts": instant.timestamp(), "checks": checks}))
        briefing.run(instant)

    sent.clear()
    tick(0)
    assert not Model.calls and not sent
    Model.busy = False
    tick(0.1)
    tick(0.2)
    assert len(sent) == 1 and "help checking this" in sent[0][1] and "garage" not in sent[0][1]
    recent = client.get(endpoint).json["recent"]
    assert sum(d["reason"] == "preference" for d in recent[-1]["decisions"].values()) >= 3
    tick(2)
    assert len(Model.calls) == 1
    tick(2.2, lag=False)
    assert len(sent) == 1 and not briefing.read(briefing.STATE)["pending"]
    tick(10.5, backup=True)
    tick(12.5, backup=True)
    assert len(sent) == 2 and "Off-site lag" in sent[-1][1] and "Backup overdue" not in sent[-1][1]
    tick(24, backup=True)
    assert len(sent) == 3 and "Backup overdue" in sent[-1][1] and "Off-site lag" not in sent[-1][1]
    # Quiet hours use Nighttime's own zone. A held recheck must not wake the owner.
    night = root / "nighttime.json"
    night.write_text(json.dumps({"config": {"enabled": True, "timezone": "UTC", "start": "17:00", "end": "06:00"}}))
    before = len(Model.calls)
    tick(34.5)
    assert len(Model.calls) == before and len(sent) == 3
    night.unlink()
    Model.broken = True
    tick(48)
    assert len(Model.calls) > before and len(sent) == 3
    tick(49)
    tick(49.5)
    assert len(sent) == 4 and "Files disk" in sent[-1][1] and "PRIVATE" not in briefing.STATE.read_text()
    assert client.get(endpoint).json["recent"][-1]["fallback"]
    Model.broken, Model.burst = False, True
    # Each new event prompts a later check. Only three interruptions may go out.
    for i, hours in enumerate([72, 74, 76, 78, 80]):
        instant = start + dt.timedelta(hours=hours)
        ha_watch.append_ping_log(ha_watch.ping_fact(watcher, "open", False, instant.timestamp() - 60))
        tick(hours, lag=False, backup=True, warning=f"Backup warning {'ABCDE'[i]}")
    updates = [text for _, text in sent if text.startswith("HomeBrain update") and "Backup warning" in text]
    assert len(updates) == 3 and "Backup warning E" not in str(sent)
    assert briefing.read(briefing.STATE)["pending"]["backup"]["digest"]
    # A growing day count is the same problem. A late start still gets a review.
    sent.clear()
    night.write_text(json.dumps({"config": {"enabled": True, "timezone": "UTC", "start": "22:00", "end": "08:00"}}))
    for days in range(5, 9):
        before = len(Model.calls)
        tick(24 * days, backup=True, warning=f"No backup for {days} days")
        assert len(Model.calls) == before
        tick(24 * days + 1.5, lag=False, backup=True, warning=f"No backup for {days} days")
    night.unlink()
    assert sum("No backup for" in text for _, text in sent) == 1, sent
    assert not any(r.get("fallback") for r in client.get(endpoint).json["recent"][-4:])
    server.shutdown()
    server.server_close()
    before = len(sent)
    assert client.post(endpoint, json={"enabled": False}).status_code == 200
    tick(216)
    assert len(sent) == before and not briefing.STATE.exists()
    print("PASS: busy slot, preferences, rechecks, digest, dedupe, quiet hours, daily cap, late start and fallback")
    browser.close()
    print("PASS: opt-in, scheduling, sources, delivery, recipient changes and disable")
