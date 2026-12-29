"""Browser walkthrough of restoring an encrypted backup. Flask serves the
dashboard, with the backup list and the restore itself simulated. Run with
requirements.txt, Playwright and its Chromium browser installed.
"""
import logging
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import sys
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

logging.basicConfig(level=logging.WARNING)
root = TemporaryDirectory()
os.environ.update(INSTALL_DIR=root.name, HOMEBRAIN_STATE_DIR=root.name)
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
import app as hb  # noqa: E402

hb.get_env_config = lambda: {}
hb.is_setup_complete = lambda: True
hb.INSTALL_CREDS_PATH = "/nonexistent"
client = hb.app.test_client()
with client.session_transaction(base_url="https://homebrain.local") as session:
    session["authenticated"] = True

ARCHIVE = "homebrain_backup_2026-12-20_03-03-59.tar.gz.gpg"
restores = []


def serve(route):
    req = route.request
    path = urlsplit(req.url).path
    if path == "/api/backups/list":
        return route.fulfill(json=[{"name": ARCHIVE, "size": "1.00 MB", "type": "Full System",
                                    "encrypted": True, "unlock": "master"}])
    if path == "/api/restore":
        restores.append(req.post_data_json)
        return route.fulfill(json={"status": "started"})
    if path == "/" or path.startswith("/static/"):
        response = client.open(path, base_url="https://homebrain.local")
        return route.fulfill(status=response.status_code, body=response.data,
                             content_type=response.content_type)
    route.fulfill(json={})


with sync_playwright() as pw:
    browser = pw.chromium.launch()

    def confirm_restore():
        page = browser.new_page()
        page.set_default_timeout(5000)
        page.route("**/*", serve)
        page.goto("https://homebrain.local/")
        page.locator('[data-tab="backup"]').click()
        page.locator('summary', has_text='Restore').click()
        expect(page.locator("#backup-list option")).to_have_count(1)
        page.locator('button[onclick="confirmRestore()"]').click()
        page.locator(".modal input").fill("RESTORE")
        return page, page.locator('.modal input[type="password"]')

    def press_enter(page):
        page.keyboard.press("Enter")

    def hold_enter(page):
        for _ in range(5):
            page.keyboard.down("Enter")
        page.keyboard.up("Enter")

    # However the warning is confirmed, the password question stays open and
    # nothing is sent until it is answered.
    for confirm in (press_enter, hold_enter, lambda page: page.locator('[data-act="ok"]').click()):
        restores.clear()
        page, password = confirm_restore()
        confirm(page)
        expect(password).to_be_focused()
        page.wait_for_timeout(200)
        assert restores == [], restores
        password.fill("old-box-password")
        page.keyboard.press("Enter")
        expect(password).to_have_count(0)
        page.wait_for_timeout(200)
        assert restores == [{"filename": ARCHIVE, "passphrase": "old-box-password"}], restores
        page.close()

    restores.clear()
    page, password = confirm_restore()
    page.locator('[data-act="cancel"]').focus()
    press_enter(page)
    expect(page.locator(".modal")).to_have_count(0)
    page.wait_for_timeout(200)
    assert restores == [], restores
    page.close()

    page, password = confirm_restore()
    press_enter(page)
    expect(password).to_be_focused()
    page.keyboard.press("Escape")
    expect(password).to_have_count(0)
    page.wait_for_timeout(200)
    assert restores == [], restores
    browser.close()

print("PASS restore asks for the backup's password")
