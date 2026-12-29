"""Browser walkthrough of phone setup. Flask serves the dashboard and roster,
with the private network, accounts and device list simulated. Run with
requirements.txt, Playwright and its Chromium browser installed.
"""
import logging
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import sys
import time
from types import SimpleNamespace
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

logging.basicConfig(level=logging.WARNING)
root = TemporaryDirectory()
os.environ.update(INSTALL_DIR=root.name, HOMEBRAIN_STATE_DIR=root.name)
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
import app as hb  # noqa: E402

domain = "box.test.ts.net"
env = {"NEXTCLOUD_ADMIN_USER": "admin", "HA_PASSWORD_MANAGED": "true",
       "RECOVERY_BACKUP_KEY": "fixture", "MESH_DOMAIN": domain,
       "NEXTCLOUD_TRUSTED_DOMAINS": f"{domain}:9443"}
hb.get_env_config = lambda: env
hb.is_setup_complete = lambda: True
hb.INSTALL_CREDS_PATH = "/nonexistent"
hb.nc_occ_json = lambda *args: {"alex": {"display_name": "Alex"}}
hb._list_vault_users = lambda: [{"email": "alex@homebrain.local"}]
hb._list_ha_users = lambda env: [{"username": "alex"}]
hb.member_escrow.sealed_uids = lambda: set()
hb.member_password = lambda: "one-time-secret"
hb._seal_password = lambda *args: None
hb.ensure_default_quota = hb.ensure_photo_settings = lambda: None
hb.nc_occ = lambda *args, **kwargs: SimpleNamespace(returncode=0)
hb.pairing_payload = lambda user, *args: {
    "user": user, "url": hb.nc_client_url(env)[0], "needs_mesh_app": bool(env.get("MESH_DOMAIN")),
    "qr": "data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg'/>"}
hb._create_vault_account = lambda *args: None
hb._ha_token_cached = lambda env: "fixture"
hb.household.ha_create_member = lambda *args: None
hb.limiter.enabled = False
client = hb.app.test_client()
with client.session_transaction(base_url="https://homebrain.local") as session:
    session["authenticated"] = True

network = {"BackendState": "Running", "Self": {"UserID": 1, "TailscaleIPs": ["100.64.0.1"]},
           "Peer": {"phone": {"UserID": 2, "ShareeNode": True}}}
netmap = {"UserProfiles": {"2": {"DisplayName": "Alex T"}}}
hb.mesh._json = lambda args, **kwargs: network if args[0] == "status" else netmap
link = "https://login.tailscale.com/admin/invite/device"
hb.mesh.INVITES_FILE = os.path.join(root.name, "invites.json")
hb.mesh._save(hb.mesh.INVITES_FILE, [{"url": link + n, "made": time.time()} for n in "12"])
devices = [{"name": "Alex phone", "id": 8, "last_activity": 1}]


def serve(route):
    req = route.request
    path = urlsplit(req.url).path
    if path == "/api/household/members/alex":
        return route.fulfill(json={"user": "alex", "devices": devices, "quota": "none", "used": 0})
    if path == "/api/household/members/alex/devices/8" and req.method == "DELETE":
        devices.clear()
        return route.fulfill(json={"status": "ok"})
    if path in ("/", "/api/household/members", "/api/mesh/invite") or path.startswith("/static/"):
        response = client.open(path, method=req.method, base_url="https://homebrain.local",
                               json=req.post_data_json if req.method == "POST" else None)
        return route.fulfill(status=response.status_code, body=response.data,
                             content_type=response.content_type)
    route.fulfill(json={})


with sync_playwright() as pw:
    browser = pw.chromium.launch()
    page = browser.new_page(viewport={"width": 375, "height": 812},
                            permissions=["clipboard-read", "clipboard-write"])
    page.set_default_timeout(5000)
    page.route("**/*", serve)
    page.goto("https://homebrain.local/")
    page.locator('[data-tab="household"]').click()
    page.get_by_text("Set up phone", exact=True).click(timeout=4000)
    guide = page.locator("#member-pair")
    for port in (9443, 8443):
        expect(guide).to_contain_text(f"https://{domain}:{port}")
    expect(guide).to_contain_text("my.home-assistant.io/invite/#url=https%3A%2F%2Fbox.test.ts.net%3A10000")
    expect(guide).not_to_contain_text("https://vault-homebrain.local")
    expect(guide.locator("#member-qr")).to_have_count(0)
    copy = guide.get_by_text("Copy invitation", exact=True)
    # No share link leaves the box until the rule keeps people to the apps.
    copy.click()
    expect(page.get_by_text("The access rule is not confirmed")).to_be_visible()
    page.get_by_label("Dismiss").click()
    rule = {"SrcIPs": ["100.64.0.2"], "DstPorts": [{"Ports": {"First": 0, "Last": 65535}}]}
    netmap["PacketFilterRules"] = [rule]
    copy.click()
    expect(page.get_by_text("The access rule is not confirmed")).to_have_count(1)
    page.get_by_label("Dismiss").first.click()
    assert len(hb.mesh._load(hb.mesh.INVITES_FILE)) == 2
    rule["DstPorts"] = [{"Ports": {"First": port, "Last": port}} for port in (9443, 8443, 10000)]
    copy.click()
    expect(page.get_by_text("Invitation copied").last).to_be_visible()
    message = page.evaluate("navigator.clipboard.readText()")
    assert message.count(link + "1") == 1 and "alex@homebrain.local" in message and ":4443" not in message
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    guide.get_by_text("Close", exact=True).click()
    page.get_by_text("Storage & devices", exact=True).click()
    page.get_by_text("Lost a phone?", exact=True).click()
    expect(page.locator("#detail-alex")).to_contain_text("revoke their share")
    page.get_by_text("Revoke", exact=True).click()
    page.locator('[data-act="ok"]').click()
    expect(page.get_by_text("Alex phone", exact=True)).to_have_count(0)
    assert not devices

    page.set_viewport_size({"width": 1200, "height": 900})
    page.locator("#member-name").fill("Sam")
    page.locator("#member-svc-vault").check()
    page.locator("#member-svc-home").check()
    page.get_by_text("Add member", exact=True).click()
    expect(guide).to_contain_text("one-time-secret")
    page.evaluate("navigator.clipboard.writeText('')")
    copy.click()
    page.wait_for_function("navigator.clipboard.readText().then(t => t.includes('sam'))")
    message = page.evaluate("navigator.clipboard.readText()")
    assert message.count(link + "2") == 1 and "one-time-secret" not in message and "data:image" not in message
    assert "sam@homebrain.local" in message and message.count(domain) == 3
    with page.expect_download() as download:
        guide.get_by_text("Save sheet", exact=True).click()
    sheet = download.value.path().read_text()
    assert "one-time-secret" in sheet and sheet.count(domain) == 3 and link not in sheet
    guide.get_by_text("Close", exact=True).click()

    # No link left, as after an update: the steps still help with a new phone.
    page.get_by_text("Set up phone", exact=True).first.click()
    copy.click()
    expect(page.get_by_text("Copied without a share link")).to_be_visible()
    message = page.evaluate("navigator.clipboard.readText()")
    assert link not in message and "the account that has access" in message and message.count(domain) == 3
    guide.get_by_text("Close", exact=True).click()

    env.pop("MESH_DOMAIN")
    env.pop("NEXTCLOUD_TRUSTED_DOMAINS")
    page.locator("#member-name").fill("Jo")
    page.get_by_text("Add member", exact=True).click()
    expect(guide).to_contain_text("one-time-secret")
    expect(guide.locator("#member-qr")).to_be_visible()
    expect(guide).not_to_contain_text("Tailscale")
    copy.click()
    page.wait_for_function("navigator.clipboard.readText().then(t => t.includes('as jo'))")
    steps = page.evaluate("navigator.clipboard.readText()")
    assert "Auto Upload" in steps and "jo" in steps and "one-time-secret" not in steps
    guide.get_by_text("Close", exact=True).click()
    assert "one-time-secret" not in guide.inner_html()
    browser.close()
