"""One OpenClaw agent per household member.

A member's agent has the bot, model, tools and sudo of the owner's agent
`main`, but its own workspace, memory and chats. It lacks only the tools that
configure HomeBrain and OpenClaw. The binding in openclaw.json (Telegram chat ->
agent) is the only record of who has one: docs/plans/HOUSEHOLD_AGENTS.md.

    household_agents.py <openclaw.json>    on an update: write everything again
"""
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import activation

TEMPLATES = Path(__file__).resolve().parents[1] / "config" / "openclaw-workspace"
MARK = "homebrain-member"  # comment of every binding that HomeBrain writes
OWNER_ONLY = [f"homebrain-self__homebrain-{tool}" for tool in (
    "settings", "setup_status", "setup_skip", "backup_schedule_set",
    "nighttime_set", "nighttime_skip")] + ["gateway", "openclaw", "plugins"]


# These MCP servers open personal accounts, so each member's agent gets its own.
# The browser counts: a person signs in to websites with it (browser.handover).
PERSONAL = ("homebrain-nextcloud", "homebrain-email", "homebrain-browser")


def server(name, user):
    """The copy of an MCP server that opens only this member's accounts. A hash,
    because OpenClaw cuts names at 30 characters, and `deny` misses a cut name."""
    return f"{name}-{hashlib.sha256(user.encode()).hexdigest()[:8]}"


def stamp(spec):
    """Write a checksum of the tools' code into an MCP server's settings. A chat
    keeps the tools it started with until these settings change, so without it
    an update brings no new tool into a running chat."""
    code = hashlib.sha256()
    for path in sorted((Path(__file__).resolve().parents[1] / "scripts").glob("mcp*.py")):
        code.update(path.read_bytes())
    spec.setdefault("env", {})["HOMEBRAIN_TOOLS"] = code.hexdigest()[:12]


def agent_id(user):
    """OpenClaw allows a-z, 0-9, - and _, up to 64 characters."""
    return "member-" + re.sub(r"[^a-z0-9_-]", "-", user.lower())[:57]


def people(config):
    """{sign-in name: Telegram chat id} from the bindings."""
    return {b["comment"].split(":", 1)[1]: b["match"]["peer"]["id"]
            for b in config.get("bindings") or []
            if (b.get("comment") or "").startswith(MARK + ":")}


def chats(openclaw_dir):
    """`people` whose chat OpenClaw still lets in. A restored backup brings the
    bindings back, but not the pairings."""
    config = activation.read_openclaw_config(os.path.join(openclaw_dir, "openclaw.json"))
    paired = activation.telegram_paired_ids(openclaw_dir)
    return {user: chat for user, chat in people(config).items() if chat in paired}


def _db(openclaw_dir, sql, values):
    con = sqlite3.connect(f"file:{openclaw_dir}/state/openclaw.sqlite?mode=rw", uri=True)
    try:
        with con:
            return con.execute(sql, values).fetchall()
    finally:
        con.close()


def pending_chat(openclaw_dir, code):
    """The chat that the bot gave this pairing code to, or None."""
    try:
        rows = _db(openclaw_dir, "SELECT request_id FROM channel_pairing_requests WHERE channel_key = 'telegram'"
                                 " AND account_id = 'default' AND code = ?", (code,))
    except sqlite3.Error:
        return None
    return rows[0][0] if rows else None


def waiting(openclaw_dir):
    """Who wrote to the bot and is not let in yet, newest first: the name from
    Telegram, and the code that the bot showed them. Codes last an hour."""
    since = datetime.now(timezone.utc) - timedelta(hours=1)
    try:
        rows = _db(openclaw_dir, "SELECT code, meta_json FROM channel_pairing_requests WHERE channel_key = 'telegram'"
                                 " AND account_id = 'default' AND created_at > ? ORDER BY created_at DESC",
                   (since.strftime("%Y-%m-%dT%H:%M:%S"),))
    except sqlite3.Error:
        return []
    people_ = []
    for code, meta in rows:
        meta = json.loads(meta or "{}")
        name = " ".join(filter(None, (meta.get("firstName"), meta.get("lastName"))))
        if handle := meta.get("username"):
            name = f"{name} (@{handle})".strip()
        people_.append({"name": name or "Somebody", "code": code})
    return people_


def allow(openclaw_dir, chat):
    """Let a chat in without a pairing code."""
    _db(openclaw_dir, "INSERT OR IGNORE INTO channel_pairing_allow_entries VALUES ('telegram', 'default', ?, 0, ?)",
        (chat, int(time.time() * 1000)))


def revoke(openclaw_dir, chat):
    """OpenClaw can approve a pairing, but has no command to take it back."""
    _db(openclaw_dir, "DELETE FROM channel_pairing_allow_entries WHERE channel_key = 'telegram'"
                      " AND account_id = 'default' AND entry = ?", (chat,))


def bind(config, user, name, chat):
    unbind(config, user)
    config["bindings"].append({
        "type": "route", "agentId": agent_id(user), "comment": f"{MARK}:{user}",
        "match": {"channel": "telegram", "peer": {"kind": "direct", "id": chat}}})
    config["agents"].setdefault("entries", {}).setdefault(agent_id(user), {})["name"] = name


def unbind(config, user):
    config["bindings"] = [b for b in config.get("bindings") or [] if b.get("comment") != f"{MARK}:{user}"]


def write(config, openclaw_dir, paired):
    """Write openclaw.json for the Telegram chats in `paired`: who may use
    sudo and reminders, who talks to which agent, and one agent for each bound
    person.

    OpenClaw refuses elevated exec unless the sender is in
    tools.elevated.allowFrom.telegram, and its scheduler unless they are in
    commands.ownerAllowFrom. "*" would do for the first, but its security audit
    reports that as critical. The second also allows the owner's chat commands;
    those that configure OpenClaw are off."""
    elevated = (config.get("tools") or {}).get("elevated") or {}
    if paired and elevated.get("enabled") is True:
        elevated.setdefault("allowFrom", {})["telegram"] = paired
    commands = config.setdefault("commands", {})
    commands["ownerAllowFrom"] = [
        *(c for c in commands.get("ownerAllowFrom", []) if not str(c).startswith("telegram:")),
        *(f"telegram:{chat}" for chat in paired)]
    config["bindings"] = [b for b in config.get("bindings") or [] if b.get("comment") != MARK]
    config["bindings"] += activation.member_bindings(paired)
    if not config["bindings"]:
        del config["bindings"]

    agents = config.setdefault("agents", {})
    entries = agents.setdefault("entries", {})
    users = people(config)
    ids = [agent_id(user) for user in users]
    theirs = {user: [server(name, user) for name in PERSONAL] for user in users}
    servers = (config.get("mcp") or {}).get("servers") or {}
    for gone in [s for s in servers if s.startswith(tuple(f"{name}-" for name in PERSONAL))
                 and not any(s in own for own in theirs.values())]:
        del servers[gone]
    for gone in [a for a in entries if a.startswith("member-") and a not in ids]:
        del entries[gone]
    if ids:
        # With a second agent, OpenClaw wants to be told who gets mail, alerts
        # and jobs that name no agent, and it moves `main` to workspace/main
        # unless main's own entry has the path.
        agents["ownership"] = "explicit"
        agents["defaults"]["systemAgent"] = {"agentId": "main"}
        main = entries.setdefault("main", {})
        main.setdefault("workspace", agents["defaults"].get("workspace")
                        or os.path.join(openclaw_dir, "workspace"))
        members_only = [f"{name}-*" for name in PERSONAL]
        tools = main.get("tools") or {}
        deny = [t for t in tools.get("deny", []) if t not in members_only]
        main["tools"] = {**tools, "deny": [*deny, *members_only]}
        for user, aid in zip(users, ids):
            entries[aid]["workspace"] = os.path.join(openclaw_dir, f"workspace-{aid}")
            entries[aid]["tools"] = {**tools, "deny": [
                *deny, *OWNER_ONLY, "homebrain-vault__*", *(f"{name}__*" for name in PERSONAL),
                *(f"{s}__*" for other, own in theirs.items() if other != user for s in own)]}
        _seed(config, openclaw_dir)
    for name in servers:
        if name.startswith("homebrain-"):
            stamp(servers[name])
    with open(os.path.join(openclaw_dir, "openclaw.json"), "w") as f:
        json.dump(config, f, indent=2, ensure_ascii=False)
        f.write("\n")


def _seed(config, openclaw_dir):
    """Write HomeBrain's sections of each member's AGENTS.md. The rest of the
    workspace belongs to the agent; OpenClaw adds its own files."""
    owner = os.stat(openclaw_dir)
    shared = "".join(s for s in re.split(r"(?m)^(?=## )", (TEMPLATES / "AGENTS.md").read_text())
                     if s.startswith(("## HomeBrain briefing", "## HomeBrain memory", "## HomeBrain follow-ups")))
    for user in people(config):
        entry = config["agents"]["entries"][agent_id(user)]
        ws = Path(entry["workspace"])
        (ws / "memory").mkdir(parents=True, exist_ok=True)
        agents_md, memory_md = ws / "AGENTS.md", ws / "MEMORY.md"
        old = agents_md.read_text() if agents_md.exists() else ""
        own = "".join(s for s in re.split(r"(?m)^(?=#+ )", old) if not s.startswith("## HomeBrain")).strip()
        text = (TEMPLATES / "MEMBER.md").read_text().replace("{name}", entry["name"]).replace("{user}", user)
        agents_md.write_text(f"{own}\n\n{text}\n{shared}".lstrip())
        if not memory_md.exists():
            memory_md.write_text((TEMPLATES / "MEMORY.md").read_text())
        for path in (ws, ws / "memory", agents_md, memory_md):
            os.chown(path, owner.st_uid, owner.st_gid)


def update(openclaw_dir):
    with open(os.path.join(openclaw_dir, "openclaw.json")) as f:
        config = json.load(f)
    paired = activation.telegram_paired_ids(openclaw_dir)
    # Anyone else reaches the owner's agent, which can configure HomeBrain.
    # The bot gives them a new code, and Household connects them.
    for chat in set(paired[1:]) - set(people(config).values()):
        revoke(openclaw_dir, chat)
        paired.remove(chat)
    write(config, openclaw_dir, paired)


if __name__ == "__main__":
    update(os.path.dirname(sys.argv[1]))
