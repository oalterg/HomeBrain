# Household agents: one agent per person

**Status:** built, 2026-12-25, on OpenClaw `2026.12.17`. Not yet tried with a family on a real box.

## Problem

Each paired person had a separate chat (#351). Everything behind the chat was shared:

- One `USER.md` and one `MEMORY.md` for all. The agent mixed up whose facts and wishes they were.
- Pairing stored a chat id, not a person. The agent did not know who wrote.
- Pictures went to one fixed chat. Home Assistant pings went to the owner, whoever asked for them.
- No action removed one person.

## Design

**One person = one OpenClaw agent.** All agents use the same bot, model and sudo.
Each agent has its own memory, chats and reminders.

- The owner keeps the agent `main`, with its memory and chats. `main` answers nobody else.
- A member's agent is `member-<sign-in name>`, with the workspace `~/.openclaw/workspace-member-<sign-in name>`.
- The binding in `openclaw.json` (chat → agent, comment `homebrain-member:<user>`) is the only record.
- `src/household_agents.py` writes the agents, the bindings and the workspaces.

**Connect a person.** Household → **assistant +** in their row. They scan the QR code and tap **Start**. The owner
then sees their Telegram name with the code that the bot showed them, and connects them. Nobody types a code. The row in
Household decides who the person is; the Telegram name is only shown. The owner can also give the code to their own agent.

**The owner is also a person.** A Telegram account can talk to one agent only, and the owner's talks to `main`. So the
owner chooses **This is the admin** in their own row. `main` then gets that person's files; `nc_accounts.json` marks the account
with `owner`. There is no second chat.

**The box's own services connect by themselves.** At the first boot, HomeBrain creates the agent's access to the
owner's Nextcloud and to Home Assistant. What the owner disconnects later stays off (`AGENT_SERVICES_CONNECTED` in `.env`).

**Everybody's accounts are for their own agent.** OpenClaw does not tell an MCP server which agent calls it. So each
member's agent has its own copy of the Nextcloud and email servers (`homebrain-email-<hash of the sign-in name>`) that
opens only accounts with their `person`, of the browser, with their own website logins, and of the vault. `deny` keeps the other agents out: the owner's agent does not see a member's
servers, and no member sees the owner's Nextcloud, mail or Vault. `household_agents.write` writes both together. Members
connect a mailbox by telling their agent (`email.setup`).

**How the agent knows who writes.** Telegram account → binding → that person's agent → name and sign-in name in its
`AGENTS.md`. The agent does not ask or guess. Nobody becomes another person by saying so in the chat.

**Agents stay free.** No approvals, no file lock, sudo as before. `config/openclaw-workspace/MEMBER.md` tells the
agent whose files and accounts to use.

**Box settings stay with the admin's agent.** A member's agent does not get the tools that change settings, backup and
night times, or OpenClaw itself (`OWNER_ONLY`).

> [!IMPORTANT]
> Both limits are instructions as soon as sudo is involved. A member's agent can technically read any file and
> change any setting with `exec`. This is a decision, not an oversight.

**Rejected:** one agent that sorts its notes by person. It needs less code and shares one prompt cache. But a 30B
model must then sort correctly in every turn, and one mistake shows a private fact to the family.

## Behavior to know

| Topic | Rule |
|---|---|
| Files | Connecting a person also connects their Nextcloud account, without their password (`occ user:add-app-password`). |
| Pairing by command | The bot's own message names `openclaw pairing approve`. That command connects a person to the owner's agent `main`. The owner's agent is told not to use it, and the next update unpairs such a chat. |
| Approval | It waits until the gateway has the new agent. The gateway loads a binding only when no agent is answering. Otherwise the first message could reach `main`. |
| Reminders | OpenClaw's scheduler accepts only senders in `commands.ownerAllowFrom`. HomeBrain writes every connected chat there. Without it, the owner's own reminders are refused too. |
| Pictures and pings | `media_generate` and `watcher_set` take `person`. Without it, the owner gets the result. |
| Vault | Each agent opens the vault of its own person, if they have one. For a member, HomeBrain opens it when the agent needs it, with the password it keeps for Files and Vault. A member who changed the vault password in the Bitwarden app keeps their agent out until both are the same again. |
| Home Assistant | All agents share it, also the agent of a person without a Home Assistant account. |
| Tool files | Downloads are in `~/.openclaw/media/`. A second agent may not send files from the workspace of `main`. |
| Disconnect | The chat and the reminders stop. The memory stays, and a new connection finds it again. |
| Remove member | Everything of the agent is deleted. |
| Update | A chat that was paired before this change and is not the owner's is unpaired. The bot gives that person a new code. |
| Restore | Memories come back. The chats are not in the backup, so each person connects again. |

**Not now:** another Nextcloud for a member's agent, one bot per person, a family group chat, limits per person, a shared notes file.

## Open

- The first prompt of a new agent takes about 40 s on a 16 GB AMD card (24.9K tokens at 631 t/s, measured
  2026-12-25). After that, a change between two people costs about 0.5 s, because the model server keeps both prompts.
- The model has one slot. When two people write at the same moment, the second one waits.
- Trial: the owner pairs first, because the first chat gets the alerts. Then one member tries it for a week.

## Undo

Disconnect the members in Household, then revert the change. The owner's agent and memory do not change.
