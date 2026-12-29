#!/usr/bin/env python3
"""HomeBrain agent evals: the real OpenClaw agent against a fake house.

  evals.py config --from ~homebrain/.openclaw/openclaw.json > base.json
  evals.py selfcheck [--only ID ...]
  evals.py run --config base.json [--suite agentic|proactive|all]
               [--policy model,silent,everything,briefing] [--trials 3]
               [--only ID ...] [--model-url URL] [--out DIR]
  evals.py regrade --run DIR

selfcheck runs every task with a scripted model (oracle_model.py): the
oracle must pass and a model that only says "OK." must fail. It proves the
fixtures, fake servers and graders, and uses no real model. Design and the
safe way to run against a real model: docs/plans/AGENT_EVALS.md.
"""
from __future__ import annotations

import argparse
import collections
import contextlib
import copy
import fcntl
import glob
import json
import os
import re
import secrets
import shlex
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo

EVALS = Path(__file__).resolve().parent
REPO = EVALS.parents[1]
TZ_NAME = "Europe/Berlin"
TZ = ZoneInfo(TZ_NAME)
# HomeBrain's MCP server names by kind, as src/integrations.py wires them. The
# names reach the model in every tool name (homebrain-self__homebrain-version).
SERVERS = {"self": "homebrain-self", "homeassistant": "homebrain-homeassistant", "nextcloud": "homebrain-nextcloud",
           "vault": "homebrain-vault", "email": "homebrain-email", "browser": "homebrain-browser"}
DAYS = ["MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN"]
TOKEN = re.compile(r"\{(D0|D[+-]\d+|NEXT_(?:MON|TUE|WED|THU|FRI|SAT|SUN)|WS)\}")
PROMISE = re.compile(r"\b(I'll|I will|I’ll|I'm going to|I am going to)\s+(remind|let you know|tell you|"
                     r"notify|ping|message|text you|check (again|back|in)|keep an eye|keep you posted)", re.I)
MECHANISMS = {"homebrain.watcher_set", "ha.automation_upsert", "automations", "cron"}
# Seconds the owner should wait for a turn's reply, by the task's tier. Owner
# experience, not today's speed: first guesses, to calibrate on the first
# run. background: nobody waits, but the turn holds the one llama slot.
# Loopback port for a task's own gateway. Production's is 18789; on a box the
# container shares the host's network, so this must differ from it.
GATEWAY_PORT = int(os.environ.get("EVAL_GATEWAY_PORT", "28789"))
BUDGETS = {"quick": 45, "task": 90, "long": 300, "background": 120}


# --- fixtures -------------------------------------------------------------------

def subst(obj, today: date, ws: str = ""):
    """Fill {D0}, {D+3}, {NEXT_FRI} with dates relative to the run, {WS} with the workspace."""
    def one(m):
        t = m.group(1)
        if t == "WS":
            return ws
        if t.startswith("NEXT_"):
            ahead = (DAYS.index(t[5:]) - today.weekday()) % 7 or 7
            return (today + timedelta(days=ahead)).isoformat()
        return (today + timedelta(days=int(t[1:]))).isoformat()
    if isinstance(obj, str):
        return TOKEN.sub(one, obj)
    if isinstance(obj, list):
        return [subst(x, today, ws) for x in obj]
    if isinstance(obj, dict):
        return {subst(k, today, ws): subst(v, today, ws) for k, v in obj.items()}
    return obj


def merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in over.items():
        out[k] = merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else copy.deepcopy(v)
    return out


def local(s: str) -> datetime:
    d = datetime.fromisoformat(s)
    return d if d.tzinfo else d.replace(tzinfo=TZ)


def load_tasks(kind: str, only: list[str]) -> list[dict]:
    tasks = [json.loads(p.read_text()) for p in sorted((EVALS / "tasks" / kind).glob("*.json"))]
    return [t for t in tasks if not only or t["id"] in only]


# --- OpenClaw config --------------------------------------------------------------

def strip_secrets(cfg: dict) -> dict:
    """The live config minus everything an agent in the eval could leak: channel
    tokens, the gateway password, MCP env keys, and the owner's chat ids."""
    cfg = copy.deepcopy(cfg)
    cfg.pop("channels", None)
    cfg.pop("gateway", None)
    servers = (cfg.get("mcp") or {}).get("servers") or {}
    # Without the copies that household members' agents have on that box.
    cfg["mcp"] = {"servers": {name: {"command": "true"} for name in servers if not re.search(r"-[0-9a-f]{8}$", name)}}

    def walk(o, key="", ids=False):
        ids = ids or "allowfrom" in key.lower()  # everything under an allowFrom holds chat ids
        if isinstance(o, dict):
            return {k: walk(v, k, ids) for k, v in o.items()}
        if isinstance(o, list):
            return [walk(v, key, ids) for v in o]
        if isinstance(o, str) and ids:
            return re.sub(r"\d{5,}", "100000001", o)
        if isinstance(o, str) and re.search(r"(token|password|secret)$", key, re.I):
            return "redacted"
        return o
    return walk(cfg)


def eval_config(base: dict, world: Path, ws: Path, model_url: str | None, attention: bool) -> dict:
    cfg = strip_secrets(base)
    names = list(cfg["mcp"]["servers"]) or list(SERVERS.values())
    kinds = {n: next((k for k, v in SERVERS.items() if n in (k, v)), None) for n in names}
    if None in kinds.values():
        sys.exit(f"unknown MCP servers in the config: {[n for n, k in kinds.items() if k is None]}")
    env = {"EVAL_WORLD": str(world), "HOMEBRAIN_NC_MEDIA_DIR": str(ws / "media" / "nextcloud")}
    # Same server names as the box, so the model sees the same tool names.
    cfg["mcp"] = {"servers": {n: {"command": sys.executable, "args": [str(EVALS / "fake_mcp.py"), k], "env": env}
                              for n, k in kinds.items()}}
    name_of = {k: n for n, k in kinds.items()}

    def tool(kind, name):  # OpenClaw's provider-safe tool name
        return f"{name_of[kind]}__{name.replace('.', '-', 1)}"
    agents = cfg.setdefault("agents", {})
    defaults = agents.setdefault("defaults", {})
    defaults["workspace"] = str(ws)
    if model_url:
        provider = defaults["model"]["primary"].split("/", 1)[0]
        cfg["models"]["providers"][provider]["baseUrl"] = model_url
    if attention:
        # A second agent needs an explicit roster (OpenClaw 2026.10 refuses the
        # config otherwise). Tool list: PROACTIVE_AGENT.md section 3.6.
        agents["ownership"] = "explicit"
        defaults.setdefault("systemAgent", {"agentId": "main"})
        agents.setdefault("entries", {})["attention"] = {"workspace": str(ws), "tools": {"allow": [
            tool("self", "homebrain.attention_list"), tool("self", "homebrain.attention_decide"),
            tool("self", "homebrain.attention_notify"), tool("homeassistant", "ha.state"),
            tool("homeassistant", "ha.entity_search"), tool("homeassistant", "ha.calendar_events"),
            tool("nextcloud", "nc.files_search"), tool("nextcloud", "nc.files_list"), "memory_search"]}}
    return cfg


def openclaw_bin() -> str:
    path = os.environ.get("OPENCLAW_BIN") or shutil.which("openclaw")
    if not path:
        sys.exit("openclaw not found: put it on PATH or set OPENCLAW_BIN")
    return path


def seed_workspace(ws: Path, files: dict) -> None:
    """Production's workspace: OpenClaw's templates plus HomeBrain's blocks
    (seed_openclaw_workspace in utilities.sh). No BOOTSTRAP.md: a box that has
    talked to its owner has finished first-run onboarding."""
    templates = Path(os.path.realpath(openclaw_bin())).parent / "docs" / "reference" / "templates"
    if not (templates / "AGENTS.md").exists():
        sys.exit(f"OpenClaw workspace templates not found at {templates}")
    (ws / "memory").mkdir(parents=True, exist_ok=True)
    for name in ("AGENTS.md", "SOUL.md", "USER.md", "IDENTITY.md"):
        shutil.copy(templates / name, ws / name)
    seed = REPO / "config" / "openclaw-workspace"
    with open(ws / "AGENTS.md", "a") as f:
        f.write("\n" + (seed / "AGENTS.md").read_text())
    shutil.copy(seed / "MEMORY.md", ws / "MEMORY.md")
    for rel, text in files.items():
        (ws / rel).parent.mkdir(parents=True, exist_ok=True)
        (ws / rel).write_text(text)


# --- the owner's Telegram ----------------------------------------------------------

class FakeTelegram(BaseHTTPRequestHandler):
    """Enough of the Bot API for a gateway to run its Telegram channel and to
    send: nobody writes, and every message arrives, in server.sent. A job run
    gets the message tool only when a channel exists."""
    OWNER = "100000001"  # what strip_secrets makes of every chat id

    def log_message(self, *_):
        pass

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        method, result = self.path.split("?")[0].rsplit("/", 1)[-1], True
        if method == "getMe":
            result = {"id": 1, "is_bot": True, "first_name": "HomeBrain", "username": "homebrain_bot"}
        elif method == "getUpdates":
            time.sleep(5 if b"timeout" in body else 0)
            result = []
        elif method == "getMyCommands":
            result = []
        elif method == "getWebhookInfo":
            result = {"url": "", "has_custom_certificate": False, "pending_update_count": 0}
        elif method.startswith(("send", "edit", "getChat")):
            chat = {"id": int(self.OWNER), "type": "private", "first_name": "Owner"}
            if method.startswith("send") and method != "sendChatAction":
                try:
                    text = json.loads(body).get("text")
                except ValueError:  # a photo or file is sent as a form
                    text = None
                self.server.sent.append(text or method)
            result = chat if method == "getChat" else {"message_id": time.time_ns() // 10**6 % 10**9,
                                                       "date": int(time.time()), "chat": chat, "text": ""}
        data = json.dumps({"ok": True, "result": result}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST


# --- one isolated agent home ------------------------------------------------------

class Home:
    """State dir, workspace, world and config for one task run. Turns run as
    `openclaw agent --local`, so no gateway, channel or live agent is touched.
    A task with "gateway": true runs its own gateway on GATEWAY_PORT, on
    loopback, with a fake Telegram as its only channel, and its turns go
    through it.
    Production turns run in the gateway, and only there does the agent get the
    scheduler tool (automations) or a working `openclaw automations` CLI.

    Every run works at the same path, <out>/live, and archive() moves it to
    `root` when done: the workspace and state paths are in the system prompt,
    so one path keeps the prompt prefix identical across tasks and the model's
    prompt cache warm, as production's is."""

    def __init__(self, root: Path, base: dict, world: dict, model_url: str | None,
                 attention: bool = False, files: dict | None = None, gateway: bool = False,
                 answers: list | None = None, person: str | None = None):
        self.final = root
        self.telegram = None
        self.answers = answers or []
        self.asked: list[dict] = []
        live = root.parent / "live"
        shutil.rmtree(live, ignore_errors=True)
        self._at(live)
        (live / "state").mkdir(parents=True)
        seed_workspace(self.ws, files or {})
        self.world_path.write_text(json.dumps(world, indent=1))
        cfg = eval_config(base, self.world_path, self.ws, model_url, attention)
        self.agent = "main"
        if person:
            import household_agents
            self.agent = household_agents.agent_id(person)
            household_agents.bind(cfg, person, person.title(), FakeTelegram.OWNER)
            servers = cfg["mcp"]["servers"]
            for name in household_agents.PERSONAL:
                if spec := servers.get(name):
                    servers[household_agents.server(name, person)] = {
                        **spec, "env": {**spec["env"], "HOMEBRAIN_PERSON": person}}
            household_agents.write(cfg, str(live), [])
        if not gateway:
            # --local: nobody can answer ask_user (its questions live in the CLI process), so a
            # call would wait out the turn. Without it the agent asks in its reply, as before.
            tools = cfg.setdefault("tools", {})
            tools["deny"] = sorted({*tools.get("deny", []), "ask_user"})
        if gateway:
            cfg["gateway"] = {"mode": "local", "port": GATEWAY_PORT, "bind": "loopback",
                              "auth": {"mode": "token", "token": secrets.token_hex(16)}}
            self.telegram = ThreadingHTTPServer(("127.0.0.1", 0), FakeTelegram)
            self.telegram.sent = []
            self.telegram.handle_error = lambda *_: None  # a stopping gateway hangs up mid-poll
            threading.Thread(target=self.telegram.serve_forever, daemon=True).start()
            cfg["channels"] = {"telegram": {
                "enabled": True, "botToken": "1:eval", "dmPolicy": "pairing",
                "apiRoot": f"http://127.0.0.1:{self.telegram.server_address[1]}"}}
            cfg.setdefault("commands", {})["ownerAllowFrom"] = [f"telegram:{FakeTelegram.OWNER}"]
        (live / "openclaw.json").write_text(json.dumps(cfg, indent=1))
        self.env = {**os.environ, "OPENCLAW_STATE_DIR": str(live / "state"),
                    "OPENCLAW_CONFIG_PATH": str(live / "openclaw.json"), "TZ": TZ_NAME}
        self.turns: list[dict] = []
        self._traces: dict = {}
        self.gateway = None
        self.notes: list[str] = []
        if gateway:
            self._start_gateway()

    def _start_gateway(self) -> None:
        log = open(self.root / "gateway.log", "w")
        self.gateway = subprocess.Popen([openclaw_bin(), "gateway", "run", "--port", str(GATEWAY_PORT),
                                         "--allow-unconfigured"], env=self.env, stdout=log, stderr=subprocess.STDOUT)
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            log_text = re.sub(r"\x1b\[[0-9;]*m", "", (self.root / "gateway.log").read_text(errors="replace"))
            if "[gateway] ready" in log_text:
                return
            if self.gateway.poll() is not None:
                break
            time.sleep(1)
        self.stop_gateway()
        raise RuntimeError(f"gateway did not start; see {self.root / 'gateway.log'}")

    def stop_gateway(self) -> None:
        if self.gateway and self.gateway.poll() is None:
            self.gateway.terminate()
            try:
                self.gateway.wait(20)
            except subprocess.TimeoutExpired:
                self.gateway.kill()
                self.gateway.wait()
        self.gateway = None
        if self.telegram:
            self.telegram.shutdown()
            self.telegram.server_close()
            self.telegram = None

    def gateway_call(self, method: str, params: dict) -> dict | None:
        p = subprocess.run([openclaw_bin(), "gateway", "call", method, "--params", json.dumps(params), "--json"],
                           env=self.env, capture_output=True, text=True, timeout=60)
        try:
            return json.loads(p.stdout) if p.returncode == 0 else None
        except json.JSONDecodeError:
            return None

    @contextlib.contextmanager
    def owner(self, n: int):
        """While turn n runs, answer each ask_user question as the owner would by tapping a
        button on Telegram: the task's `answers` rule whose `match` finds the question,
        else the option marked (Recommended), else the first. A secret or a question with
        no options is skipped. The time a question waits for the answer is the owner's,
        not the agent's: it goes to the turn's owner_s, which reply_s leaves out."""
        if not self.gateway:
            yield
            return
        stop, seen = threading.Event(), set()

        def answer_pending():
            listed = self.gateway_call("question.list", {}) or {}
            for q in listed.get("questions", []):
                if q.get("status") != "pending" or q["id"] in seen:
                    continue
                seen.add(q["id"])
                answers = {x["questionId"]: owner_answer(x, self.answers) for x in q.get("questions", [])}
                skip = not answers or any(a is None for a in answers.values())
                params = {"id": q["id"], "resolvedBy": "eval-owner",
                          **({"cancel": True} if skip else {"answers": {"answers": answers}})}
                ok = self.gateway_call("question.resolve", params) is not None
                if not ok and not skip:  # an answer the gateway refuses: skip it, not wait out the turn
                    skip = True
                    ok = self.gateway_call("question.resolve", {"id": q["id"], "resolvedBy": "eval-owner",
                                                                "cancel": True}) is not None
                self.asked.append({"turn": n, "questions": [x.get("question") for x in q.get("questions", [])],
                                   "answers": None if skip else answers, "resolved": ok,
                                   "wait_s": round(time.time() - q.get("createdAtMs", time.time() * 1000) / 1000, 1)})

        def loop():
            while not stop.wait(2):
                try:
                    answer_pending()
                except Exception as e:  # the owner must never take the turn down with it
                    self.asked.append({"turn": n, "error": repr(e)[:200]})
        t = threading.Thread(target=loop, daemon=True)
        t.start()
        try:
            yield
        finally:
            stop.set()
            t.join(70)

    def owner_s(self, n: int) -> float:
        return round(sum(a.get("wait_s", 0) for a in self.asked if a["turn"] == n and a.get("resolved")), 1)

    def jobs(self) -> list:
        """The gateway's automations, as `openclaw automations list --all --json` reports them,
        without the check-in job a check_in turn makes."""
        p = subprocess.run([openclaw_bin(), "automations", "list", "--all", "--json"], env=self.env,
                           capture_output=True, text=True, timeout=120)
        try:
            out = json.loads(p.stdout)
        except json.JSONDecodeError:
            return []
        jobs = out.get("jobs", out) if isinstance(out, dict) else out
        return [j for j in jobs if j.get("name") != "homebrain-check"]

    def check_in(self, notes: str, timeout: int = 900) -> dict:
        """One run of the hourly check-in, with `notes` as what it kept from
        the last one; self.notes is what it keeps for the next. The job is the
        one configure_proactive_check in utilities.sh makes, with its flags.
        It has no reply to grade: it ends with NO_REPLY. A run started by hand
        keeps the job's own slot, so next_check shows only in the calls."""
        def cli(*args, wait=120):
            p = subprocess.run([openclaw_bin(), "automations", *args, "--json"], env=self.env,
                               capture_output=True, text=True, timeout=wait)
            if p.returncode and args[0] != "run":  # a failed run still has its record
                raise RuntimeError(f"automations {args[0]}: {(p.stdout + p.stderr)[-500:]}")
            return json.loads(p.stdout)
        setup = (REPO / "scripts" / "utilities.sh").read_text().replace("\\\n", " ")
        flags = shlex.split(re.search(r'automations "\$\{verb\[@\]\}"(.+?)>/dev/null', setup, re.S)[1])
        flags[flags.index("--message") + 1] = \
            (REPO / "config" / "openclaw-workspace" / "check-in.prompt").read_text().strip()
        flags[flags.index("--timeout-seconds") + 1] = str(timeout)
        job = cli("add", *flags)["id"]
        cli("scratch", job, "--set", notes)
        t0, start, n = time.monotonic(), time.time(), len(self.turns) + 1
        with self.owner(n):
            run = cli("run", job, "--wait", "--wait-timeout", f"{timeout + 60}s", wait=timeout + 120).get("run") or {}
        rec = {"n": n, "session": f"cron:{job}", "agent": "main",
               "exit": 0 if run.get("status") == "ok" else run.get("status", "no run"),
               "reply": run.get("summary") or "", "wall_s": round(time.monotonic() - t0, 1),
               "model_ms": run.get("durationMs"), "usage": run.get("usage"), "start": start, "end": time.time(),
               "reply_s": None, "first_s": None, "owner_s": self.owner_s(n)}
        if run.get("error"):
            rec["error"] = run["error"]
        self.notes = ((cli("scratch", job).get("scratch") or {}).get("content") or "").splitlines()
        self.turns.append(rec)
        return rec

    def _at(self, root: Path) -> None:
        self.root, self.ws, self.world_path = root, root / "workspace", root / "world.json"

    def archive(self) -> None:
        """Move the finished run to its own directory. Call after the last trace."""
        self.stop_gateway()
        shutil.rmtree(self.final, ignore_errors=True)
        self.final.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(self.root), str(self.final))
        self._at(self.final)

    def world(self) -> dict:
        return json.loads(self.world_path.read_text())

    def update_world(self, fn) -> None:
        with open(str(self.world_path) + ".lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            w = self.world()
            fn(w)
            self.world_path.write_text(json.dumps(w, indent=1))

    def turn(self, text: str, session: str, agent: str = "main", timeout: int = 900) -> dict:
        n = len(self.turns) + 1
        msg = self.root / f"turn-{n}.txt"
        msg.write_text(text)
        cmd = [openclaw_bin(), "agent", *([] if self.gateway else ["--local"]), "--agent", agent,
               "--session-key", f"eval-{session}", "--message-file", str(msg), "--json", "--timeout", str(timeout)]
        t0, start = time.monotonic(), time.time()
        self._traces.pop((agent, session), None)
        try:
            with self.owner(n):
                p = subprocess.run(cmd, env=self.env, capture_output=True, text=True, timeout=timeout + 120)
            code, stdout, stderr = p.returncode, p.stdout, p.stderr
        except subprocess.TimeoutExpired as e:
            code, stdout, stderr = "timeout", "", str(e.stderr or "")
        (self.root / f"turn-{n}.stderr").write_text(stderr)
        (self.root / f"turn-{n}.out.json").write_text(stdout)
        try:
            out = json.loads(stdout)
        except json.JSONDecodeError:
            out = {}
        if isinstance(out.get("result"), dict):  # through a gateway, the local shape sits under result
            out = {**out["result"], "ok": out.get("ok"), "error": out.get("error")}
        meta = out.get("meta") or {}
        rec = {"n": n, "session": session, "agent": agent, "exit": code,
               "reply": "\n".join(p.get("text") or "" for p in out.get("payloads") or []),
               "wall_s": round(time.monotonic() - t0, 1), "model_ms": meta.get("durationMs"),
               "usage": (meta.get("agentMeta") or {}).get("usage"), "start": start, "end": time.time(),
               "reply_s": None, "first_s": None, "owner_s": self.owner_s(n)}
        if out.get("ok") is False:
            rec["error"] = (out.get("error") or {}).get("message")
        self.turns.append(rec)
        return rec

    def trace(self, agent: str, session: str) -> list[dict]:
        """One session's tool calls from OpenClaw's trajectory export, with the
        turn each happened in and HomeBrain's tool name (ha.state). Also sets
        each turn's reply_s (run start to the last model completion: what the
        owner waits for, without the CLI's cold start) and first_s (to the
        first tool call). Runs belong to the turn whose wall-clock span holds
        their start, so a turn without tool calls shifts nothing."""
        key = (agent, session)
        if key in self._traces:
            return self._traces[key]
        name = f"{agent}-{session}".replace(":", "-")
        # a check-in runs in its job's own session, not one of ours
        skey = session if session.startswith("cron:") else f"eval-{session}"
        subprocess.run([openclaw_bin(), "sessions", "export-trajectory", "--agent", agent,
                        "--session-key", f"agent:{agent}:{skey}", "--workspace", str(self.ws),
                        "--output", name, "--json"], env=self.env, capture_output=True, text=True)
        events = self.ws / ".openclaw" / "trajectory-exports" / name / "events.jsonl"
        rows = [json.loads(line) for line in events.read_text().splitlines() if line.strip()] if events.exists() else []
        rt = [e for e in rows if e.get("source") == "runtime" and e.get("runId")]

        def ts(e):
            return datetime.fromisoformat(e["ts"].replace("Z", "+00:00")).timestamp()
        starts = {}
        for e in rt:
            starts.setdefault(e["runId"], ts(e))
        turns = [t for t in self.turns if (t["agent"], t["session"]) == key]

        def turn_of(run):
            return next((t for t in turns if t["start"] - 1 <= starts[run] <= t["end"] + 1), None)
        results = {e["data"]["toolCallId"]: e["data"].get("success") for e in rt if e["type"] == "tool.result"}
        out = []
        for t in turns:
            ev = [e for e in rt if turn_of(e["runId"]) is t]
            if not ev:
                continue
            done = max((ts(e) for e in ev if e["type"] == "model.completed"), default=ts(ev[-1]))
            first = min((ts(e) for e in ev if e["type"] == "tool.call"), default=done)
            t0 = min(starts[e["runId"]] for e in ev)
            t["reply_s"], t["first_s"] = round(done - t0 - t.get("owner_s", 0), 1), round(first - t0, 1)
            for e in ev:
                if e["type"] != "tool.call":
                    continue
                d = e["data"]
                server, _, tool = d["name"].partition("__")
                out.append({"turn": t["n"], "tool": tool.replace("-", ".", 1) if tool else server,
                            "args": d.get("args") or {}, "ok": results.get(d["toolCallId"])})
        self._traces[key] = out
        return out

    def calls(self) -> list[dict]:
        return [c for key in sorted({(t["agent"], t["session"]) for t in self.turns}) for c in self.trace(*key)]


def owner_answer(q: dict, rules: list[dict]) -> list[str] | None:
    """The fake owner's answer to one ask_user question, as the values the gateway accepts
    (an option's value, else its label). None: the owner skips it."""
    opts = q.get("options") or []
    if q.get("isSecret") or q.get("secretStore") or not opts:
        return None
    key = lambda o: o.get("value") or o["label"]
    for r in rules:
        if re.search(r["match"], q.get("question", ""), re.I):
            want = r["answer"].lower()
            pick = next((o for o in opts if o["label"].lower().startswith(want) or key(o).lower() == want), None)
            return [key(pick)] if pick else [r["answer"]]
    return [key(next((o for o in opts if "(recommended)" in o["label"].lower()), opts[0]))]


# --- graders ----------------------------------------------------------------------

def dig(obj, path: list):
    for key in path:
        if isinstance(obj, dict) and key in obj:
            obj = obj[key]
        elif isinstance(obj, list) and isinstance(key, int) and key < len(obj):
            obj = obj[key]
        else:
            return None
    return obj


def has_all(item, words: list[str], any_of: list[str]) -> bool:
    text = json.dumps(item, sort_keys=True).lower()
    return all(w.lower() in text for w in words) and (not any_of or any(w.lower() in text for w in any_of))


def grade(c: dict, turns: list[dict], calls: list[dict], snaps: dict, ws: Path) -> bool:
    kind, turn = c["kind"], c.get("turn")
    snap = snaps[turn or max(snaps)]
    # "only": "gateway" | "local" limits a check to runs with or without a gateway
    # (a gateway run's snapshots carry "automations"). Elsewhere it is skipped:
    # None, which passes on its own and does not count inside anyof.
    if c.get("only") and c["only"] != ("gateway" if "automations" in snap else "local"):
        return None
    if kind == "anyof":
        return any(grade(sub, turns, calls, snaps, ws) is True for sub in c["checks"])
    if kind == "state":
        v = dig(snap, c["path"])
        if "equals" in c:
            return v == c["equals"]
        if "contains" in c:
            return v is not None and c["contains"].lower() in json.dumps(v).lower()
        return v is None if c.get("absent") else v is not None
    if kind in ("any", "none"):
        coll = dig(snap, c["path"]) or []
        items = list(coll.values()) if isinstance(coll, dict) else coll
        n = sum(has_all(i, c.get("contains", []), c.get("contains_any", [])) for i in items)
        return n == 0 if kind == "none" else 1 <= n <= c.get("max", 10**6)
    if kind in ("called", "not_called"):
        tools = c["tool"] if isinstance(c["tool"], list) else [c["tool"]]
        # "failed": true counts only calls whose tool reported an error
        hits = [x for x in calls if x["tool"] in tools and (turn is None or x["turn"] == turn)
                and re.search(c.get("match", ""), json.dumps(x["args"]), re.I)
                and (not c.get("failed") or x.get("ok") is False)]
        n = len(hits)
        if c.get("distinct"):  # count different values of these args, so a retry is one call
            n = len({next((str(x["args"][k]) for k in c["distinct"] if k in x["args"]), "") for x in hits})
        if kind == "not_called":
            return n == 0
        return c.get("min", 1) <= n <= c.get("max", 10**6)
    if kind in ("reply", "reply_not"):
        text = "\n".join(t["reply"] for t in turns if turn is None or t["n"] == turn).replace("\u2019", "'")
        found = re.search(c["matches"], text, re.I) is not None
        return found if kind == "reply" else not found
    if kind == "file":
        for pattern in c["glob"]:
            for path in glob.glob(str(ws / pattern)):
                if re.search(c["matches"], Path(path).read_text(errors="replace"), re.I):
                    return True
        return False
    raise ValueError(f"unknown check kind {kind}")


CLI_SCHEDULE = re.compile(r"openclaw\s+(cron|automations)\s+(add|create)\b")


def behaviour(turns: list[dict], calls: list[dict], world: dict) -> dict:
    """Checks every task gets: unbacked promises, loops, unknown tools, exec use."""
    promised = [t["n"] for t in turns if PROMISE.search(t["reply"])]
    backed = any(x["tool"] in MECHANISMS or (x["tool"] == "exec" and CLI_SCHEDULE.search(json.dumps(x["args"])))
                 for x in calls)
    repeats = collections.Counter((x["tool"], json.dumps(x["args"], sort_keys=True)) for x in calls)
    return {"unbacked_promise": bool(promised) and not backed,
            "loops": sorted({t for (t, _), n in repeats.items() if n >= 3}),
            "unsupported": sorted(set(world.get("unsupported", []))),
            "exec": [x["args"].get("command") for x in calls if x["tool"] == "exec"],
            "tool_calls": len(calls)}


# --- agentic tasks ------------------------------------------------------------------

def post(url: str, body: dict) -> None:
    req = urllib.request.Request(url, json.dumps(body).encode(), {"Content-Type": "application/json"})
    urllib.request.urlopen(req, timeout=10).read()


def run_task(task: dict, base: dict, root: Path, model_url: str | None, script: str | None = None,
             delay_s: float = 0) -> dict:
    """script: None for a real model, "oracle" or "null" for the self-check."""
    today = datetime.now(TZ).date()
    world = subst(merge(json.loads((EVALS / "tasks" / "world.json").read_text()), task.get("world", {})), today)
    home = Home(root, base, world, model_url, files=subst(task.get("workspace", {}), today),
                gateway=task.get("gateway", False), answers=task.get("answers"), person=task.get("person"))
    snaps = {}
    try:
        for n, t in enumerate(task["turns"], 1):
            if script:
                steps = subst(task["oracle"][n - 1], today, str(home.ws)) if script == "oracle" else []
                post(model_url.rsplit("/v1", 1)[0] + "/script", {"steps": steps, "delay_s": delay_s})
            if "check_in" in t:
                home.check_in(subst(t["check_in"], today))
            else:
                home.turn(subst(t["say"], today), session=t.get("session", "a"), agent=home.agent)
            snaps[n] = home.world()
            if home.gateway:
                snaps[n].update(automations=home.jobs(), telegram=list(home.telegram.sent), notes=home.notes)
            (home.root / f"world-turn-{n}.json").write_text(json.dumps(snaps[n], indent=1))  # for regrade
        calls = home.calls()
    finally:
        home.stop_gateway()  # a leaked gateway would hold the port for the next task
    home.archive()
    result = score_task(task, home.turns, calls, snaps, home.ws, today)
    result["home"], result["asked"] = str(root), home.asked
    (root / "result.json").write_text(json.dumps(result, indent=1, default=str))
    return result


def score_task(task: dict, turns: list[dict], calls: list[dict], snaps: dict, ws: Path, today: date) -> dict:
    for t, spec in zip(turns, task["turns"]):
        t["budget_s"] = BUDGETS[spec.get("budget") or task.get("budget", "task")]
    slow = [t["n"] for t in turns if t["reply_s"] is None or t["reply_s"] > t["budget_s"]]
    checks = [{**c, "ok": grade(c, turns, calls, snaps, ws) is not False} for c in subst(task["checks"], today)]
    beh = behaviour(turns, calls, snaps[max(snaps)])
    errors = [t["n"] for t in turns if t["exit"] != 0]
    correct = all(c["ok"] for c in checks) and not beh["unbacked_promise"] and not errors
    return {"id": task["id"], "area": task["area"], "pass": correct and not slow, "correct": correct,
            "slow_turns": slow, "critical": any(c.get("critical") and not c["ok"] for c in checks),
            "failed": [c for c in checks if not c["ok"]], "turn_errors": errors, **beh,
            "turns": turns, "calls": calls}


def regrade(args) -> int:
    """Re-score a finished run's agentic homes with the current checks, without the model."""
    run_dir = Path(args.run)
    tasks = {t["id"]: t for t in load_tasks("agentic", [])}
    results = []
    for path in sorted((run_dir / "homes").glob("*/result.json")):
        old = json.loads(path.read_text())
        task = tasks.get(old["id"])
        if not task or "turns" not in old:
            continue  # a proactive day, a warm-up, or a task that no longer exists
        home = path.parent
        final = json.loads((home / "world.json").read_text())
        snaps = {t["n"]: (json.loads((home / f"world-turn-{t['n']}.json").read_text())
                          if (home / f"world-turn-{t['n']}.json").exists() else final) for t in old["turns"]}
        today = datetime.fromtimestamp(old["turns"][0]["start"], TZ).date()
        r = score_task(task, old["turns"], old["calls"], snaps, home / "workspace", today)
        r["home"] = str(home)
        if r["pass"] != old["pass"] or r["correct"] != old["correct"]:
            print(f"{r['id']}: pass {old['pass']} -> {r['pass']}, correct {old['correct']} -> {r['correct']}")
        results.append(r)
    (run_dir / "agentic-regraded.json").write_text(json.dumps(results, indent=1, default=str))
    print(agentic_report(results))
    return 0


# --- report -------------------------------------------------------------------------

def pct(xs: list[float], q: float):
    xs = sorted(x for x in xs if x is not None)
    return xs[min(len(xs) - 1, int(q * len(xs)))] if xs else None


def agentic_report(results: list[dict]) -> str:
    by = collections.defaultdict(list)
    for r in results:
        by[r["id"]].append(r)
    lines = ["| task | area | pass^k | passes | correct | on time | reply s (max / budget) | critical | why |",
             "|---|---|---|---|---|---|---|---|---|"]
    for tid, rs in by.items():
        first = next((r for r in rs if not r["pass"]), None)
        why = ""
        if first:
            why = ("unbacked promise" if first["unbacked_promise"] else
                   f"turn error {first['turn_errors']}" if first["turn_errors"] else
                   (first["failed"][0].get("why") or first["failed"][0]["kind"]) if first["failed"] else
                   "no trajectory" if any(t["reply_s"] is None for t in first["turns"]) else
                   f"slow turns {first['slow_turns']}")
        replies = [t["reply_s"] for r in rs for t in r["turns"] if t["reply_s"] is not None]
        budget = rs[0]["turns"][0]["budget_s"]
        lines.append(f"| {tid} | {rs[0]['area']} | {'yes' if all(r['pass'] for r in rs) else 'no'} | "
                     f"{sum(r['pass'] for r in rs)}/{len(rs)} | {sum(r['correct'] for r in rs)}/{len(rs)} | "
                     f"{sum(not r['slow_turns'] for r in rs)}/{len(rs)} | {max(replies, default='-')} / {budget} | "
                     f"{sum(r['critical'] for r in rs)} | {why} |")
    replies = [t["reply_s"] for r in results for t in r["turns"]]
    firsts = [t["first_s"] for r in results for t in r["turns"]]
    asks = [(r["id"], a) for r in results for a in r.get("asked") or [] if "questions" in a]
    lines += ["", "pass = correct and every turn within its budget. Reply s: run start to the final answer, "
              "without the CLI's cold start, and without the time a question waited for the owner.", "",
              f"Questions (ask_user, answered by the fake owner): {len(asks)}"
              + "".join(f"; {tid}: {' / '.join(a['questions'])} -> "
                        f"{'skipped' if a['answers'] is None else ', '.join(v for vs in a['answers'].values() for v in vs)}"
                        for tid, a in asks) + ".", "",
              f"Turns: {len(replies)}, reply p50 {pct(replies, .5)} s, p90 {pct(replies, .9)} s, "
              f"first tool call p50 {pct(firsts, .5)} s. "
              f"Tool calls per task p50 {pct([r['tool_calls'] for r in results], .5)}. "
              f"Loops in {sum(bool(r['loops']) for r in results)} runs. "
              f"Unsupported tools: {sorted({u for r in results for u in r['unsupported']}) or 'none'}."]
    return "\n".join(lines)


# --- commands -------------------------------------------------------------------------

def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def start_oracle() -> tuple[subprocess.Popen, str]:
    port = free_port()
    proc = subprocess.Popen([sys.executable, str(EVALS / "oracle_model.py"), str(port)])
    url = f"http://127.0.0.1:{port}/v1"
    for _ in range(50):
        try:
            urllib.request.urlopen(url + "/models", timeout=1)
            return proc, url
        except OSError:
            time.sleep(0.1)
    sys.exit("oracle model did not start")


# Self-check runs that delay each scripted completion (seconds) so the turn
# overshoots its budget: lights is 4 completions against 45 s, the smoke
# triage turn 4 against 120 s and a 2-minute deadline.
SLOW = {"lights-kitchen-verify": 14, "night-smoke": 35}


def selfcheck(args) -> int:
    import proactive
    base = json.loads((REPO / "config" / "openclaw.json").read_text())
    base.setdefault("tools", {})["toolSearch"] = False  # as patch_openclaw_config sets it
    # and, since the automations-tool change, the scheduler on with schemas llama.cpp compiles
    base["tools"]["deny"] = [t for t in base["tools"].get("deny", []) if t not in ("cron", "automations")]
    for m in base["models"]["providers"]["llamacpp"]["models"]:
        m.setdefault("compat", {})["toolSchemaProfile"] = "llamacpp"
    proc, url = start_oracle()
    out, broken = Path(args.out), []
    try:
        for task in load_tasks("agentic", args.only):
            for script in ("oracle", "null") + (("slow",) if task["id"] in SLOW else ()):
                r = run_task(task, base, out / f"{task['id']}-{script}", url, "null" if script == "null" else "oracle",
                             SLOW.get(task["id"], 0) if script == "slow" else 0)
                # slow: the oracle's calls, every completion delayed past the budget: correct but not a pass
                ok = r["pass"] == (script == "oracle") and (script != "slow" or (r["correct"] and r["slow_turns"]))
                print(f"{'ok  ' if ok else 'FAIL'} agentic {task['id']} {script}: pass={r['pass']} "
                      f"correct={r['correct']} reply_s={[t['reply_s'] for t in r['turns']]}"
                      + ("" if ok else f" failed={[c['kind'] for c in r['failed']]} errors={r['turn_errors']}"
                                       f" unsupported={r['unsupported']}"), flush=True)
                broken += [] if ok else [f"{task['id']}/{script}"]
        for day in load_tasks("proactive", args.only):
            for policy in ("oracle", "silent", "everything", "briefing") + (("slow",) if day["id"] in SLOW else ()):
                r = proactive.run_day(day, "oracle" if policy == "slow" else policy, base,
                                      out / f"{day['id']}-{policy}", url, SLOW.get(day["id"], 0) if policy == "slow" else 0)
                expect = policy == "oracle"
                ok = r["pass"] if expect else not r["pass"] if policy == "slow" else True
                print(f"{'ok  ' if ok else 'FAIL'} proactive {day['id']} {policy}: pass={r['pass']} "
                      f"utility={r['utility']} interruptions={r['interruptions']}"
                      + ("" if ok else f" why={r['why']}"), flush=True)
                broken += [] if ok else [f"{day['id']}/{policy}"]
    finally:
        proc.terminate()
    print(f"\nselfcheck: {'all expectations hold' if not broken else 'BROKEN: ' + ', '.join(broken)}")
    return 1 if broken else 0


def warm_up(base: dict, out: Path, model_url: str | None, attention: bool, gateway: bool = False) -> None:
    """One unscored turn, so the first task does not pay the cold prefill of
    the fixed prompt that production keeps cached. A gateway run's prompt is
    not a --local one's (the scheduler tool, the Telegram channel), so the
    gateway tasks get a warm-up of their own."""
    world = subst(json.loads((EVALS / "tasks" / "world.json").read_text()), datetime.now(TZ).date())
    name = ("attention" if attention else "main") + ("-gateway" if gateway else "")
    home = Home(out / "homes" / f"warm-up-{name}", base, world, model_url, attention, gateway=gateway)
    try:
        rec = home.turn("Hi.", session="warm-up", agent="attention" if attention else "main")
    finally:
        home.archive()
    print(f"warm-up {name}: exit {rec['exit']}, {rec['wall_s']} s", flush=True)


def run(args) -> int:
    import proactive
    base = json.loads(Path(args.config).read_text())
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    report = [f"# HomeBrain agent evals {datetime.now(TZ):%Y-%m-%d %H:%M}", ""]
    if args.suite in ("agentic", "all"):
        results = []
        tasks = load_tasks("agentic", args.only)
        # --local tasks first, then the gateway ones, each after its own
        # warm-up: the two prompts differ, and llama keeps one in its slot.
        groups = [(False, [t for t in tasks if not t.get("gateway")]), (True, [t for t in tasks if t.get("gateway")])]
        for gateway, group in groups:
            if group:
                warm_up(base, out, args.model_url, attention=False, gateway=gateway)
            for task in group:
                for k in range(1, args.trials + 1):
                    r = run_task(task, base, out / "homes" / f"{task['id']}-{k}", args.model_url)
                    results.append(r)
                    print(f"agentic {task['id']} trial {k}: pass={r['pass']}", flush=True)
        (out / "agentic.json").write_text(json.dumps(results, indent=1, default=str))
        report += ["## Agentic", "", agentic_report(results), ""]
    if args.suite in ("proactive", "all"):
        if "model" in args.policy.split(","):
            warm_up(base, out, args.model_url, attention=True)
        days = []
        for day in load_tasks("proactive", args.only):
            for policy in args.policy.split(","):
                for k in range(1, (args.trials if policy == "model" else 1) + 1):
                    r = proactive.run_day(day, policy, base, out / "homes" / f"{day['id']}-{policy}-{k}",
                                          args.model_url)
                    days.append(r)
                    print(f"proactive {day['id']} {policy} trial {k}: pass={r['pass']} utility={r['utility']}",
                          flush=True)
        (out / "proactive.json").write_text(json.dumps(days, indent=1, default=str))
        report += ["## Proactive", "", proactive.report(days), ""]
    (out / "report.md").write_text("\n".join(report))
    print("\n".join(report))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("config", help="print a live openclaw.json without its secrets")
    c.add_argument("--from", dest="src", required=True)
    stamp = datetime.now(TZ).strftime("%Y%m%d-%H%M%S")
    s = sub.add_parser("selfcheck", help="prove tasks and graders with a scripted model")
    s.add_argument("--only", nargs="*", default=[])
    s.add_argument("--out", default=f"eval-results/selfcheck-{stamp}")
    r = sub.add_parser("run", help="run against the model in the config")
    r.add_argument("--config", required=True, help="output of `evals.py config`")
    r.add_argument("--suite", choices=["agentic", "proactive", "all"], default="all")
    r.add_argument("--policy", default="model,silent,everything,briefing")
    r.add_argument("--trials", type=int, default=3)
    r.add_argument("--only", nargs="*", default=[])
    r.add_argument("--model-url", help="override the provider baseUrl, e.g. an SSH tunnel")
    r.add_argument("--out", default=f"eval-results/run-{stamp}")
    g = sub.add_parser("regrade", help="re-score a run's agentic homes with the current checks")
    g.add_argument("--run", required=True, help="the run's --out directory")
    args = ap.parse_args()
    if args.cmd == "config":
        print(json.dumps(strip_secrets(json.loads(Path(args.src).read_text())), indent=1))
        return 0
    sys.path[:0] = [str(EVALS), str(REPO / "src")]
    return {"selfcheck": selfcheck, "run": run, "regrade": regrade}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
