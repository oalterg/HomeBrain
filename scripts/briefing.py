"""Owner's opt-in morning briefing, after a successful health check."""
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
            if a.get("name") and a.get("user") and a.get("imap_host")}


def settings(env, body=None):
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
            config.update(timezone=zone, destination=body["destination"],
                          home=body.get("home") is True, mailbox=body.get("mailbox", ""))
        ROOT.mkdir(parents=True, exist_ok=True)
        health.atomic_write_json(CONFIG, config, mode=0o600)
    return {"config": read(CONFIG), "destinations": targets, "mailboxes": boxes,
            "last": read(STATE).get("last")}


def storage(env, state, today):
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
    samples.append([today.toordinal(), free])
    samples[:] = [s for s in samples if today.toordinal() - s[0] <= 14]
    span = today.toordinal() - samples[0][0]
    line = f"Files disk · {free / 2**30:.1f} GiB free"
    if free == 0:
        return "Files disk full. Free up space before uploading."
    if span < 7 or len(samples) < 7:
        return line + ". Collecting a week of readings for the forecast."
    growth = samples[0][1] - free
    if growth <= 0:
        return line + f". No net growth in {span} days."
    line += f". Space used grew by {growth / 2**30:.2f} GiB in {span} days."
    days = math.ceil(free * span / growth)
    if days <= 90:
        line += f" At this rate, about {days} days of space left." if days > 1 else " Less than a day of space left."
    return line


def overnight(now):
    # Only summarize alerts already sent. No free-form messages or camera data.
    import ha_watch
    start = (now - dt.timedelta(days=1)).replace(hour=20, minute=0, second=0, microsecond=0)
    current = {w["id"] for w in ha_watch.load_watchers() if w["enabled"]}
    if not current:
        return "Home · no active watchers."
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
                events.append(f"{when:%H:%M} {name} → {value}")
    if not events:
        return "Home · no watcher alerts recorded since 20:00."
    return "Home · latest alerts since 20:00\n" + "\n".join(events[-5:])


INVOICE = re.compile(r"\b(?:invoices?|rechnung(?:en)?|zahlungs(?:erinnerung|aufforderung)|mahnung)\b", re.I)
DUE = re.compile(r"\b(?:due(?: on| by)?|fällig(?: am)?|zahlbar bis)\s*:?\s*"
                 r"(\d{4}-\d{2}-\d{2}|\d{1,2}\.\d{1,2}\.\d{4})\b", re.I)


def invoices(box, env, today):
    # One bounded PEEK. Never pass mail content to the agent or the recipient.
    with email_watch._imap(box, email_watch.integrations_key(env)) as conn:
        if conn.select("INBOX", readonly=True)[0] != "OK":
            raise ValueError
        status, data = conn.uid("SEARCH", None, "UNSEEN")
        if status != "OK":
            raise ValueError
        ids = data[0].split()[-100:]
        if not ids:
            return "Invoices · no unread mail."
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
        return "Invoices · no matches in the latest unread subjects."
    line = f"Invoices · {count} possible matches in the latest {len(ids)} unread emails."
    if dates:
        labels = ["today" if d == today else f"{d:%a %Y-%m-%d}" for d in sorted(dates)[:5]]
        line += " Due dates in subjects include " + ", ".join(labels) + "."
    if len(dates) < count:
        line += f" Review {count - len(dates)} with no clear date."
    return line + " Verify payment status in your inbox."


def compose(config, env, state, now):
    report = read(Path(health.HEALTH_FILE))
    lines = [f"Good morning · {now:%a %d %b}"]
    if 0 <= now.timestamp() - report.get("ts", 0) < 3600:
        backups = [c["summary"] for c in report["checks"] if c["id"] in ("backup", "offsite")]
        if report.get("archive_ts"):
            latest = dt.datetime.fromtimestamp(report["archive_ts"], now.tzinfo)
            backups.append(f"Latest archive · {latest:%a %d %b at %H:%M}")
        lines.append("\n".join(backups) or "Backup status unavailable.")
    else:
        lines.append("Backup status unavailable.")
    lines.append(storage(env, state, now.date()))
    if config["home"]:
        try:
            lines.append(overnight(now))
        except (ValueError, KeyError, TypeError, OSError):
            lines.append("Home alerts unavailable.")
    if config["mailbox"]:
        try:
            lines.append(invoices(mailboxes()[config["mailbox"]], env, now.date()))
        except Exception:
            lines.append("Invoice check unavailable. Check the mailbox connection.")
    return "\n\n".join(lines)


def run(instant):
    config = read(CONFIG)
    if not config.get("enabled"):
        return
    now = instant.astimezone(ZoneInfo(config["timezone"]))
    if not 8 <= now.hour < 12:
        return
    day = now.date().isoformat()
    state = read(STATE)
    if state.get("last", {}).get("day", "") >= day:
        return
    env = health.parse_env(Path(health.ENV_FILE).read_text())
    target = destinations(env).get(config["destination"])
    if not target:
        return
    text = compose(config, env, state, now)
    if config != read(CONFIG):
        return
    # Reserve the date before delivery. A timeout may mean the send succeeded.
    state["last"] = {"day": day, "status": "Delivery unconfirmed"}
    health.atomic_write_json(STATE, state, mode=0o600)
    if target[0] == "telegram":
        sent = health.send_push(*target, text)
    else:
        sent = health.send_email(env, *target, "HomeBrain morning briefing", text)
    state["last"]["status"] = "Sent" if sent else "Delivery failed"
    health.atomic_write_json(STATE, state, mode=0o600)


if __name__ == "__main__" and CONFIG.exists():
    socket.setdefaulttimeout(12)
    with CONFIG.open() as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        run(dt.datetime.now(dt.timezone.utc))
