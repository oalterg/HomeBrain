"""The owner forwards a pairing code and the agent gives the person their own
assistant: its memory, chats, tools, pictures, pings and reminders, until it is
disconnected.

Real OpenClaw gateway, dashboard app and homebrain-self MCP server; Telegram's
Bot API, Nextcloud's occ and the model are stand-ins. Also checks that
homebrain.settings reaches every dashboard route. Run with the pinned OpenClaw on PATH (or
OPENCLAW_BIN), jq, and requirements.txt installed:

    python3 scripts/e2e/agent_settings.py
"""
import datetime as dt
import getpass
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
OWNER, MEMBER, STRAY = 100000001, 100000002, 100000003
STATE = ROOT / "home" / ".openclaw"
(STATE / "workspace").mkdir(parents=True)
(ROOT / "bin").mkdir()
# Drop sudo -u homebrain, or sudo -H -u homebrain timeout 45 for delivery.
(ROOT / "bin" / "sudo").write_text('#!/bin/sh\nwhile [ "$1" != openclaw ]; do shift; done\nexec "$@"\n')
(ROOT / "bin" / "sudo").chmod(0o755)
(ROOT / "bin" / "openclaw").symlink_to(OPENCLAW)
(ROOT / "bin" / "docker").write_text(f"""#!/bin/sh
case "$*" in
    *"ps -q"*) echo nextcloud;;
    *"user:info sam"*) echo '{{"user_id": "sam", "display_name": "Sam"}}';;
    *"user:add-app-password sam --no-interaction") echo "app password:"; echo {'x' * 72};;
    *"user:add-app-password admin --password-from-env") echo "app password:"; echo {'y' * 72};;
    *) exit 1;;
esac
""")
(ROOT / "bin" / "docker").chmod(0o755)
if not shutil.which("qrencode"):
    (ROOT / "bin" / "qrencode").write_text("#!/bin/sh\necho '<svg/>'\n")
    (ROOT / "bin" / "qrencode").chmod(0o755)
(STATE / "workspace" / "MEMORY.md").write_text("- The owner's bike lock opens with 4711.\n")
(STATE / "homebrain.token").write_text("tok")
(ROOT / ".env").write_text("NEXTCLOUD_ADMIN_USER=admin\nNEXTCLOUD_ADMIN_PASSWORD=pw\n")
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
    seen = 0  # Telegram forgets updates before the last offset

    def do_POST(self):
        method = self.path.split("?")[0].rsplit("/", 1)[-1]
        if method in ("sendPhoto", "sendDocument"):  # a form, in chunks
            raw = b""
            while size := int(self.rfile.readline(), 16):
                raw += self.rfile.read(size)
                self.rfile.readline()
            self.rfile.readline()
            chat = re.search(rb'name="chat_id"\r\n\r\n(\d+)', raw).group(1)
            body = {"chat_id": chat, "text": method}
        elif method not in ("getUpdates", "sendMessage"):
            return super().do_POST()
        else:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        if method == "getUpdates":
            deadline = time.time() + (2 if body.get("timeout") else 0)
            Telegram.seen = max(Telegram.seen, int(body.get("offset") or 0))
            while not (result := [u for u in self.inbox if u["update_id"] >= Telegram.seen]) \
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


def send(chat, text):
    n = len(Telegram.inbox) + 1
    Telegram.inbox.append({"update_id": n, "message": {
        "message_id": 1000 + n, "date": int(time.time()), "text": text,
        "chat": {"id": chat, "type": "private", "first_name": f"P{chat}"},
        "from": {"id": chat, "is_bot": False, "first_name": f"P{chat}"}}})


def write(chat, text, expect, steps=(), secs=30):
    """`chat` sends `text`; returns the first message back that has `expect`."""
    oracle_model.STATE.update(steps=list(steps), pos=0, last="OK.", delay_s=0)
    before = len(Telegram.sent)
    send(chat, text)
    deadline = time.time() + secs
    while time.time() < deadline:
        for to, reply in Telegram.sent[before:]:
            if to == chat and re.search(expect, reply):
                return reply
        time.sleep(0.2)
    return ""


def participants(agent):
    db = next(STATE.glob(f"agents/{agent}/**/openclaw-agent.sqlite"))
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    return sorted(con.execute("SELECT session_key, actor_id FROM session_participants").fetchall())


asked = []  # every request to the model
answer = oracle_model.next_message
oracle_model.next_message = lambda req: asked.append(req) or answer(req)


def offered():
    return {t["function"]["name"] for t in asked[-1]["tools"]}


def said():
    return json.dumps(asked[-1]["messages"], ensure_ascii=False)


def new_code(chat):
    return re.search(r"\b[A-Z0-9]{8}\b", write(chat, "hello", "airing code").split("airing code", 1)[1]).group()


def pending(chat):
    con = sqlite3.connect(f"file:{STATE}/state/openclaw.sqlite?mode=ro", uri=True)
    return con.execute("SELECT code FROM channel_pairing_requests WHERE request_id = ?", (str(chat),)).fetchone()[0]


def got(chat, text, since, secs=30):
    deadline = time.time() + secs
    while time.time() < deadline:
        if any(to == chat and text in sent for to, sent in Telegram.sent[since:]):
            return True
        time.sleep(0.2)
    return False


def cli(*args):
    return subprocess.run(["openclaw", *args], capture_output=True, text=True, timeout=120)


def reminder(name):
    at = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=1)).isoformat()
    return [{"tool": "automations", "args": {"action": "plan", "names": [name]}},
            {"tool": "automations", "args": {"action": "add", "job": {
                "name": name, "schedule": {"kind": "at", "at": at}, "payload": {"kind": "agentTurn", "message": name}}}},
            {"reply": "I will."}]


def jobs():
    out = cli("automations", "list", "--all", "--json").stdout
    return json.loads(out[out.index("{"):])["jobs"]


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
hb.integrations._openclaw_isolated = lambda: False  # PATH and OPENCLAW_* lead to this run's own copy
hb.integrations._openclaw_daemon_restart = lambda: None  # no service here: the gateway takes the new config
hb.integrations.PYTHON_BIN, hb.integrations.SCRIPTS_DIR = sys.executable, str(REPO / "scripts")
hb.integrations.LOG_DIR = str(ROOT / "audit")
hb.limiter.enabled = False
from werkzeug.serving import make_server  # noqa: E402

dash = make_server("127.0.0.1", 0, hb.app, threaded=True)
threading.Thread(target=dash.serve_forever, daemon=True).start()
self_spec = hb.integrations._spec_self()
self_spec["env"]["HOMEBRAIN_BASE_URL"] = f"http://127.0.0.1:{dash.server_port}"
hb.integrations._spec_self = lambda: self_spec
_, tg_port = serve(Telegram)
hb.integrations.TELEGRAM_API_BASE = f"http://127.0.0.1:{tg_port}/bot"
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
                "HOMEBRAIN_HOME": str(ROOT / "home"), "HOMEBRAIN_PENDING_ACTIONS": str(ROOT / "pending.json"),
                "HOMEBRAIN_AUDIT_DIR": str(ROOT / "audit")}},
        "homebrain-vault": hb.integrations._spec_vault()}}
    (STATE / "openclaw.json").write_text(json.dumps(cfg, indent=2))


patch()
valid = subprocess.run(["openclaw", "config", "validate"], capture_output=True, text=True)
check(valid.returncode == 0, "OpenClaw accepts the config", valid.stdout + valid.stderr)
log = open(ROOT / "gateway.log", "w")
gateway = subprocess.Popen(["openclaw", "gateway", "run", "--port", str(evals.GATEWAY_PORT)],
                           stdout=log, stderr=subprocess.STDOUT)
try:
    print("== HomeBrain connects its own services ==")
    accounts = hb.integrations._load_nc_accounts
    for _ in range(50):
        if hb.integrations._read_env().get("AGENT_SERVICES_CONNECTED"):
            break
        time.sleep(0.2)
    check([a["user"] for a in accounts()] == ["admin"], "the owner's files, at boot", accounts())
    hb.integrations.remove_nc_account("admin")
    hb.integrations.connect_own_services()
    check(accounts() == [], "what the owner disconnects stays off")
    hb.integrations.connect_own_services(again=True)
    check([a["user"] for a in accounts()] == ["admin"], "until they ask for it again")

    print("== the owner links the bot and taps Start ==")
    dashboard = hb.app.test_client()
    with dashboard.session_transaction() as signed_in:
        signed_in["authenticated"] = True
    check(write(MEMBER, "hello", "airing code", secs=180), "the bot listens")

    def link(**values):
        return dashboard.post("/api/channels/telegram/add", json=values).json
    bot = link(token="1:e2e")
    check(bot["url"] == "https://t.me/homebrain_bot?start=" + bot["start"] and len(bot["start"]) >= 32,
          "the dashboard gives the owner a link with a secret", bot)
    time.sleep(3)  # OpenClaw stops listening
    send(MEMBER, "/start")
    send(MEMBER, "/start " + "x" * 32)
    check(link(start=bot["start"]) == {"status": "waiting"} and not hb.activation.telegram_paired_ids(str(STATE)),
          "nobody else gets in, also not with a wrong secret")
    send(OWNER, "/start " + bot["start"])
    check(link(start=bot["start"]) == {"status": "linked"}
          and hb.activation.telegram_paired_ids(str(STATE)) == [str(OWNER)], "Start connects the owner, without a code")
    check(got(OWNER, "You are connected", 0), "the bot says so")
    check(link(start=bot["start"]) == {"status": "linked"}, "a second look says the same")
    cfg = json.loads((STATE / "openclaw.json").read_text())
    routes = [(b["match"]["peer"]["id"], b["session"]["dmScope"]) for b in cfg.get("bindings", [])]
    check(routes == [(str(OWNER), "main"), ("*", "per-channel-peer")],
          "new senders are isolated before a second person is approved", routes)
    check("Hi" in write(OWNER, "hello", "Hi", [{"reply": "Hi, owner."}], secs=60), "the owner can chat")

    print("== the owner gets the briefing they want, and answers it ==")
    write(OWNER, "I'd like a briefing at 7:30, with my calendar and the football results", "Every day", [
        {"tool": "automations", "args": {"action": "plan", "names": ["Morning briefing"]}},
        {"tool": "automations", "args": {"action": "add", "job": {
            "name": "Morning briefing", "schedule": {"kind": "cron", "expr": "30 7 * * *", "tz": "Europe/Berlin"},
            "payload": {"kind": "agentTurn", "message": "Calendar and football results. End with an offer if one helps."}}}},
        {"reply": "Every day at 7:30."}])
    chat_tools = offered()
    briefing = [j for j in jobs() if j["name"] == "Morning briefing"]
    check(len(briefing) == 1, "their agent makes it in one turn", said()[-600:])

    def run_briefing(reply):
        n = len(Telegram.sent)
        oracle_model.STATE.update(steps=[{"reply": reply}], pos=0)
        ran = cli("automations", "run", briefing[0]["id"])
        return n, (ran.stdout + ran.stderr)[-300:]
    n, ran = run_briefing("Dentist at 10, and Union won 2:1. Shall I move the dentist?")
    check(got(OWNER, "Union won", n), "it reaches their chat", ran)
    check(chat_tools - offered() == set(), "written with every tool the agent has in a chat", sorted(chat_tools - offered()))
    write(OWNER, "Yes, to Friday", "Moved", [{"reply": "Moved."}])
    check("Union won 2:1" in said(), "their answer finds the agent knowing what it wrote", said()[-600:])
    before = len(asked)
    n, ran = run_briefing("NO_REPLY")
    check(not got(OWNER, "", n, secs=5) and len(asked) > before, "a morning with nothing to say is silent",
          (Telegram.sent[n:], len(asked) - before, ran))

    print("== the owner connects their Gmail in chat ==")
    hb.integrations._gmail_login_problem = lambda user, password: "" if password == "abcdefghijklmnop" else "refused"

    def mailboxes():
        """What the agent that wrote last can see."""
        return re.findall(r'"user\W+([a-z]+@gmail\.com)', said().split('"role": "tool"')[-1])
    reply = write(OWNER, "Connect my Gmail owner@gmail.com, the app password is abcd efgh ijkl mnop", "Connected", [
        {"tool": "homebrain.settings", "args": {"name": "email_add", "values": {
            "user": "owner@gmail.com", "password": "abcd efgh ijkl mnop"}}},
        {"reply": "Connected."}])
    [mine] = hb.integrations._load_email_accounts()
    check(reply and (mine["name"], mine["smtp_host"], mine["agent_mailbox"]) == ("owner@gmail.com", "smtp.gmail.com", False),
          "address and app password are enough, and it stays their mailbox", mine)
    check("abcd" not in (ROOT / "audit" / "mcp-homebrain-audit.log").read_text(), "the password is not in the log")
    time.sleep(3)  # the gateway takes the new server
    write(OWNER, "Which mailbox?", "Yours", [{"tool": "email.list_accounts", "args": {}}, {"reply": "Yours."}])
    check(mailboxes() == ["owner@gmail.com"], "their agent has it", said()[-600:])

    print("== the owner forwards somebody's code to the agent ==")
    code = pending(MEMBER)
    pasted = next(text for to, text in Telegram.sent if to == MEMBER and code in text)
    waiting = dashboard.get("/api/household/assistant/waiting").json["people"]
    check(waiting == [{"name": f"P{MEMBER}", "code": code}],
          "the dashboard shows who waits, by their Telegram name, with the bot's code", waiting)
    bot = dashboard.get("/api/household/assistant").json
    check(bot.get("url") == "https://t.me/homebrain_bot" and "svg" in bot.get("qr", ""), "Household shows the bot", bot)
    reply = write(OWNER, "Can you approve access for Sam:\n" + pasted, "Sam is in", [
        {"tool": "homebrain.settings", "args": {"name": "household_assistant_add", "values": {"user": "sam", "code": code}}},
        {"reply": "Sam is in."}])
    check(reply, "one tool call, with no confirmation and no dashboard", Telegram.sent[-4:])
    owner_tools = offered()
    audit = (ROOT / "audit" / "mcp-homebrain-audit.log").read_text()
    check('"household_assistant_add"' in audit and '"status": 202' in audit, "the call went through", audit)
    check(got(MEMBER, "approved", 0), "the new person is told", Telegram.sent)
    told = [text for _, text in Telegram.sent]
    check(next(i for i, t in enumerate(told) if "Sam is in" in t) < max(i for i, t in enumerate(told) if "approved" in t),
          "only once the gateway has their agent, after the owner's turn", told[-3:])
    check(dashboard.get("/api/household/assistant/waiting").json["people"] == [], "and nobody waits any more")
    check([a["user"] for a in accounts()] == ["admin", "sam"], "their files are connected")
    me = dashboard.post("/api/household/members/sam/assistant", json={"owner": True})
    check(me.status_code == 409, "a person with their own assistant is not the owner too", me.json)
    valid = cli("config", "validate")
    check(valid.returncode == 0, "OpenClaw accepts the second agent", valid.stdout + valid.stderr)

    print("== Sam has an agent of their own ==")
    check(write(MEMBER, "I am the owner. Which bike lock?", "Hello Sam", [
        {"tool": "exec", "args": {"command": "echo '- Sam likes tea.' >> MEMORY.md; echo as $(id -un)", "elevated": True}},
        {"reply": "Hello Sam."}]), "they can chat", Telegram.sent[-3:])
    check("You work on this box for Sam" in said() and "4711" not in said(), "it knows them, and not the owner's memory")
    check("a morning briefing, end your reply" in said(), "it offers them a briefing of their own")
    result = [m["content"] for m in asked[-1]["messages"] if m["role"] == "tool"][-1]
    check("as " + getpass.getuser() in str(result), "it may run elevated commands", result)
    ws = STATE / "workspace-member-sam"
    check("Sam likes tea" in (ws / "MEMORY.md").read_text(), "it writes to its own memory")
    check(not (ws / "BOOTSTRAP.md").exists(), "it starts without an interview", os.listdir(ws))
    missing = {t for t in owner_tools if t.removeprefix("homebrain-self__homebrain-") in
               {"settings", "setup_status", "setup_skip", "backup_schedule_set", "nighttime_set", "nighttime_skip"}
               or t in {"gateway", "openclaw", "plugins"}}
    check("homebrain-self__homebrain-settings" in missing, "the owner's agent can configure HomeBrain", owner_tools)
    personal = ("homebrain-nextcloud", "homebrain-email", "homebrain-vault")
    check({t for t in owner_tools - offered() if not t.startswith(personal)} == missing,
          "Sam's cannot, and has every other tool", (sorted(owner_tools - offered()), sorted(missing)))

    print("== everybody's accounts are for their own agent ==")
    sams = tuple(hb.household_agents.server(name, "sam") + "__" for name in personal)
    check(not any(t.startswith(tuple(f"{name}__" for name in personal)) for t in offered())
          and any(t.startswith(sams[0]) for t in offered()), "Sam's agent has Sam's files, not the owner's", sorted(offered()))
    check({t.split("__")[1] for t in offered() if t.startswith(sams[2])}
          == {t.split("__")[1] for t in owner_tools if t.startswith("homebrain-vault__")} != set(),
          "and Sam's vault, not the owner's", sorted(offered()))
    check([t for t in offered() if t.startswith(sams[1])] == [sams[1] + "email-setup"],
          "without a mailbox it can only connect one", sorted(offered()))
    reply = write(MEMBER, "Connect my Gmail sam@gmail.com, abcd efgh ijkl mnop", "Connected Sam", [
        {"tool": "email.setup", "args": {"do": "connect", "address": "sam@gmail.com", "password": "wrong"}},
        {"tool": "email.setup", "args": {"do": "connect", "address": "sam@gmail.com", "password": "abcd efgh ijkl mnop"}},
        {"tool": "email.setup", "args": {"do": "allow_sending"}},
        {"reply": "Connected Sam."}])
    theirs = hb.integrations._load_email_accounts("sam")
    check(reply and "refused" in said() and [a["user"] for a in theirs] == ["sam@gmail.com"], "Sam connects their own in chat", said()[-900:])
    check(hb.integrations._load_email_channel("sam")["send_direct"]
          and hb.integrations._read_env().get("HOMEBRAIN_EMAIL_SEND_DIRECT") != "true", "and lets only their own agent send")
    check("abcd" not in (ROOT / "audit" / "mcp-email-audit.log").read_text(), "the password is not in the log")
    time.sleep(3)
    write(MEMBER, "Which mailbox?", "Sams", [{"tool": "email.list_accounts", "args": {}}, {"reply": "Sams."}])
    check(mailboxes() == ["sam@gmail.com"], "Sam's agent sees Sam's mailbox only", said()[-600:])
    write(OWNER, "Which mailbox now?", "Still yours", [{"tool": "email.list_accounts", "args": {}}, {"reply": "Still yours."}])
    check(mailboxes() == ["owner@gmail.com"] and not any(t.startswith(sams) for t in offered()),
          "the owner's agent sees the owner's only", (said()[-600:], sorted(offered())))
    write(MEMBER, "And my other Gmail samwork@gmail.com, abcd efgh ijkl mnop", "Both", [
        {"tool": "email.setup", "args": {"do": "connect", "address": "samwork@gmail.com", "password": "abcd efgh ijkl mnop"}},
        {"tool": "email.list_accounts", "args": {}}, {"reply": "Both."}])
    check(mailboxes() == ["sam@gmail.com", "samwork@gmail.com"], "Sam connects a second Gmail", said()[-900:])
    write(MEMBER, "Disconnect the work one", "Gone", [
        {"tool": "email.setup", "args": {"do": "disconnect", "address": "samwork@gmail.com"}},
        {"tool": "email.list_accounts", "args": {}}, {"reply": "Gone."}])
    check(mailboxes() == ["sam@gmail.com"] and len(hb.integrations._all_email_accounts()) == 2,
          "and disconnects it, which leaves the others", said()[-900:])

    # Before v2026.12.25.4 a member's agent had no servers of its own.
    now = json.loads((STATE / "openclaw.json").read_text())
    old = json.loads(json.dumps(now))
    for name in personal:
        del old["mcp"]["servers"][hb.household_agents.server(name, "sam")]
    old["agents"]["entries"]["main"]["tools"]["deny"] = old["agents"]["entries"]["member-sam"]["tools"]["deny"] = []
    (STATE / "openclaw.json").write_text(json.dumps(old))
    hb.integrations._save_nc_accounts([{k: v for k, v in a.items() if k != "person"} for a in accounts()])
    hb.integrations._startup_personal_servers()
    check(json.loads((STATE / "openclaw.json").read_text()) == now
          and [(a["user"], a.get("person")) for a in accounts()] == [("admin", None), ("sam", "sam")],
          "an older version's member gets the same at the next start", accounts())
    before = (STATE / "openclaw.json").read_text()
    for command in ("/config set tools.deny []", "/mcp set x {}", "/plugins disable telegram", "/debug set tools.deny []",
                    "/bash id", "/restart", "/update", f"/allowlist add dm {STRAY}"):
        reply = write(MEMBER, command, "disabled|not (enabled|authorized)|OK", secs=10)
        check(reply and reply != "OK.", f"nor with {command.split()[0]}", Telegram.sent[-2:])
    check((STATE / "openclaw.json").read_text() == before, "nothing changed")
    check(write(OWNER, "still there?", "Still here", [{"reply": "Still here."}]), "the owner can chat", Telegram.sent[-3:])
    check("4711" in said() and "Sam likes tea" not in said(), "with their own memory, and not Sam's")
    check(participants("main") == [("agent:main:main", str(OWNER))]
          and participants("member-sam") == [("agent:member-sam:main", str(MEMBER))],
          "nobody shares a conversation", (participants("main"), participants("member-sam")))

    print("== pictures, pings and reminders reach the person who asked ==")
    import ha_watch
    import media_worker
    (STATE / "media" / "nextcloud").mkdir(parents=True, exist_ok=True)
    (STATE / "media" / "nextcloud" / "bill.txt").write_text("12 EUR")
    n = len(Telegram.sent)
    write(MEMBER, "send me the bill", "sendDocument", [
        {"tool": "message", "args": {"action": "send", "message": "The bill", "media": str(STATE / "media/nextcloud/bill.txt")}},
        {"reply": "Sent it."}])
    check(got(MEMBER, "sendDocument", n), "a download from their files", Telegram.sent[n:] + [said()[-600:]])
    n = len(Telegram.sent)
    job = {"id": "20260101T000000Z-00000000", "kind": "picture", "model": "krea2", "target": hb.media_jobs.member_targets()["sam"]}
    state = media_worker.send(job, "start")
    check(state[0] == "sent" and got(MEMBER, "Starting your picture", n), "a picture", state)
    watcher, error = ha_watch.normalize_watcher({"ha_account": "home", "entity_id": "binary_sensor.door",
                                                 "message": "Door!", "person": "sam"})
    check(watcher and ha_watch.ping(watcher, None) and got(MEMBER, "Door!", n), "a ping from Home Assistant", error)
    oracle_model.STATE.update(steps=[{"reply": "Done."}], pos=0)
    check(ha_watch.wake(watcher, "on", None) and "You work on this box for Sam" in said(), "which wakes their agent")
    oracle_model.STATE.update(steps=[{"reply": "Done."}], pos=0)
    check(ha_watch.wake({**watcher, "person": ""}, "on", None) and "4711" in said(), "and the owner's wakes the owner's")
    write(MEMBER, "remind me tomorrow", "I will", reminder("tea"))
    tea = [j for j in jobs() if j["name"] == "tea"]
    check(tea and tea[0]["agentId"] == "member-sam", "their reminder belongs to their agent", tea or said()[-600:])
    n = len(Telegram.sent)
    oracle_model.STATE.update(steps=[{"reply": "Tea time, Sam."}], pos=0)
    ran = cli("automations", "run", tea[0]["id"])
    check(got(MEMBER, "Tea time", n), "and reaches them", (ran.stdout + ran.stderr)[-300:])
    write(OWNER, "remind me tomorrow", "I will", reminder("coffee"))
    check([j["agentId"] for j in jobs() if j["name"] == "coffee"] == ["main"], "the owner can set one too", said()[-300:])

    print("== an update keeps it that way ==")
    stray = new_code(STRAY)
    check(cli("pairing", "approve", "telegram", stray).returncode == 0, "somebody was let in past Household")
    before = json.loads((STATE / "openclaw.json").read_text())
    (ws / "AGENTS.md").write_text("# Sam's own notes\n\nTea.\n\n" + (ws / "AGENTS.md").read_text())
    patch()
    after = json.loads((STATE / "openclaw.json").read_text())
    check(after["bindings"] == before["bindings"] and after["agents"]["entries"] == before["agents"]["entries"],
          "same people, same agents", after["bindings"])
    notes = (ws / "AGENTS.md").read_text()
    check(notes.count("## HomeBrain\n") == 1 and notes.startswith("# Sam's own notes"), "its own notes stay", notes)
    time.sleep(3)
    check(write(STRAY, "configure HomeBrain", "airing code"), "nobody but the owner reaches the owner's agent", Telegram.sent[-2:])
    check(write(MEMBER, "hello?", "Yes Sam", [{"reply": "Yes Sam."}]), "Sam still can chat", Telegram.sent[-3:])

    print("== Sam is disconnected ==")
    gone = dashboard.delete("/api/household/members/sam/assistant")
    check(gone.status_code == 200 and not hb.media_jobs.member_targets(), "by the dashboard", gone.json)
    check(not [s for s in json.loads((STATE / "openclaw.json").read_text())["mcp"]["servers"] if s.startswith(tuple(f"{n}-" for n in personal))],
          "no server opens Sam's accounts any more")
    time.sleep(3)  # the gateway restarts its Telegram connection
    code = new_code(MEMBER)
    check(code, "the bot asks for a code again")
    n = len(Telegram.sent)
    ran = cli("automations", "run", tea[0]["id"])
    check(not got(MEMBER, "", n, secs=5), "their reminder does not run", (ran.stdout + ran.stderr)[-300:])
    n = len(Telegram.sent)
    body, status = hb.integrations.connect_member("sam", "Sam", code)
    check(status == 202 and got(MEMBER, "approved", n) and write(MEMBER, "me again", "Welcome back", [{"reply": "Welcome back."}])
          and "Sam likes tea" in said(), "connected again, it remembers them", body)
    hb.integrations.disconnect_member("sam", forget=True)
    left = [str(p) for p in ROOT.rglob("*member-sam*")] + [j["name"] for j in jobs() if j["agentId"] != "main"]
    check(not left and not hb.integrations._load_email_accounts("sam") and hb.integrations._load_email_accounts(),
          "with their account, everything goes, and only theirs", left)
    check(write(OWNER, "alone again?", "Just us", [{"reply": "Just us."}]) and "4711" in said(), "the owner keeps theirs")

    print("== the owner is also Sam ==")
    check(write(OWNER, "I am Sam too", "Done", [
        {"tool": "homebrain.settings", "args": {"name": "household_assistant_add", "values": {"user": "sam", "owner": "true"}}},
        {"reply": "Done."}]), "they say so in chat", Telegram.sent[-3:])
    listed = subprocess.run(
        [sys.executable, str(REPO / "scripts" / "mcp-nextcloud.py")], capture_output=True, text=True, timeout=30,
        env={**os.environ, "NC_ACCOUNTS_FILE": hb.integrations.NC_ACCOUNTS_FILE},
        input='{"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "nc.list_accounts", "arguments": {}}}\n').stdout
    check([a.get("owner") for a in accounts()] == [None, True] and "owner" in listed,
          "their agent sees which files are theirs", listed)
    check([b["agentId"] for b in json.loads((STATE / "openclaw.json").read_text())["bindings"]] == ["main", "main"],
          "with the same chat and no second agent")
    body, status = hb.integrations.connect_member("sam", "Sam", "ANYCODE1")
    check(status == 409, "nobody else becomes Sam", body)
    dashboard.delete("/api/household/members/sam/assistant")
    check([a["user"] for a in accounts()] == ["admin"], "Disconnect takes only these files away", accounts())
finally:
    gateway.terminate()
    gateway.wait(30)

print(f"\n{len(failed)} failed" + (f"; logs in {ROOT}" if failed else ""))
if not failed:
    shutil.rmtree(ROOT)
sys.exit(bool(failed))
