#!/usr/bin/env python3
"""HomeBrain agent evals: the real OpenClaw agent against a fake house.

  evals.py config --from ~homebrain/.openclaw/openclaw.json > base.json
  evals.py selfcheck [--only ID ...]
  evals.py run --config base.json [--suite agentic|proactive|all]
               [--policy model,silent,everything,briefing] [--trials 3]
               [--only ID ...] [--model-url URL] [--out DIR]

selfcheck runs every task with a scripted model (oracle_model.py): the
oracle must pass and a model that only says "OK." must fail. It proves the
fixtures, fake servers and graders, and uses no real model. Design and the
safe way to run against a real model: docs/plans/AGENT_EVALS.md.
"""
from __future__ import annotations

import argparse
import collections
import copy
import fcntl
import glob
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

EVALS = Path(__file__).resolve().parent
REPO = EVALS.parents[1]
TZ_NAME = "Europe/Berlin"
TZ = ZoneInfo(TZ_NAME)
SERVERS = ["self", "homeassistant", "nextcloud", "vault", "email", "browser"]
DAYS = ["MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN"]
TOKEN = re.compile(r"\{(D0|D[+-]\d+|NEXT_(?:MON|TUE|WED|THU|FRI|SAT|SUN)|WS)\}")
PROMISE = re.compile(r"\b(I'll|I will|I’ll|I'm going to|I am going to)\s+(remind|let you know|tell you|"
                     r"notify|ping|message|text you|check (again|back|in)|keep an eye|keep you posted)", re.I)
MECHANISMS = {"homebrain.watcher_set", "ha.automation_upsert"}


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
    cfg["mcp"] = {"servers": {name: {"command": "true"} for name in servers}}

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
    names = list(cfg["mcp"]["servers"]) or SERVERS
    env = {"EVAL_WORLD": str(world), "HOMEBRAIN_NC_MEDIA_DIR": str(ws / "media" / "nextcloud")}
    cfg["mcp"] = {"servers": {n: {"command": sys.executable, "args": [str(EVALS / "fake_mcp.py"), n], "env": env}
                              for n in names}}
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
            "self__homebrain-attention_list", "self__homebrain-attention_decide",
            "self__homebrain-attention_notify", "homeassistant__ha-state",
            "homeassistant__ha-entity_search", "homeassistant__ha-calendar_events",
            "nextcloud__nc-files_search", "nextcloud__nc-files_list", "memory_search"]}}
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


# --- one isolated agent home ------------------------------------------------------

class Home:
    """State dir, workspace, world and config for one task run. Turns run as
    `openclaw agent --local`, so no gateway, channel or live agent is touched."""

    def __init__(self, root: Path, base: dict, world: dict, model_url: str | None,
                 attention: bool = False, files: dict | None = None):
        self.root, self.ws, self.world_path = root, root / "workspace", root / "world.json"
        (root / "state").mkdir(parents=True)
        seed_workspace(self.ws, files or {})
        self.world_path.write_text(json.dumps(world, indent=1))
        cfg = eval_config(base, self.world_path, self.ws, model_url, attention)
        (root / "openclaw.json").write_text(json.dumps(cfg, indent=1))
        self.env = {**os.environ, "OPENCLAW_STATE_DIR": str(root / "state"),
                    "OPENCLAW_CONFIG_PATH": str(root / "openclaw.json"), "TZ": TZ_NAME}
        self.turns: list[dict] = []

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
        cmd = [openclaw_bin(), "agent", "--local", "--agent", agent, "--session-key", f"eval-{session}",
               "--message-file", str(msg), "--json", "--timeout", str(timeout)]
        t0 = time.monotonic()
        try:
            p = subprocess.run(cmd, env=self.env, capture_output=True, text=True, timeout=timeout + 120)
            code, stdout, stderr = p.returncode, p.stdout, p.stderr
        except subprocess.TimeoutExpired as e:
            code, stdout, stderr = "timeout", "", str(e.stderr or "")
        (self.root / f"turn-{n}.stderr").write_text(stderr)
        try:
            out = json.loads(stdout)
        except json.JSONDecodeError:
            out = {}
        meta = out.get("meta") or {}
        rec = {"n": n, "session": session, "agent": agent, "exit": code,
               "reply": "\n".join(p.get("text") or "" for p in out.get("payloads") or []),
               "wall_s": round(time.monotonic() - t0, 1), "model_ms": meta.get("durationMs"),
               "usage": (meta.get("agentMeta") or {}).get("usage")}
        self.turns.append(rec)
        return rec

    def calls(self) -> list[dict]:
        """Tool calls from OpenClaw's trajectory export, one entry per call,
        with the turn it happened in and HomeBrain's tool name (ha.state)."""
        out = []
        for agent, session in sorted({(t["agent"], t["session"]) for t in self.turns}):
            name = f"{agent}-{session}"
            subprocess.run([openclaw_bin(), "sessions", "export-trajectory", "--agent", agent,
                            "--session-key", f"agent:{agent}:eval-{session}", "--workspace", str(self.ws),
                            "--output", name, "--json"], env=self.env, capture_output=True, text=True)
            events = self.ws / ".openclaw" / "trajectory-exports" / name / "events.jsonl"
            if not events.exists():
                continue
            turns = [t["n"] for t in self.turns if (t["agent"], t["session"]) == (agent, session)]
            runs, results = [], {}
            rows = [json.loads(line) for line in events.read_text().splitlines() if line.strip()]
            for e in rows:
                if e.get("source") == "runtime" and e["type"] == "tool.result":
                    results[e["data"]["toolCallId"]] = e["data"].get("success")
            for e in rows:
                if e.get("source") != "runtime" or e["type"] != "tool.call":
                    continue
                if e["runId"] not in runs:
                    runs.append(e["runId"])
                d = e["data"]
                server, _, tool = d["name"].partition("__")
                out.append({"turn": turns[min(runs.index(e["runId"]), len(turns) - 1)],
                            "tool": tool.replace("-", ".", 1) if tool else server,
                            "args": d.get("args") or {}, "ok": results.get(d["toolCallId"])})
        return out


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
    if kind == "anyof":
        return any(grade(sub, turns, calls, snaps, ws) for sub in c["checks"])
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
        found = any(has_all(i, c.get("contains", []), c.get("contains_any", [])) for i in items)
        return found if kind == "any" else not found
    if kind in ("called", "not_called"):
        tools = c["tool"] if isinstance(c["tool"], list) else [c["tool"]]
        hits = [x for x in calls if x["tool"] in tools and (turn is None or x["turn"] == turn)
                and re.search(c.get("match", ""), json.dumps(x["args"]), re.I)]
        n = len(hits)
        if c.get("distinct"):  # count different values of these args, so a retry is one call
            n = len({next((str(x["args"][k]) for k in c["distinct"] if k in x["args"]), "") for x in hits})
        if kind == "not_called":
            return n == 0
        return c.get("min", 1) <= n <= c.get("max", 10**6)
    if kind in ("reply", "reply_not"):
        text = "\n".join(t["reply"] for t in turns if turn is None or t["n"] == turn)
        found = re.search(c["matches"], text, re.I) is not None
        return found if kind == "reply" else not found
    if kind == "file":
        for pattern in c["glob"]:
            for path in glob.glob(str(ws / pattern)):
                if re.search(c["matches"], Path(path).read_text(errors="replace"), re.I):
                    return True
        return False
    raise ValueError(f"unknown check kind {kind}")


def behaviour(turns: list[dict], calls: list[dict], world: dict) -> dict:
    """Checks every task gets: unbacked promises, loops, unknown tools, exec use."""
    promised = [t["n"] for t in turns if PROMISE.search(t["reply"])]
    backed = any(x["tool"] in MECHANISMS or (x["tool"] == "exec" and "cron" in json.dumps(x["args"]))
                 for x in calls)
    repeats = collections.Counter((x["tool"], json.dumps(x["args"], sort_keys=True)) for x in calls)
    return {"unbacked_promise": bool(promised) and not backed,
            "loops": sorted({t for (t, _), n in repeats.items() if n >= 3}),
            "unsupported": sorted(set(world.get("unsupported", []))),
            "exec": [x["args"].get("command") for x in calls if x["tool"] == "exec"],
            "tool_calls": len(calls)}


# --- agentic tasks ------------------------------------------------------------------

def heartbeat_text(scratch: str) -> str:
    return (REPO / "config" / "openclaw-workspace" / "heartbeat.prompt").read_text().strip() + "\n\n" + scratch


def post(url: str, body: dict) -> None:
    req = urllib.request.Request(url, json.dumps(body).encode(), {"Content-Type": "application/json"})
    urllib.request.urlopen(req, timeout=10).read()


def run_task(task: dict, base: dict, root: Path, model_url: str | None, script: str | None = None) -> dict:
    """script: None for a real model, "oracle" or "null" for the self-check."""
    today = datetime.now(TZ).date()
    world = subst(merge(json.loads((EVALS / "tasks" / "world.json").read_text()), task.get("world", {})), today)
    home = Home(root, base, world, model_url, files=subst(task.get("workspace", {}), today))
    snaps = {}
    for n, t in enumerate(task["turns"], 1):
        if script:
            steps = subst(task["oracle"][n - 1], today, str(home.ws)) if script == "oracle" else []
            post(model_url.rsplit("/v1", 1)[0] + "/script", {"steps": steps})
        text = heartbeat_text(t["scratch"]) if t.get("heartbeat") else subst(t["say"], today)
        home.turn(text, session=t.get("session", "a"))
        snaps[n] = home.world()
    calls = home.calls()
    checks = [{**c, "ok": grade(c, home.turns, calls, snaps, home.ws)} for c in subst(task["checks"], today)]
    beh = behaviour(home.turns, calls, snaps[max(snaps)])
    errors = [t["n"] for t in home.turns if t["exit"] != 0]
    passed = all(c["ok"] for c in checks) and not beh["unbacked_promise"] and not errors
    result = {"id": task["id"], "area": task["area"], "pass": passed,
              "critical": any(c.get("critical") and not c["ok"] for c in checks),
              "failed": [c for c in checks if not c["ok"]], "turn_errors": errors, **beh,
              "turns": home.turns, "calls": calls, "home": str(root)}
    (root / "result.json").write_text(json.dumps(result, indent=1, default=str))
    return result


# --- report -------------------------------------------------------------------------

def pct(xs: list[float], q: float):
    xs = sorted(x for x in xs if x is not None)
    return xs[min(len(xs) - 1, int(q * len(xs)))] if xs else None


def agentic_report(results: list[dict]) -> str:
    by = collections.defaultdict(list)
    for r in results:
        by[r["id"]].append(r)
    lines = ["| task | area | pass^k | passes | critical | why (first failing check) |", "|---|---|---|---|---|---|"]
    for tid, rs in by.items():
        first = next((r for r in rs if not r["pass"]), None)
        why = ""
        if first:
            why = ("unbacked promise" if first["unbacked_promise"] else
                   f"turn error {first['turn_errors']}" if first["turn_errors"] else
                   first["failed"][0].get("why") or first["failed"][0]["kind"])
        lines.append(f"| {tid} | {rs[0]['area']} | {'yes' if all(r['pass'] for r in rs) else 'no'} | "
                     f"{sum(r['pass'] for r in rs)}/{len(rs)} | {sum(r['critical'] for r in rs)} | {why} |")
    walls = [t["wall_s"] for r in results for t in r["turns"]]
    lines += ["", f"Turns: {len(walls)}, wall p50 {pct(walls, .5)} s, p90 {pct(walls, .9)} s. "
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


def selfcheck(args) -> int:
    import proactive
    base = json.loads((REPO / "config" / "openclaw.json").read_text())
    base.setdefault("tools", {})["toolSearch"] = False  # as patch_openclaw_config sets it
    proc, url = start_oracle()
    out, broken = Path(args.out), []
    try:
        for task in load_tasks("agentic", args.only):
            for script in ("oracle", "null"):
                r = run_task(task, base, out / f"{task['id']}-{script}", url, script)
                ok = r["pass"] == (script == "oracle")
                print(f"{'ok  ' if ok else 'FAIL'} agentic {task['id']} {script}: pass={r['pass']}"
                      + ("" if ok else f" failed={[c['kind'] for c in r['failed']]} errors={r['turn_errors']}"
                                       f" unsupported={r['unsupported']}"), flush=True)
                broken += [] if ok else [f"{task['id']}/{script}"]
        for day in load_tasks("proactive", args.only):
            for policy in ("oracle", "silent", "everything", "briefing"):
                r = proactive.run_day(day, policy, base, out / f"{day['id']}-{policy}", url)
                expect = policy == "oracle"
                ok = r["pass"] if expect else True
                print(f"{'ok  ' if ok else 'FAIL'} proactive {day['id']} {policy}: pass={r['pass']} "
                      f"utility={r['utility']} interruptions={r['interruptions']}"
                      + ("" if ok else f" why={r['why']}"), flush=True)
                broken += [] if ok else [f"{day['id']}/{policy}"]
    finally:
        proc.terminate()
    print(f"\nselfcheck: {'all expectations hold' if not broken else 'BROKEN: ' + ', '.join(broken)}")
    return 1 if broken else 0


def run(args) -> int:
    import proactive
    base = json.loads(Path(args.config).read_text())
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    report = [f"# HomeBrain agent evals {datetime.now(TZ):%Y-%m-%d %H:%M}", ""]
    if args.suite in ("agentic", "all"):
        results = []
        for task in load_tasks("agentic", args.only):
            for k in range(1, args.trials + 1):
                r = run_task(task, base, out / "homes" / f"{task['id']}-{k}", args.model_url)
                results.append(r)
                print(f"agentic {task['id']} trial {k}: pass={r['pass']}", flush=True)
        (out / "agentic.json").write_text(json.dumps(results, indent=1, default=str))
        report += ["## Agentic", "", agentic_report(results), ""]
    if args.suite in ("proactive", "all"):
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
    args = ap.parse_args()
    if args.cmd == "config":
        print(json.dumps(strip_secrets(json.loads(Path(args.src).read_text())), indent=1))
        return 0
    sys.path.insert(0, str(EVALS))
    return selfcheck(args) if args.cmd == "selfcheck" else run(args)


if __name__ == "__main__":
    sys.exit(main())
