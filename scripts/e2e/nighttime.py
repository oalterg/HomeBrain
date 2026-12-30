#!/usr/bin/env python3
"""Nighttime software E2E: real HTTP, browser, MCP stdio and controller processes.

Run with the web requirements, requests and playwright installed:
  python scripts/e2e/nighttime.py
Host power/RTC/health boundaries are simulated in the child processes. This
never proves physical wake; see docs/TESTING.md for the hardware release gate.
"""
from __future__ import annotations

from datetime import datetime, timezone
import fcntl
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace

REPO = Path(__file__).resolve().parents[2]
PASSWORD = "nighttime-e2e-password"


def write(path, data):
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(data))
    temp.replace(path)


def fixture(root):
    """Replace only host boundaries; schedule, persistence and locks stay real."""
    sys.path.insert(0, str(REPO / "src"))
    import nighttime as nt
    host_file = root / "host.json"
    host = lambda: json.loads(host_file.read_text())
    nt.RTC = root / "wakealarm"
    nt.PACKAGE_LOCKS = (str(root / "dpkg.lock"),)
    nt.time = SimpleNamespace(time=lambda: host()["now"], monotonic=time.monotonic,
                              sleep=lambda _: sys.exit(0))
    nt.boot_id = lambda: host()["boot_id"]
    nt.fingerprint = lambda: host().get("fingerprint", "e2e-hardware")
    nt.capability = lambda: {"available": True, "mode": "poweroff", "board": "E2E host", "hint": "Run a wake test."}
    real_read = nt.read
    nt.read = lambda p, default="": (str(host()["now"] - host()["boot_at"]) + " 0") if str(p) == "/proc/uptime" else real_read(p, default)

    def command(*args, timeout=15):
        current = host()
        if args[:3] == ("systemctl", "enable", "--now") and current.get("timer_fail"):
            raise nt.NighttimeError("Simulated timer installation failure")
        if args[0] == "rtcwake":
            if current.get("alarm_fail"):
                raise nt.NighttimeError("Simulated RTC programming failure")
            nt.RTC.write_text(args[-1])
        if "poweroff" in args:
            if current.get("poweroff_refused"):
                # What systemctl --check-inhibitors=yes prints with an SSH session open.
                raise nt.NighttimeError("systemctl failed: User admin is logged in on sshd.")
            with (root / "power_requests.jsonl").open("a") as f:
                f.write(json.dumps({"at": current["now"], "alarm": nt.RTC.read_text()}) + "\n")
        if args[0] == "timedatectl":
            return "no"
        if args[:2] == ("systemctl", "show"):
            return "active" if current.get("busy") == args[2] else "inactive"
        return "active"

    def healthy(expected=None):
        if host().get("unhealthy"):
            raise nt.NighttimeError("Simulated unavailable application")
        return ["db", "redis", "caddy", "nextcloud", "homeassistant", "vaultwarden"]

    nt.command = command
    nt.healthy = healthy
    nt.agent_answering = lambda: bool(host().get("answering"))
    return nt


def check_agent_answering():
    """The real /slots probe, against a stand-in for llama-server."""
    from http.server import BaseHTTPRequestHandler, HTTPServer
    import threading
    sys.path.insert(0, str(REPO / "src"))
    import nighttime as nt
    reply = {}

    class Slots(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(reply["body"].encode())

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Slots)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    nt.LLAMA_SLOTS = f"http://127.0.0.1:{server.server_address[1]}/slots"
    for body, answering in (('[{"id": 0, "is_processing": false}, {"id": 1, "is_processing": true}]', True),
                            ('[{"id": 0, "is_processing": false}]', False), ("not json", False)):
        reply["body"] = body
        assert nt.agent_answering() is answering, body
    server.shutdown()
    server.server_close()
    assert nt.agent_answering() is False
    print("PASS: agent reply probe: busy slot, idle slots, bad JSON, no server")


def child(mode):
    root = Path(os.environ["INSTALL_DIR"])
    nt = fixture(root)
    if mode == "tick":
        nt.tick()
        return
    import app
    app.app._vault_signups_checked = True
    app.limiter.enabled = False
    app._PLATFORM_RECORD = {"arch": "x86_64", "has_gpu": False, "gpu_driver": "none"}
    app.app.run(host="127.0.0.1", port=int(os.environ["HB_E2E_PORT"]), threaded=True)


def main():
    import requests
    from playwright.sync_api import sync_playwright

    check_agent_answering()

    with tempfile.TemporaryDirectory(prefix="hb-nighttime-e2e-") as directory:
        root = Path(directory)
        (root / ".setup_complete").touch()
        (root / ".env").write_text(f"MASTER_PASSWORD={PASSWORD}\nMANAGER_PASSWORD={PASSWORD}\nHOMEBRAIN_SELF_NONCE=e2e-nonce\nDEPLOYMENT_MODE=local\n")
        (root / "config").symlink_to(REPO / "config", target_is_directory=True)
        (root / "wakealarm").write_text("")
        (root / "dpkg.lock").touch()
        (root / "tmp").mkdir()
        host_file = root / "host.json"
        epoch = lambda s: int(datetime.fromisoformat(s).replace(tzinfo=timezone.utc).timestamp())
        host = {"now": epoch("2026-11-25T20:00:00"), "boot_at": epoch("2026-11-25T18:00:00"), "boot_id": "boot-one"}
        write(host_file, host)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        url = f"http://127.0.0.1:{port}"
        env = os.environ | {"INSTALL_DIR": str(root), "HOMEBRAIN_STATE_DIR": str(root / "state"),
                            "HOMEBRAIN_HOME": str(root / "home"), "HB_MEDIA_STATE_DIR": str(root / "media"),
                            "TMPDIR": str(root / "tmp"), "HB_E2E_PORT": str(port),
                            "HOMEBRAIN_PENDING_ACTIONS": str(root / "pending.json"),
                            "HOMEBRAIN_AUDIT_DIR": str(root / "audit"), "HOMEBRAIN_BASE_URL": url,
                            "HOMEBRAIN_MCP_CONSENT": "false", "HOMEBRAIN_SELF_TOKEN_FILE": str(root / "token")}
        token = hmac.new(b"e2e-nonce", PASSWORD.encode(), hashlib.sha256).hexdigest()
        (root / "token").write_text(token)
        log = (root / "server.log").open("w+")
        server = None

        def start():
            nonlocal server
            server = subprocess.Popen([sys.executable, __file__, "serve"], env=env, stdout=log, stderr=log)
            for _ in range(100):
                if server.poll() is not None:
                    log.seek(0)
                    raise AssertionError(log.read())
                try:
                    requests.get(url + "/api/system/nighttime", timeout=0.2)
                    return
                except requests.ConnectionError:
                    time.sleep(0.1)
            raise AssertionError("server did not start")

        def advance(**changes):
            host.update(changes)
            write(host_file, host)

        def tick():
            result = subprocess.run([sys.executable, __file__, "tick"], env=env, capture_output=True, text=True)
            assert result.returncode == 0, result.stderr

        session = requests.Session()

        def api(path="", body=None, code=200):
            endpoint = url + "/api/system/nighttime" + path
            r = session.get(endpoint) if body is None else session.post(endpoint, json=body)
            assert r.status_code == code, (r.status_code, r.text)
            return r.json()

        def mcp(name, args=None):
            req = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "homebrain." + name, "arguments": args or {}}}
            proc = subprocess.run([sys.executable, str(REPO / "scripts/mcp-homebrain.py")], env=env,
                                  input=json.dumps(req) + "\n", capture_output=True, text=True)
            assert proc.returncode == 0, proc.stderr
            return json.loads(json.loads(proc.stdout)["result"]["content"][0]["text"])

        def qualify():
            pending = api("/test", {})["pending"]
            advance(now=pending["start"] + 1)
            tick()
            advance(now=pending["wake"] + 90, boot_at=pending["wake"], boot_id=host["boot_id"] + "-wake")
            tick()
            candidate = api()["test_candidate"]
            api("/confirm-test", {"id": candidate["id"]})

        try:
            start()
            assert requests.get(url + "/api/system/nighttime").status_code == 401
            assert requests.get(url + "/api/integrations/self/nighttime").status_code == 401
            assert session.post(url + "/login", data={"password": PASSWORD}).status_code == 200
            assert not api()["config"]["enabled"]
            assert session.post(url + "/api/system/nighttime/test", data="{}").status_code == 415
            for body in ({"start": "25:00"}, {"timezone": "bad/zone"}, {"enabled": "true"},
                         {"start": "07:00", "end": "07:00"}, {"shell": "poweroff"}):
                api(body=body, code=409)
            api(body={"enabled": True}, code=409)
            api(body={"start": "23:00", "end": "07:00", "timezone": "Europe/Berlin"})
            assert api()["next"] is None
            assert mcp("nighttime_get")["config"]["start"] == "23:00"
            print("PASS: authenticated HTTP/MCP, validation, disabled default and wake-test gate")

            api("/test", {})
            api("/skip", {})
            assert not api()["pending"]
            test = api("/test", {})["pending"]
            advance(now=test["start"] + 1)
            tick()
            assert (root / "wakealarm").read_text() == str(test["wake"])
            advance(now=test["wake"] + 90, boot_at=test["wake"], boot_id="boot-two")
            tick()
            assert not api()["verified"]
            candidate = api()["test_candidate"]
            api("/confirm-test", {"id": "wrong"}, code=409)
            api("/confirm-test", {"id": candidate["id"]})
            assert api()["verified"]
            print("PASS: cancel, RTC arm, simulated cold boot, recovery and explicit test confirmation")

            config = {"enabled": True, "start": "23:00", "end": "07:00", "timezone": "Europe/Berlin"}
            assert mcp("nighttime_set", config)["ok"]
            assert api()["config"]["enabled"]
            assert mcp("nighttime_skip")["ok"]
            assert api()["skip_start"]
            advance(now=api()["next"]["start"] + 1)
            tick()
            assert api()["last_result"]["result"] == "skipped"
            assert api()["skip_start"] is None
            print("PASS: MCP set and skip")

            old = api()["config"]
            advance(timer_fail=True)
            api(body={"start": "22:00"}, code=409)
            assert api()["config"] == old
            advance(timer_fail=False)
            server.terminate()
            server.wait(5)
            start()
            assert api()["config"] == old

            def blocked():
                # A blocker retries each tick, then skips once the window closes.
                start = api()["next"]["start"]
                advance(now=start + 1)
                tick()
                assert api()["next"]["start"] == start and not api()["pending"]
                advance(now=start + 901)
                tick()
                assert api()["last_result"]["result"] == "skipped" and api()["next"]["start"] > start

            with (root / "state/power.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
                blocked()
            advance(busy="apt-daily-upgrade.service")
            blocked()
            advance(busy=None, answering=True)
            blocked()
            advance(answering=False)
            with (root / "dpkg.lock").open("a") as lock:
                fcntl.lockf(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                blocked()
            # A logged-in user makes systemd refuse the poweroff: the box stays on, so it is a blocker, not a failure.
            advance(poweroff_refused=True)
            blocked()
            assert api()["config"]["enabled"] and api()["verified"]
            assert api()["wake_alarm"] == int((root / "wakealarm").read_text()) > host["now"]
            assert "refused to shut down: User admin is logged in" in api()["last_result"]["message"]
            advance(poweroff_refused=False)
            advance(busy=None, alarm_fail=True, now=api()["next"]["start"] + 1)
            tick()
            assert not api()["config"]["enabled"]
            assert api()["last_result"]["result"] == "failed"
            assert not api()["verified"]
            print("PASS: timer rollback, manager restart, concurrent-operation barrier, update, agent-reply and refused-shutdown blockers, RTC failure")

            advance(alarm_fail=False)
            qualify()
            (root / "wakealarm").write_text(str(host["now"] + 86400))
            api("/test", {}, code=409)
            assert (root / "wakealarm").read_text() == str(host["now"] + 86400)
            (root / "wakealarm").write_text("")
            pending = api("/test", {})["pending"]
            advance(now=pending["start"] + 1)
            tick()
            advance(now=pending["wake"] + 601, boot_at=pending["wake"], boot_id="bad-services", unhealthy=True)
            tick()
            assert api()["last_result"]["result"] == "failed"
            assert not api()["verified"]
            advance(unhealthy=False)
            qualify()
            print("PASS: competing RTC alarm preserved and failed recovery revokes verification")

            def night(late):
                # A boot `late` seconds after the alarm: the power was cut, or the
                # alarm never fired. Before it: someone pressed the power button.
                cycle = api()["next"]
                advance(now=cycle["start"] + 1)
                tick()
                assert api()["pending"]["phase"] == "poweroff"
                advance(now=cycle["wake"] + late + 90, boot_at=cycle["wake"] + late, boot_id=host["boot_id"] + "+")
                tick()
                return api()

            def health():
                code = ("import json, sys; sys.path.insert(0, 'scripts'); import healthcheck as h; "
                        f"h.STATE_DIR = {str(root / 'state')!r}; print(json.dumps(h.check_nighttime()))")
                run = subprocess.run([sys.executable, "-c", code], cwd=REPO, capture_output=True, text=True)
                assert run.returncode == 0, run.stderr
                return json.loads(run.stdout)["level"]

            api(body={"enabled": True})
            state = night(2 * 3600 + 14 * 60)
            assert state["last_result"]["result"] == "missed", state["last_result"]
            assert "due to start at 07:00 but started at 09:14" in state["last_result"]["message"]
            assert state["verified"] and not state["config"]["enabled"] and health() == "warn"
            assert mcp("nighttime_set", config)["ok"]
            assert api()["config"]["enabled"] and health() == "ok"
            assert night(0)["last_result"]["result"] == "recovered"
            # Switched on by hand two nights running: only those nights are overridden.
            for hours, at in ((-7.9, "23:06"), (-1, "06:00")):
                state = night(int(hours * 3600))
                assert state["last_result"]["result"] == "skipped", state["last_result"]
                assert f"switched on at {at}, before its 07:00 start" in state["last_result"]["message"]
                assert state["verified"] and state["config"]["enabled"] and health() == "ok"
                assert state["next"]["start"] > host["now"]
            assert night(0)["last_result"]["result"] == "recovered"
            pending = api("/test", {})["pending"]
            advance(now=pending["start"] + 1)
            tick()
            advance(now=pending["start"] + 120, boot_at=pending["start"] + 60, boot_id=host["boot_id"] + "+")
            tick()
            state = api()
            assert state["last_result"]["result"] == "cancelled" and not state["test_candidate"]
            assert state["verified"] and state["config"]["enabled"]
            print("PASS: switching on by hand overrides one night, and a running wake test, without pausing or revoking")

            def switch_off(at):
                # The power button or dashboard: nothing tells the controller.
                advance(now=at)
                tick()
                return int((root / "wakealarm").read_text())

            def start_at(at):
                advance(now=at + 90, boot_at=at, boot_id=host["boot_id"] + "+")
                tick()
                return api()

            before = api()
            cycle = before["next"]
            assert switch_off(cycle["start"] - 7200) == cycle["wake"]
            state = start_at(cycle["wake"])
            assert state["last_result"] == before["last_result"] and state["config"]["enabled"] and state["verified"]
            assert state["next"]["start"] == cycle["start"] + 86400 and state["wake_alarm"] == cycle["wake"] + 86400
            # On again at 23:06, off at 03:53: up at 07:00 the same morning.
            state = night(int(-7.9 * 3600))
            wake = state["wake_alarm"]
            assert switch_off(wake - 11220) == wake and start_at(wake)["config"]["enabled"]
            # An afternoon shutdown after "Skip tonight": the skip ends with that night.
            cycle = api()["next"]
            api("/skip", {})
            assert switch_off(cycle["start"] - 9 * 3600) == cycle["wake"]
            assert start_at(cycle["wake"])["skip_start"] is None
            # Minutes before the alarm a shutdown might miss it, so it moves on a day.
            cycle = api()["next"]
            api("/skip", {})
            assert switch_off(cycle["wake"] - 170) == cycle["wake"] + 86400
            foreign = str(host["now"] + 5000)
            (root / "wakealarm").write_text(foreign)
            tick()
            assert (root / "wakealarm").read_text() == foreign and api()["wake_alarm"] is None
            (root / "wakealarm").write_text("")
            tick()
            assert api()["wake_alarm"]
            api(body={"enabled": False})
            assert (root / "wakealarm").read_text() == "0" and api()["wake_alarm"] is None
            api(body={"enabled": True})
            assert api()["wake_alarm"]
            print("PASS: switched off by hand, the box still starts at the usual time, unless nighttime is off")

            assert night(1800)["last_result"]["result"] == "missed"
            assert (root / "wakealarm").read_text() == "0"
            api(body={"enabled": True})
            state = night(3600)
            assert state["last_result"]["result"] == "failed" and "second missed start" in state["last_result"]["message"]
            assert not state["verified"] and health() == "warn"
            api(body={"enabled": True}, code=409)
            pending = api("/test", {})["pending"]
            advance(now=pending["start"] + 1)
            tick()
            advance(now=pending["wake"] + 400, boot_at=pending["wake"] + 300, boot_id=host["boot_id"] + "+")
            tick()
            assert api()["last_result"]["result"] == "failed" and not api()["test_candidate"]
            qualify()
            assert api()["config"]["enabled"] and api()["next"]["start"] > host["now"]
            api(body={"enabled": False})
            qualify()
            assert not api()["config"]["enabled"]
            print("PASS: a missed start pauses but keeps verification, agent re-enable, a good night resets the count, "
                  "two in a row or a late wake test revoke it, a new test resumes only a schedule the box paused")

            advance(now=epoch("2027-03-27T21:00:00"))
            spring = api(body=config | {"start": "23:00", "end": "02:30"})["next"]
            assert spring["wake"] == epoch("2027-03-28T01:00:00")
            advance(now=epoch("2027-10-30T20:00:00"))
            autumn = api(body={"end": "02:30"})["next"]
            assert autumn["wake"] == epoch("2027-10-31T00:30:00")
            # A daytime restart records nothing and keeps the owner's skip.
            last = api()["last_result"]
            api("/skip", {})
            advance(boot_id="daytime-reboot")
            tick()
            assert api()["last_result"] == last and api()["skip_start"] == autumn["start"]
            advance(now=autumn["start"] + 1)
            tick()
            assert api()["last_result"]["message"] == "This nighttime interval was skipped." and not api()["pending"]
            advance(boot_id="manual-boot")
            tick()
            assert api()["last_result"]["message"].startswith("Started during nighttime")
            assert api()["next"]["start"] > host["now"]
            advance(fingerprint="updated-firmware")
            tick()
            assert not api()["config"]["enabled"]
            print("PASS: DST gap/fold, daytime restart keeps result and skip, manual boot at night stays awake, "
                  "hardware/firmware change invalidates qualification")

            with sync_playwright() as p:
                browser = p.chromium.launch()
                context = browser.new_context(viewport={"width": 1200, "height": 900})
                assert context.request.post(url + "/login", form={"password": PASSWORD}).ok
                page = context.new_page()
                # Unrelated dashboard services aren't part of the fixture.
                page.route("**/api/**", lambda route: route.continue_() if "/nighttime" in route.request.url else route.fulfill(json={}))
                page.goto(url)
                page.get_by_role("button", name="Settings", exact=True).click()
                page.locator("#nighttime-card > summary").click()
                page.locator("#nighttime-timezone").fill("Europe/Berlin")
                page.locator("#nighttime-start").fill("22:30")
                page.get_by_role("button", name="Save nighttime", exact=True).click()
                page.wait_for_function("!nighttimeDirty")
                assert api()["config"]["start"] == "22:30"
                assert page.locator("#nighttime-enabled").is_disabled()
                page.get_by_role("button", name="Test automatic wake", exact=True).click()
                page.get_by_role("button", name="Cancel", exact=True).click()
                assert not api()["pending"]

                def shutdown_dialog(text):
                    page.evaluate("loadNighttime().then(() => { shutdownBox(); })")
                    page.get_by_text(text).wait_for(timeout=5000)
                    page.get_by_role("button", name="Cancel", exact=True).click()

                shutdown_dialog("stay offline until you start it again")
                qualify()
                api(body={"enabled": True, "start": "22:30", "end": "05:00"})
                shutdown_dialog(re.compile(r"until the box starts by itself \(\w+day.*05:00"))
                page.evaluate("document.querySelectorAll('.toast').forEach(el => el.remove())")
                page.screenshot(path="/tmp/homebrain-nighttime-desktop.png", full_page=True)
                page.set_viewport_size({"width": 390, "height": 844})
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                page.screenshot(path="/tmp/homebrain-nighttime-mobile.png", full_page=True)
                browser.close()
            print("PASS: browser settings save, verification gate, test cancellation, shutdown dialog names the next start, desktop/mobile layout")
            print("Nighttime software E2E passed. Physical RTC wake remains a separate hardware gate.")
        except Exception:
            log.flush()
            log.seek(0)
            print(log.read()[-6000:], file=sys.stderr)
            raise
        finally:
            if server:
                server.terminate()
                server.wait(10)
            log.close()


if __name__ == "__main__":
    if len(sys.argv) > 1:
        child(sys.argv[1])
    else:
        main()
