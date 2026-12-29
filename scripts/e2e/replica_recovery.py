"""Browser drill against a disposable first-boot HomeBrain and a test replica.

Set HB_WIZARD_URL, HB_FACTORY_PASSWORD, HB_REPLICA_URL, HB_REPLICA_PASSWORD,
HB_ARCHIVE and HB_UNLOCK. Approve the temporary Tailscale device in the browser.
By default cancel after verification. --install commits the replacement setup.
"""
import argparse
import os

from playwright.sync_api import expect, sync_playwright


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--install", action="store_true", help="Install on the disposable replacement")
    parser.add_argument("--headless", action="store_true", help="Approve the test device externally")
    args = parser.parse_args()
    base = os.environ["HB_WIZARD_URL"].rstrip("/")
    archive = os.environ["HB_ARCHIVE"]
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=args.headless)
        page = browser.new_page(ignore_https_errors=True)  # the box signs its own home address
        assert page.request.post(base + "/login", form={"password": os.environ["HB_FACTORY_PASSWORD"]}).ok
        page.goto(base)
        page.click("#btn-restore")
        page.check("input[value=replica]")
        page.fill("#os-host", os.environ["HB_REPLICA_URL"])
        page.fill("#os-pass", os.environ["HB_REPLICA_PASSWORD"])
        page.fill("#os-path", os.environ.get("HB_REPLICA_FOLDER", "homebrain-backups"))
        page.click("#btn-connect")
        print("Approve the recovery device on the test network.", flush=True)
        expect(page.locator("#archive-block")).to_be_visible(timeout=600_000)
        choices = page.locator("#os-archive option").all_text_contents()
        assert choices and all("Full system" in item and ".tar.gz.gpg" in item for item in choices)
        page.select_option("#os-archive", value=archive)
        page.click("#btn")
        expect(page.locator("#os-master")).to_be_visible(timeout=3_600_000)
        page.fill("#os-master", "intentionally-wrong-archive-password")
        page.click("#btn")
        expect(page.locator("#os-msg")).to_contain_text("could not open", timeout=30_000)
        page.fill("#os-master", os.environ["HB_UNLOCK"])
        page.click("#btn")
        expect(page.locator("#btn")).to_have_text("Install and restore", timeout=3_600_000)
        assert not page.request.get(base + "/api/backup/offsite").json()["enabled"]
        if args.install:
            page.click("#btn")
            expect(page.get_by_role("heading", name="Restore complete")).to_be_visible(timeout=3_600_000)
            assert not page.request.get(base + "/api/backup/offsite").json()["enabled"]
            print("PASS restore handover, mirroring remains disabled")
        else:
            page.click("#cancel-download")
            page.reload()
            expect(page.locator("#btn-restore")).to_be_visible()
            print("PASS private download, unlock retry, verification and cancel before deployment")
        browser.close()


if __name__ == "__main__":
    main()
