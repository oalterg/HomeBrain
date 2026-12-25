"""Owner's opt-in morning briefing, and optional local triage."""
import datetime as dt
from email import policy
from email.parser import BytesHeaderParser
import fcntl
import json
import math
import os
from pathlib import Path
import re
import shutil
import socket
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import requests

import attention
import email_watch
import healthcheck as health

ROOT = Path(os.environ.get("HOMEBRAIN_STATE_DIR", health.STATE_DIR))
CONFIG = ROOT / "briefing.json"
STATE = ROOT / "briefing_state.json"


def read(path):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return {}


def destinations(env):
    # Bind approval to the actual recipient. Never fall back to another channel.
    targets = {}
    push = health.resolve_push_target()
    if push and str(push[1]).isdigit() and env.get("NOTIFY_PUSH", "true").lower() != "false":
        targets[f"Telegram · {push[1]}"] = push
    mail = health.resolve_email_target(env)
    if mail and env.get("NOTIFY_EMAIL") and env.get("NOTIFY_EMAIL_ENABLED", "true").lower() != "false":
        targets[f"Email · {mail[1]}"] = mail
    return targets


def mailboxes():
    return {f"{a['name']} · {a['user']}": a for a in email_watch.load_accounts()
            if a.get("name") and a.get("user") and a.get("imap_host") and not a.get("person")}


def settings(env, body=None, *, has_gpu=False):
    targets = list(destinations(env))
    boxes = list(mailboxes())
    if body is not None:
        if not isinstance(body.get("enabled"), bool):
            raise ValueError("Choose whether to enable the briefing.")
        config = {"enabled": body["enabled"]}
        if config["enabled"]:
            zone = body.get("timezone")
            try:
                ZoneInfo(zone)
            except (TypeError, ValueError, ZoneInfoNotFoundError):
                raise ValueError("Enter a time zone such as Europe/Berlin.") from None
            if body.get("destination") not in targets:
                raise ValueError("Choose a connected owner destination.")
            if body.get("mailbox", "") not in ["", *boxes]:
                raise ValueError("Choose a connected mailbox or turn off invoice reminders.")
            if body.get("proactive") is True:
                if not has_gpu:
                    raise ValueError("Proactive updates require the local AI assistant.")
                prefs = body.get("preferences", "")
                if not isinstance(prefs, str) or len(prefs) > 500:
                    raise ValueError("Use up to 500 characters for notification preferences.")
                config.update(proactive=True, preferences=prefs.strip())
            config.update(timezone=zone, destination=body["destination"],
                          home=body.get("home") is True, mailbox=body.get("mailbox", ""))
        ROOT.mkdir(parents=True, exist_ok=True)
        if config["enabled"]:
            old = read(CONFIG)
            health.atomic_write_json(CONFIG, config, mode=0o600)
            if old != config:
                # A queued digest must never cross a change of destination or consent.
                state = read(STATE)
                for key in ("pending", "retry", "told"):
                    state.pop(key, None)
                if old.get("destination") != config["destination"] or not config.get("proactive"):
                    state.pop("recent", None)
                if state:
                    health.atomic_write_json(STATE, state, mode=0o600)
        else:
            CONFIG.unlink(missing_ok=True)
            STATE.unlink(missing_ok=True)
    config, state = read(CONFIG), read(STATE)
    return {"config": config, "destinations": targets, "mailboxes": boxes,
            "last": state.get("last"), "recent": state.get("recent", [])[-10:] if config.get("proactive") else []}


def storage(env, state, today, proactive):
    path = env.get("NEXTCLOUD_DATA_DIR") or health.NC_DATA_DEFAULT
    if path != health.NC_DATA_DEFAULT and not os.path.ismount(path):
        return "Files drive disconnected. Check the drive before uploading."
    try:
        total, _, free = shutil.disk_usage(path)
        disk = [path, os.stat(path).st_dev, total]
    except OSError:
        return "Files storage unavailable."
    if disk != state.get("disk"):
        state.update(disk=disk, samples=[])
    samples = state["samples"]
    if samples and samples[-1][0] == today.toordinal():
        samples.pop()
    samples.append([today.toordinal(), free])
    samples[:] = [s for s in samples if today.toordinal() - s[0] <= 14]
    span = today.toordinal() - samples[0][0]
    line = f"Files disk · {free / 2**30:.1f} GiB free"
    if free == 0:
        return "Files disk full. Free up space before uploading."
    if span < 7 or len(samples) < 7:
        return None if proactive else line + ". Collecting a week of readings for the forecast."
    growth = samples[0][1] - free
    if growth <= 0:
        return None if proactive else line + f". No net growth in {span} days."
    line += f". Space used grew by {growth / 2**30:.2f} GiB in {span} days."
    days = math.ceil(free * span / growth)
    if days <= 90:
        line += f" At this rate, about {days} days of space left." if days > 1 else " Less than a day of space left."
    elif proactive:
        return None
    return line


def home_events(now, start):
    # Only summarize alerts already sent. No free-form messages or camera data.
    import ha_watch
    current = {w["id"] for w in ha_watch.load_watchers() if w["enabled"]}
    if not current:
        return None
    events = []
    for ping in ha_watch.load_ping_log():
        if ping.get("watcher_id") not in current:
            continue
        when = dt.datetime.fromisoformat(ping["ts"]).astimezone(now.tzinfo)
        if start <= when <= now:
            entity = ping["entity_id"].removeprefix("<<<").removesuffix(">>>")
            value = ping["new_state"].removeprefix("<<<").removesuffix(">>>")
            if re.fullmatch(r"[a-z0-9_]+\.[a-z0-9_]+", entity) and re.fullmatch(r"[\w.-]{1,32}", value):
                name = entity.split(".", 1)[1][:65].replace("_", " ")
                events.append((f"home.{ping['watcher_id']}@{int(when.timestamp())}",
                               f"{when:%H:%M} {name} → {value}"))
    return events


def overnight(now):
    start = (now - dt.timedelta(days=1)).replace(hour=20, minute=0, second=0, microsecond=0)
    events = home_events(now, start)
    if events is None:
        return "Home · no active watchers."
    if not events:
        return "Home · no watcher alerts recorded since 20:00."
    return "Home · latest alerts since 20:00\n" + "\n".join(line for _, line in events[-5:])


INVOICE = re.compile(r"\b(?:invoices?|rechnung(?:en)?|zahlungs(?:erinnerung|aufforderung)|mahnung)\b", re.I)
DUE = re.compile(r"\b(?:due(?: on| by)?|fällig(?: am)?|zahlbar bis)\s*:?\s*"
                 r"(\d{4}-\d{2}-\d{2}|\d{1,2}\.\d{1,2}\.\d{4})\b", re.I)


def invoices(box, env, today, proactive):
    # One bounded PEEK. Never pass mail content to the agent or the recipient.
    with email_watch._imap(box, email_watch.integrations_key(env)) as conn:
        if conn.select("INBOX", readonly=True)[0] != "OK":
            raise ValueError
        status, data = conn.uid("SEARCH", None, "UNSEEN")
        if status != "OK":
            raise ValueError
        ids = data[0].split()[-100:]
        if not ids:
            return None if proactive else "Invoices · no unread mail."
        status, rows = conn.uid("FETCH", b",".join(ids), "(BODY.PEEK[HEADER.FIELDS (SUBJECT)]<0.2048>)")
        if status != "OK":
            raise ValueError
    parser = BytesHeaderParser(policy=policy.default)
    count, dates = 0, []
    for row in rows:
        if not isinstance(row, tuple):
            continue
        subject = str(parser.parsebytes(row[1]).get("Subject", ""))
        if not INVOICE.search(subject):
            continue
        count += 1
        match = DUE.search(subject)
        if match:
            raw = match[1]
            try:
                dates.append(dt.datetime.strptime(raw, "%d.%m.%Y" if "." in raw else "%Y-%m-%d").date())
            except ValueError:
                pass
    if not count:
        return None if proactive else "Invoices · no matches in the latest unread subjects."
    # No total here. Any new mail would change it and make old invoices look new.
    line = f"Invoices · {count} possible {'match' if count == 1 else 'matches'} in recent unread mail."
    if dates:
        labels = ["today" if d == today else f"{d:%a %Y-%m-%d}" for d in sorted(dates)[:5]]
        line += " Due dates in subjects include " + ", ".join(labels) + "."
    if len(dates) < count:
        line += f" Review {count - len(dates)} with no clear date."
    return line + " Verify payment status in your inbox."


def observe(config, env, state, now, proactive):
    report = read(Path(health.HEALTH_FILE))
    facts = {}
    fresh = 0 <= now.timestamp() - report.get("ts", 0) < 3600
    if fresh:
        for c in report["checks"]:
            if c["id"] in ("backup", "offsite") and (not proactive or c.get("level") != "ok"):
                facts[c["id"]] = c["summary"]
        if not proactive and report.get("archive_ts"):
            latest = dt.datetime.fromtimestamp(report["archive_ts"], now.tzinfo)
            facts["archive"] = f"Latest archive · {latest:%a %d %b at %H:%M}"
    if not fresh or (not facts and not proactive):
        facts["backup"] = "Backup status unavailable."
    disk = storage(env, state, now.date(), proactive)
    if disk:
        facts["storage"] = disk
    if config["home"]:
        try:
            if proactive:
                since = max(state.get("checked", 0), now.timestamp() - 86400)
                start = dt.datetime.fromtimestamp(since, now.tzinfo)
                events = home_events(now, start) or []
                queued = [(k, v["text"]) for k, v in state.get("pending", {}).items() if k.startswith("home.")]
                facts.update((queued + events)[-5:])
            else:
                facts["home"] = overnight(now)
        except (ValueError, KeyError, TypeError, OSError):
            facts["home"] = "Home alerts unavailable."
    if config["mailbox"]:
        try:
            line = invoices(mailboxes()[config["mailbox"]], env, now.date(), proactive)
            if line:
                facts["invoices"] = line
        except Exception:
            facts["invoices"] = "Invoice check unavailable. Check the mailbox connection."
    return facts


def run(instant):
    config = read(CONFIG)
    if not config.get("enabled"):
        return
    now = instant.astimezone(ZoneInfo(config["timezone"]))
    day, clock = now.date().isoformat(), now.strftime("%H:%M")
    state = read(STATE)
    proactive = config.get("proactive", False)
    morning = ("07:30" if proactive else "08:00") <= clock < "12:00" and state.get("morning", "") < day
    if morning:
        window = "morning"
    elif proactive and "18:00" <= clock < "22:00" and state.get("evening", "") < day:
        window = "evening"
    elif proactive and any(p.get("at", float("inf")) <= now.timestamp() for p in state.get("pending", {}).values()):
        window = "recheck"
    else:
        return
    if proactive and attention.quiet(now, read(ROOT / "nighttime.json").get("config", {})):
        return
    env = health.parse_env(Path(health.ENV_FILE).read_text())
    target = destinations(env).get(config["destination"])
    if not target:
        return
    fallback = False
    if proactive and morning:
        # Count from the first chance today. Nighttime or a late start may end after 08:30.
        due = state.get("due", 0)
        if dt.datetime.fromtimestamp(due, now.tzinfo).date() != now.date():
            due = state["due"] = now.timestamp()
            health.atomic_write_json(STATE, state, mode=0o600)
        fallback = now.timestamp() - due >= 3600
    if not fallback and now.timestamp() < state.get("retry", 0):
        return
    facts = observe(config, env, state, now, proactive and not fallback)
    if proactive and not fallback:
        try:
            result = attention.select(now, window, facts, config, state)
        except (requests.RequestException, ValueError, KeyError, TypeError, IndexError) as exc:
            health.log(f"Briefing decision unavailable ({type(exc).__name__})")
            # Bound expensive retries if the model fails to follow the schema.
            if config == read(CONFIG):
                state["retry"] = now.timestamp() + 1800
                health.atomic_write_json(STATE, state, mode=0o600)
            return
        if result is None:  # Busy slot. Leave the window open for the next tick.
            return
        text, record = result
    else:
        text = "\n\n".join([f"Good morning · {now:%a %d %b}", *facts.values()])
        record = {"facts": facts, "fallback": fallback}
        state.pop("pending", None)
    state.pop("retry", None)
    current_env = health.parse_env(Path(health.ENV_FILE).read_text())
    if config != read(CONFIG) or target != destinations(current_env).get(config["destination"]):
        return
    if window != "recheck":
        state[window] = day
    state["checked"] = now.timestamp()
    record.update(day=day, ts=now.timestamp(), window=window, text=text,
                  status="Delivery unconfirmed" if text else "Nothing to report")
    if proactive:
        recent = [r for r in state.get("recent", []) if now.timestamp() - r["ts"] < 7 * 86400]
        state["recent"] = (recent + [record])[-40:]
    state["last"] = {"day": day, "status": record["status"]}
    # Reserve the window before delivery. A timeout may mean the send succeeded.
    health.atomic_write_json(STATE, state, mode=0o600)
    if not text:
        return
    if target[0] == "telegram":
        sent = health.send_push(*target, text)
    else:
        subject = "HomeBrain morning briefing" if morning else "HomeBrain update"
        sent = health.send_email(env, *target, subject, text)
    record["status"] = "Sent" if sent else "Delivery failed"
    state["last"]["status"] = record["status"]
    if sent and proactive:
        for topic, fact in record["facts"].items():
            state.setdefault("told", {})[topic] = {"text": fact, "ts": now.timestamp()}
    if config == read(CONFIG):
        health.atomic_write_json(STATE, state, mode=0o600)


if __name__ == "__main__" and CONFIG.exists():
    socket.setdefaulttimeout(12)
    with CONFIG.open() as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        run(dt.datetime.now(dt.timezone.utc))
