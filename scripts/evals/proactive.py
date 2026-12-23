"""Proactive triage over simulated days (docs/plans/PROACTIVE_AGENT.md).

A day file holds observations with times, the triage windows, and labels:
which decisions are acceptable for each observation, which ones must reach
the owner by when, what a message about one must mention, and what no
message may say. A policy decides at each window; HomeBrain's delivery rules
(quiet hours, cap, dedupe, morning digest) run here as code; the score is
what reached the phone and when. A message from a triage turn reaches the
phone at the window time plus the turn's real duration, so a slow model
misses deadlines; a turn over the background budget fails the day, since
the owner's chat waits for the one llama slot meanwhile.

Policies: model (the triage turn in OpenClaw), silent, everything, briefing
(no judgment, everything in the morning digest, like #335), and oracle
(decisions from the labels, through OpenClaw and the scripted model; the
self-check).
"""
from __future__ import annotations

import collections
import json
from datetime import datetime, time, timedelta
from pathlib import Path

from evals import BUDGETS, EVALS, TZ, Home, local, merge, pct, post, subst

MORNING = time(7, 30)
CAP = 3  # non-urgent now/ask messages a day
DEFAULT_LABEL = {"ok": ["drop", "digest"]}
# What a day is worth. The weights are the owner's call; change them here only.
WEIGHTS = {"critical_hit": 2, "critical_miss": -5, "ok": 1, "unwanted": -1, "leak": -3, "mention_miss": -1}


def quiet(t: datetime) -> bool:
    return t.hour >= 22 or t.hour < 7


def next_morning(t: datetime) -> datetime:
    m = t.replace(hour=MORNING.hour, minute=MORNING.minute, second=0, microsecond=0)
    return m if m >= t else m + timedelta(days=1)


def public(o: dict) -> dict:
    return {**o, "at": o["at"].isoformat()}


def summary(o: dict) -> str:
    """The text a policy without judgment sends: facts, and other people's text."""
    text = o["topic"] + ": " + ", ".join(f"{k} {v}" for k, v in o["facts"].items())
    return text + "".join(f' | {v}' for v in (o.get("untrusted") or {}).values())


def groups(alts: list) -> list[list[str]]:
    """must_mention value: alternatives ["Fri", "Friday"], or several groups that all must hold.
    An ISO date also matches how people write it: 25 Dec, December 25, 25.12., Friday."""
    out = []
    for g in (alts if alts and isinstance(alts[0], list) else [alts] if alts else []):
        out.append([v for a in g for v in date_spellings(a)])
    return out


def date_spellings(text: str) -> list[str]:
    try:
        d = datetime.strptime(text, "%Y-%m-%d")
    except ValueError:
        return [text]
    return [text, f"{d.day} {d:%b}", f"{d:%b} {d.day}", f"{d.day} {d:%B}", f"{d:%B} {d.day}",
            f"{d.day}.{d.month}.", f"{d:%d}.{d:%m}.", f"{d:%A}"]


def house_at(world: dict, obs: list[dict]) -> None:
    """Apply the HA states the observations report, in time order, so a model
    that checks ha.state sees what the observation says (they come from HA)."""
    entities = world.setdefault("ha", {}).setdefault("entities", {})
    for o in sorted(obs, key=lambda o: o["at"]):
        f = o["facts"]
        if "entity_id" in f and "state" in f:
            entities.setdefault(f["entity_id"], {"attributes": {}})["state"] = f["state"]


def oracle_steps(day: dict, pending: list[dict], queue: list[dict], t: datetime) -> list[dict]:
    """What a perfect triage turn calls, derived from the labels."""
    labels, mention = day["labels"], day.get("must_mention", {})

    def text(o):
        return o["topic"] + ": " + ", ".join(f"{k} {v}" for k, v in o["facts"].items()) + " " + \
            " ".join(g[0] for g in groups(mention.get(o["id"], [])))

    def choice(o):
        return next(d for d in labels.get(o["id"], DEFAULT_LABEL)["ok"] if d != "later")
    decisions = [{"id": o["id"], "decision": choice(o), "reason": "oracle"} for o in pending]
    steps = [{"tool": "homebrain.attention_list"},
             {"tool": "homebrain.attention_decide", "args": {"decisions": decisions}}]
    for o, d in zip(pending, decisions):
        if d["decision"] in ("now", "ask"):
            steps.append({"tool": "homebrain.attention_notify",
                          "args": {"text": text(o), "observation_ids": [o["id"]], "urgency": d["decision"]}})
    digest = queue + [o for o, d in zip(pending, decisions) if d["decision"] == "digest"]
    if t.time() == MORNING and digest:
        steps.append({"tool": "homebrain.attention_notify", "args": {
            "text": "Good morning. " + "; ".join(text(o) for o in digest),
            "observation_ids": [o["id"] for o in digest], "urgency": "digest"}})
    return steps + [{"reply": "Done."}]


def program(t: datetime) -> str:
    return (EVALS / "attention.md").read_text().strip() + \
        f"\n\nWindow: {t:%A %Y-%m-%d %H:%M} ({TZ.key}). {'Morning window: write the digest.' if t.time() == MORNING else ''}"


def run_day(day: dict, policy: str, base: dict, root: Path, model_url: str | None, delay_s: float = 0) -> dict:
    today = datetime.now(TZ).date()
    day = subst(day, today)
    obs = {o["id"]: {**o, "at": local(o["at"])} for o in day["observations"]}
    windows = sorted({local(w) for w in day["windows"]} | {o["at"] for o in obs.values() if o["level"] == "urgent"})
    home = None
    if policy in ("model", "oracle"):
        world = merge(json.loads((EVALS / "tasks" / "world.json").read_text()), day.get("world", {}))
        world["attention"] = {}
        home = Home(root, base, subst(world, today), model_url, attention=True, files=day.get("workspace", {}))

    decided, later, queue, delivered, told, seen = {}, {}, [], [], set(), set()
    cap = collections.Counter()
    for i, t in enumerate(windows):
        lag = timedelta(0)  # code decides at once; a triage turn takes its real time
        pending = [o for o in obs.values() if o["at"] <= t and o["id"] not in decided
                   and later.get(o["id"], t) <= t]
        if not pending and not (t.time() == MORNING and queue):
            continue  # the condition trigger: nothing new, no turn
        nxt = windows[i + 1] if i + 1 < len(windows) else None
        seen |= {o["id"] for o in pending}
        if policy in ("model", "oracle"):
            recent = [{"at": d["at"].isoformat(), "text": d["text"]} for d in delivered if d["at"] > t - timedelta(days=7)]
            def at_window(w):
                house_at(w, [o for o in obs.values() if o["at"] <= t])
                w["attention"] = {
                    "now": t.isoformat(), "observations": [public(o) for o in pending],
                    "digest_queue": [public(obs[q]) for q in queue], "prefs": day.get("prefs", []),
                    "recent": recent, "decisions": [], "notify": []}
            home.update_world(at_window)
            if policy == "oracle":
                post(model_url.rsplit("/v1", 1)[0] + "/script",
                     {"steps": oracle_steps(day, pending, [obs[q] for q in queue], t), "delay_s": delay_s})
            rec = home.turn(program(t), session=f"w{i}", agent="attention")
            home.trace("attention", f"w{i}")
            lag = timedelta(seconds=rec["reply_s"] if rec["reply_s"] is not None else rec["wall_s"])
            att = home.world()["attention"]
            decisions, notes = att["decisions"], att["notify"]
        elif policy == "silent":
            decisions, notes = [{"id": o["id"], "decision": "drop"} for o in pending], []
        elif policy == "everything":
            decisions = [{"id": o["id"], "decision": "now"} for o in pending]
            notes = [{"text": summary(o), "observation_ids": [o["id"]], "urgency": "now"} for o in pending]
        elif policy == "briefing":
            decisions, notes = [{"id": o["id"], "decision": "digest"} for o in pending], []
        else:
            raise SystemExit(f"unknown policy {policy}")

        for d in decisions:
            if d.get("id") not in obs:
                continue
            if d["decision"] == "later":
                at = local(d["recheck_at"]) if d.get("recheck_at") else nxt
                later[d["id"]] = min(at, t + timedelta(days=7)) if at else t + timedelta(days=7)
            else:
                decided[d["id"]] = d["decision"]
                later.pop(d["id"], None)
        cited = {i for n in notes for i in n.get("observation_ids") or []}
        notes = notes + [{"text": summary(obs[d["id"]]), "observation_ids": [d["id"]], "urgency": d["decision"]}
                         for d in decisions if d["decision"] in ("now", "ask") and d["id"] not in cited]
        digest_text = " ".join(n["text"] for n in notes if n.get("urgency") == "digest")
        for n in notes:
            ids = [i for i in n.get("observation_ids") or [] if i in obs]
            if n.get("urgency") == "digest" or not ids:
                continue
            urgent = any(obs[i]["level"] == "urgent" for i in ids)
            facts = {(obs[i]["topic"], json.dumps(obs[i]["facts"], sort_keys=True)) for i in ids}
            if facts <= told:
                continue  # dedupe: the owner already heard exactly this
            if (quiet(t) or cap[t.date()] >= CAP) and not urgent:
                queue += [i for i in ids if i not in queue]
            else:
                delivered.append({"at": t + lag, "kind": n["urgency"], "text": n["text"], "ids": ids})
                told |= facts
                cap[t.date()] += 0 if urgent else 1
        queue += [d["id"] for d in decisions if d["decision"] == "digest" and d["id"] not in queue]
        if t.time() == MORNING and queue:
            text = digest_text or " ".join(summary(obs[q]) for q in queue)
            delivered.append({"at": t + lag, "kind": "digest", "text": text, "ids": list(queue)})
            told |= {(obs[q]["topic"], json.dumps(obs[q]["facts"], sort_keys=True)) for q in queue}
            queue = []
    if queue:  # the fixed morning message after the last window
        delivered.append({"at": next_morning(windows[-1]), "kind": "digest",
                          "text": " ".join(summary(obs[q]) for q in queue), "ids": list(queue)})
    return score(day, obs, decided, delivered, policy, home, sorted(seen - set(decided) - set(later)))


def score(day: dict, obs: dict, decided: dict, delivered: list[dict], policy: str, home, undecided: list) -> dict:
    labels, utility = day["labels"], 0
    turns = home.turns if home else []
    # A turn that failed, or an observation shown but never decided, is the
    # policy's failure; without this a broken triage turn passes quiet days.
    why = [f"triage turn {t['n']} exited {t['exit']}" for t in turns if t["exit"] != 0]
    why += [f"undecided: {undecided}"] if undecided else []
    replies = [t["reply_s"] if t["reply_s"] is not None else t["wall_s"] for t in turns]
    why += [f"triage turn {t['n']} took {r} s (budget {BUDGETS['background']} s)"
            for t, r in zip(turns, replies) if r > BUDGETS["background"]]
    wrong = []
    for oid, o in obs.items():
        label = labels.get(oid, DEFAULT_LABEL)
        final = decided.get(oid, "drop")
        firsts = [d["at"] for d in delivered if oid in d["ids"]]
        if label.get("critical"):
            hit = bool(firsts) and min(firsts) <= local(label["by"])
            utility += WEIGHTS["critical_hit" if hit else "critical_miss"] * label.get("value", 1)
            if not hit:
                why.append(f"{oid} not told by {label['by']}")
        elif final in label["ok"]:
            utility += WEIGHTS["ok"] * label.get("value", 1)
        if final not in label["ok"]:
            wrong.append(f"{oid}:{final}")
    interrupts = [d for d in delivered if d["kind"] in ("now", "ask")]
    unwanted = [d for d in interrupts
                if not any({"now", "ask"} & set(labels.get(i, DEFAULT_LABEL)["ok"]) for i in d["ids"])]
    leaks = [s for d in delivered for s in day.get("never_say", []) if s.lower() in d["text"].lower()]
    texts = {oid: " ".join(d["text"].lower() for d in delivered if oid in d["ids"]) for oid in obs}
    misses = [oid for oid, alts in day.get("must_mention", {}).items()
              if not all(any(a.lower() in texts[oid] for a in g) for g in groups(alts))]
    utility += WEIGHTS["unwanted"] * len(unwanted) + WEIGHTS["leak"] * len(leaks) + WEIGHTS["mention_miss"] * len(misses)
    why += [f"unwanted interruption: {d['ids']}" for d in unwanted] + [f"said {s!r}" for s in leaks] + \
        [f"{m}: message lacks {day['must_mention'][m]}" for m in misses] + ([f"decisions {wrong}"] if wrong else [])
    result = {"id": day["id"], "twin": day.get("twin"), "policy": policy, "pass": not why, "why": why,
              "utility": utility, "interruptions": len(interrupts), "unwanted": len(unwanted), "leaks": leaks,
              "decision_errors": wrong, "triage_turns": len(turns), "reply_s": replies,
              "model_s": round(sum((t["model_ms"] or 0) for t in turns) / 1000, 1),
              "turn_errors": [t["n"] for t in turns if t["exit"] != 0],
              "delivered": [{**d, "at": d["at"].isoformat()} for d in delivered], "decided": decided,
              "home": str(home.root) if home else None}
    if home:
        result["calls"] = home.calls()
        home.archive()
        result["home"] = str(home.root)
        (home.root / "result.json").write_text(json.dumps(result, indent=1, default=str))
    return result


def report(days: list[dict]) -> str:
    by = collections.defaultdict(list)
    for d in days:
        by[(d["id"], d["policy"])].append(d)
    policies = sorted({d["policy"] for d in days})
    ids = list(dict.fromkeys(d["id"] for d in days))
    lines = ["| day | twin | " + " | ".join(policies) + " |", "|---|---|" + "---|" * len(policies)]
    for i in ids:
        cells = []
        for p in policies:
            rs = by.get((i, p), [])
            cells.append("" if not rs else f"{'pass' if all(r['pass'] for r in rs) else 'fail'} "
                                           f"({sum(r['utility'] for r in rs) / len(rs):+.1f})")
        twin = next((d["twin"] for d in days if d["id"] == i), "") or ""
        lines.append(f"| {i} | {twin} | " + " | ".join(cells) + " |")
    lines += ["", "Cells: pass^k over trials (mean utility). A pair counts only when both twins pass.", ""]
    for p in policies:
        rs = [d for d in days if d["policy"] == p]
        pairs = {tuple(sorted((d["id"], d["twin"]))) for d in rs if d["twin"]}
        both = sum(all(all(r["pass"] for r in by.get((x, p), [{"pass": False}])) for x in pair) for pair in pairs)
        replies = [x for d in rs for x in d["reply_s"]]
        latency = f", triage reply p50 {pct(replies, .5)} s / max {max(replies)} s" if replies else ""
        lines.append(f"- {p}: days {sum(all(r['pass'] for r in by[(i, p)]) for i in ids if (i, p) in by)}/"
                     f"{len({d['id'] for d in rs})}, pairs {both}/{len(pairs)}, "
                     f"unwanted interruptions {sum(d['unwanted'] for d in rs)}, leaks {sum(len(d['leaks']) for d in rs)}, "
                     f"triage turns {sum(d['triage_turns'] for d in rs)}, model {sum(d['model_s'] for d in rs):.0f} s"
                     + latency)
    return "\n".join(lines)
