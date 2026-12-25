"""The owner forwards a pairing code and the agent lets the person in.

Real OpenClaw gateway, dashboard app and homebrain-self MCP server; Telegram's
Bot API and the model are stand-ins. Also checks that homebrain.settings
reaches every dashboard route. Run with the pinned OpenClaw on PATH (or
OPENCLAW_BIN), jq, and requirements.txt installed:

    python3 scripts/e2e/agent_settings.py
"""
import datetime as dt
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path
from tempfile import mkdtemp

REPO = Path(__file__).resolve().parents[2]
ROOT = Path(os.path.realpath(mkdtemp(prefix="hb-agent-settings-")))
OPENCLAW = os.environ.get("OPENCLAW_BIN") or shutil.which("openclaw") or sys.exit("openclaw not found")
OWNER, MEMBER = 100000001, 100000002
STATE = ROOT / "home" / ".openclaw"
(STATE / "workspace").mkdir(parents=True)
(ROOT / "bin").mkdir()
# Drop sudo -u homebrain, or sudo -H -u homebrain timeout 45 for delivery.
(ROOT / "bin" / "sudo").write_text('#!/bin/sh\nif [ "$1" = "-H" ]; then shift 5; else shift 2; fi\nexec "$@"\n')
(ROOT / "bin" / "sudo").chmod(0o755)
(ROOT / "bin" / "openclaw").symlink_to(OPENCLAW)
(STATE / "homebrain.token").write_text("tok")
os.environ.update(
    PATH=f"{ROOT / 'bin'}:{os.environ['PATH']}", HOMEBRAIN_HOME=str(ROOT / "home"),
    INSTALL_DIR=str(ROOT), HOMEBRAIN_STATE_DIR=str(ROOT), HOMEBRAIN_AUDIT_DIR=str(ROOT / "audit"),
    OPENCLAW_STATE_DIR=str(STATE), OPENCLAW_CONFIG_PATH=str(STATE / "openclaw.json"))
sys.path[:0] = [str(REPO / "src"), str(REPO / "scripts" / "evals")]
import evals  # noqa: E402
import oracle_model  # noqa: E402

failed = []


def check(ok, what, got=""):
    print(("  ok    " if ok else "  FAIL  ") + what + ("" if ok else f"\n        {got}"), flush=True)
    if not ok:
        failed.append(what)


def serve(handler):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    server.handle_error = lambda *_: None
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, server.server_address[1]


class Telegram(evals.FakeTelegram):
    """evals' fake Bot API, plus people who write."""
    inbox, sent = [], []

    def do_POST(self):
        method = self.path.split("?")[0].rsplit("/", 1)[-1]
        if method not in ("getUpdates", "sendMessage"):
            return super().do_POST()
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        if method == "getUpdates":
            deadline = time.time() + (2 if body.get("timeout") else 0)
            while not (result := [u for u in self.inbox if u["update_id"] >= int(body.get("offset") or 0)]) \
                    and time.time() < deadline:
                time.sleep(0.1)
        else:
            self.sent.append((int(body["chat_id"]), body.get("text", "")))
            result = {"message_id": len(self.sent), "date": int(time.time()), "text": body.get("text", ""),
                      "chat": {"id": int(body["chat_id"]), "type": "private"}}
        data = json.dumps({"ok": True, "result": result}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST


def write(chat, text, expect, steps=(), secs=90):
    """`chat` sends `text`; returns the first message back that has `expect`."""
    oracle_model.STATE.update(steps=list(steps), pos=0, last="OK.", delay_s=0)
    before, n = len(Telegram.sent), len(Telegram.inbox) + 1
    Telegram.inbox.append({"update_id": n, "message": {
        "message_id": 1000 + n, "date": int(time.time()), "text": text,
        "chat": {"id": chat, "type": "private", "first_name": f"P{chat}"},
        "from": {"id": chat, "is_bot": False, "first_name": f"P{chat}"}}})
    deadline = time.time() + secs
    while time.time() < deadline:
        for to, reply in Telegram.sent[before:]:
            if to == chat and re.search(expect, reply):
                return reply
        time.sleep(0.2)
    return ""


def participants():
    db = next(STATE.glob("agents/main/**/openclaw-agent.sqlite"))
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    return sorted(con.execute("SELECT session_key, actor_id FROM session_participants").fetchall())


print("== every dashboard route is in homebrain.settings ==")
logging.basicConfig(level=logging.ERROR)  # before app.py points it at /var/log
import agent_settings  # noqa: E402
import app as hb  # noqa: E402

# Not settings, or the agent has another tool for it.
ELSEWHERE = {
    "/api/setup/cleanup_credentials", "/api/logs/client", "/api/ai/model", "/api/system/nuclear-reset",
    "/api/recovery/verify", "/api/recovery/reset",  # signed-out recovery
    "/api/backup/now", "/api/backup/config", "/api/activation/skip",
    "/api/system/nighttime", "/api/system/nighttime/skip",
    "/api/picture", "/api/video", "/api/picture/<image_id>", "/api/video/<image_id>",
}
reached = {(m, re.sub(r"{\w+}", "<>", p)) for m, p, _, _ in agent_settings.SETTINGS.values()}
routes = {(m, r.rule) for r in hb.app.url_map.iter_rules() for m in r.methods & {"POST", "DELETE"}
          if r.rule.startswith("/api/") and not r.rule.startswith("/api/integrations/self/")}
missing = {(m, r) for m, r in routes if r not in ELSEWHERE and (m, re.sub(r"<[^>]+>", "<>", r)) not in reached}
check(not missing, "no dashboard action is out of the agent's reach", missing)
urls = hb.app.url_map.bind("localhost")
dead = [n for n, (m, p, _, _) in agent_settings.SETTINGS.items() if not urls.test(re.sub(r"{\w+}", "1", p), m)]
check(not dead, "every setting has a route", dead)

print("== start ==")
hb.integrations._self_token = lambda: "tok"
hb.limiter.enabled = False
from werkzeug.serving import make_server  # noqa: E402

dash = make_server("127.0.0.1", 0, hb.app, threaded=True)
threading.Thread(target=dash.serve_forever, daemon=True).start()
_, tg_port = serve(Telegram)
_, model_port = serve(oracle_model.Handler)

shutil.copy(REPO / "config" / "openclaw.json", STATE / "openclaw.json")
model = json.loads((STATE / "openclaw.json").read_text())["agents"]["defaults"]["model"]["primary"].split("/", 1)[1]
PATCH = r"""
INSTALL_DIR="$1"
eval "$(grep '^name_of()' "$1/scripts/common.sh")"
for fn in openclaw_origins patch_openclaw_config; do
    eval "$(awk -v fn="$fn" '$0 == fn "() {" {p = 1} p {print} p && $0 == "}" {exit}' "$1/scripts/utilities.sh")"
done
log_info() { :; }; log_warn() { :; }; camofox_installed() { return 1; }; searxng_plugin_version() { :; }
ha_time_zone() { echo Europe/Berlin; }
SCRIPT_DIR="$1/scripts" HB_PLATFORM_TAG=x86_64-vulkan
patch_openclaw_config "$2" "$3" 131072
"""


def patch():
    subprocess.run(["bash", "-c", PATCH, "_", str(REPO), str(STATE / "openclaw.json"), model], check=True)
    cfg = json.loads((STATE / "openclaw.json").read_text())
    assert "https://homebrain.local" in cfg["gateway"]["controlUi"]["allowedOrigins"]
    cfg["models"]["providers"]["llamacpp"]["baseUrl"] = f"http://127.0.0.1:{model_port}/v1"
    cfg["agents"]["defaults"]["workspace"] = str(STATE / "workspace")
    cfg["gateway"] = {"mode": "local", "port": evals.GATEWAY_PORT, "bind": "loopback",
                      "auth": {"mode": "token", "token": "e2e"}}
    cfg["channels"] = {"telegram": {"enabled": True, "botToken": "1:e2e", "dmPolicy": "pairing",
                                    "apiRoot": f"http://127.0.0.1:{tg_port}"}}
    cfg["mcp"] = {"servers": {"homebrain-self": {
        "command": sys.executable, "args": [str(REPO / "scripts" / "mcp-homebrain.py")],
        "env": {"HOMEBRAIN_BASE_URL": f"http://127.0.0.1:{dash.server_port}", "HOMEBRAIN_MCP_CONSENT": "false",
                "HOMEBRAIN_SELF_TOKEN_FILE": str(STATE / "homebrain.token"),
                "HOMEBRAIN_PENDING_ACTIONS": str(ROOT / "pending.json"),
                "HOMEBRAIN_AUDIT_DIR": str(ROOT / "audit")}}}}
    (STATE / "openclaw.json").write_text(json.dumps(cfg, indent=2))


patch()
valid = subprocess.run(["openclaw", "config", "validate"], capture_output=True, text=True)
check(valid.returncode == 0, "OpenClaw accepts the config", valid.stdout + valid.stderr)
log = open(ROOT / "gateway.log", "w")
gateway = subprocess.Popen(["openclaw", "gateway", "run", "--port", str(evals.GATEWAY_PORT)],
                           stdout=log, stderr=subprocess.STDOUT)
try:
    print("== the owner pairs on the dashboard ==")
    code = re.search(r"\b[A-Z0-9]{8}\b", write(OWNER, "hello", "airing code", secs=180)).group()
    body, status = hb.integrations._approve_pairing("telegram", code)
    check(status == 200, "the owner's code is accepted", body)
    cfg = json.loads((STATE / "openclaw.json").read_text())
    routes = [(b["match"]["peer"]["id"], b["session"]["dmScope"]) for b in cfg.get("bindings", [])]
    check(routes == [(str(OWNER), "main"), ("*", "per-channel-peer")],
          "new senders are isolated before a second person is approved", routes)
    check("Hi" in write(OWNER, "hello", "Hi", [{"reply": "Hi, owner."}]), "the owner can chat")

    print("== a briefing configured in chat reaches the owner ==")
    import briefing
    hb.has_gpu = lambda: True
    health = briefing.health
    health.ENV_FILE = ROOT / ".env"
    health.ENV_FILE.write_text("")
    health.HEALTH_FILE = ROOT / "health.json"
    health.OPENCLAW_DIR = str(STATE)
    health.EMAIL_ACCOUNTS_FILE = str(STATE / "email_accounts.json")
    health.NC_DATA_DEFAULT = str(ROOT)
    config = {"enabled": True, "timezone": "UTC", "destination": f"Telegram · {OWNER}",
              "proactive": True, "preferences": "Tell me about backups"}
    reply = write(OWNER, "Turn on proactive updates about backups", "Enabled", [
        {"tool": "homebrain.settings", "args": {"name": "briefing_set", "values": config}},
        {"reply": "Enabled."}])
    check(reply and briefing.read(briefing.CONFIG).get("proactive"), "chat opts in via MCP and the dashboard")
    # An hour without a review goes to the fixed fallback without contacting a model.
    morning = dt.datetime.now(dt.timezone.utc).replace(hour=9)
    health.atomic_write_json(briefing.STATE, {"due": morning.timestamp() - 3600}, mode=0o600)
    briefing.run(morning)
    check(any(to == OWNER and "Good morning" in text for to, text in Telegram.sent),
          "OpenClaw delivers the fallback to the owner's chat", Telegram.sent[-3:])

    print("== the owner forwards somebody's code to the agent ==")
    pasted = write(MEMBER, "hello", "airing code")
    code = re.search(r"\b[A-Z0-9]{8}\b", pasted.split("airing code", 1)[1]).group()
    reply = write(OWNER, "Can you approve access for Sam:\n" + pasted, "Sam is in", [
        {"tool": "homebrain.settings", "args": {"name": "telegram_pair", "values": {"code": code}}},
        {"reply": "Sam is in."}])
    check(reply, "one tool call, with no confirmation and no dashboard", Telegram.sent[-4:])
    audit = (ROOT / "audit" / "mcp-homebrain-audit.log").read_text()
    check('"telegram_pair"' in audit and '"status": 200' in audit, "the call went through", audit)
    check(any(to == MEMBER and "approved" in text.lower() for to, text in Telegram.sent),
          "the new person is told", Telegram.sent)
    cfg = json.loads((STATE / "openclaw.json").read_text())
    check(cfg["tools"]["elevated"]["allowFrom"]["telegram"] == [str(OWNER), str(MEMBER)],
          "and the same access", cfg["tools"]["elevated"])
    check(write(MEMBER, "hello again", "Hello Sam", [{"reply": "Hello Sam."}]), "the new person can chat",
          Telegram.sent[-3:])
    check(write(OWNER, "still there?", "Still here", [{"reply": "Still here."}]), "so can the owner", Telegram.sent[-3:])
    seen = participants()
    check(seen == [("agent:main:main", str(OWNER)), (f"agent:main:telegram:direct:{MEMBER}", str(MEMBER))],
          "nobody shares a conversation", seen)
    before = cfg["bindings"]
    patch()
    check(json.loads((STATE / "openclaw.json").read_text())["bindings"] == before, "an update keeps it that way")
finally:
    gateway.terminate()
    gateway.wait(30)

print(f"\n{len(failed)} failed" + (f"; logs in {ROOT}" if failed else ""))
if not failed:
    shutil.rmtree(ROOT)
sys.exit(bool(failed))
