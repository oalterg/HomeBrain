# HomeBrain Testing Guide

A living checklist for verifying HomeBrain changes on real hardware. Run this before merging any feature that touches provisioning, services, the dashboard, or the AI stack.

---

## Pre-flight

The hardware test target is shared. More than one agent session runs against
it, and `nuclear_reset.sh` / `provision.sh` / `restore.sh` wipe the machine.
Take the lock before any write (`docker compose` included). A read is fine
without it.

```bash
LOCK=/home/admin/using_test_target
ssh admin@<target> "cat $LOCK 2>/dev/null"          # who has it, if anyone
ssh admin@<target> "echo 'holder: <session-id> (<what you are doing>)' > $LOCK"
ssh admin@<target> "rm -f $LOCK"                    # when you are done, including failure
```

`/home/admin` survives the reboots a reset causes (`/tmp` does not). A missing
file does not mean idle: `pgrep -f 'scripts/(deploy|provision|nuclear_reset|restore|update)\.sh'`
before claiming. If results contradict what you did, check the lock and `who`
before believing them.

Before running any tests, confirm the environment is ready:

- [ ] You hold `$LOCK` (or you are only reading)
- [ ] SSH into the target device (`ssh homebrain@homebrain.local`, or over the private network)
- [ ] `sudo systemctl is-active homebrain-manager` → `active`
- [ ] `docker compose ps` — all expected containers are `Up` and healthy
- [ ] `cat /opt/homebrain/.env` — `DEPLOYMENT_MODE`, `MASTER_PASSWORD` and (remote only) `MESH_DOMAIN` are set correctly; no `PANGOLIN_*`, `NEWT_*` or `CF_*` key is left
- [ ] Confirm target variant: `uname -m` (aarch64 = HomeCloud/RPi5, x86_64 = HomeBrain/AMD)
- [ ] Confirm GPU presence (HomeBrain only): `ls /dev/dri/renderD*` → device node exists

---

## Deployment targets

Run applicable sections for the configuration under test.

### A — Remote Access (private network)

Away access over the owner's Tailscale network (walkthrough: "Remote access"
below).

- [ ] `DEPLOYMENT_MODE=remote` and `MESH_DOMAIN` set in `.env`
- [ ] `tailscale serve status` lists 4443, 9443, 8443 and 10000
- [ ] From a phone on mobile data, with Tailscale on: dashboard (4443), Nextcloud (9443) and Home Assistant (10000) load without certificate errors
- [ ] Nextcloud: log in, upload a file, confirm it persists
- [ ] Reboot the box: the four addresses answer again with nothing restarted by hand
- [ ] In a browser on one of the owner's devices, with Tailscale on, typed by hand: `homebrain/`, `homebrain/nc/`, `homebrain/vault/` and `homebrain/ha/` land on the four addresses above. Include Safari on an iPhone, which may take up to 3 seconds. At home with Tailscale off, they open the four `.local` addresses if the router knows the name `homebrain`
- [ ] `https://<private address>/` times out: the LAN names on 443 are not on the private network
- [ ] From the same phone: SSH to the box's private-network address is refused (times out); from the home network it still works
- [ ] Settings -> System Configuration -> **SSH over remote access** on: SSH over the private network connects, and the self-test row **Remote access ports** fails until `sshd -T` shows `passwordauthentication no`. Off again: refused again
- [ ] `sudo iptables -t mangle -S HOMEBRAIN_TAILNET` ends in `-j DROP`, `systemctl cat tailscaled` shows the `homebrain-firewall.conf` drop-in, and after `sudo systemctl restart tailscaled` the four addresses still answer

### A2 — Tunnel leftovers (update cleanup)

A box that ran Pangolin or Cloudflare before tunnels were removed.

- [ ] Before the update, note `NEWT_*`/`PANGOLIN_*`/`CF_*` keys in `.env`, `NEWT_*`/`PANGOLIN_*`/`REGISTRAR_*` keys in `factory_config.txt` (`/boot/firmware/` on a Pi, `/opt/homebrain/` on x86), and `fosrl/newt` or `cloudflare/cloudflared` in `docker images`
- [ ] After the update: none of those keys or images is left; `factory_config.txt` still holds `FACTORY_PASSWORD`; `DEPLOYMENT_MODE` and `MESH_DOMAIN` are unchanged

### B — Local Network Only (mDNS)

No private network; access via `homebrain.local`.

- [ ] `DEPLOYMENT_MODE=local` in `.env`
- [ ] `tailscale serve status` lists nothing (or Tailscale is not installed)
- [ ] Dashboard loads at `https://homebrain.local`
- [ ] Nextcloud accessible at its configured local URL
- [ ] Home Assistant accessible at its configured local URL

---

## Configurations

### C — With GPU (AI stack active, HomeBrain only)

- [ ] `lspci | grep -i vga` shows the AMD GPU
- [ ] `llama-server` systemd service is active and bound to its port
- [ ] OpenClaw container is running
- [ ] Dashboard GPU stats card shows utilisation, temperature, and VRAM values (not zeros/errors)
- [ ] AI inference test: send a message via OpenClaw chat → response received
- [ ] Log viewer in dashboard shows live llama-server and OpenClaw log entries

### D — Without GPU (AI stack disabled gracefully)

- [ ] No GPU present or GPU detection returns false
- [ ] `llama-server` service is not started (or masked) — no error in journalctl
- [ ] OpenClaw container is not running
- [ ] Dashboard loads without GPU stats card or shows a clear "AI unavailable" state
- [ ] No unhandled errors in `/var/log/homebrain/` related to missing GPU

---

## Functional areas

### Provisioning / Setup wizard

- [ ] Fresh-install: run `provision.sh` end-to-end without errors
- [ ] Setup wizard is reachable as soon as provision finishes (reboot is not a gate)
- [ ] Wizard has no access-mode choice; setup writes `DEPLOYMENT_MODE=local`. HomeBrain (GPU) copy names Telegram; both variants point at Remote access in the dashboard for away access
- [ ] Credentials page shows generated username + password exactly once, then deletes staging file
- [ ] Re-running `deploy.sh` is idempotent (no errors, services remain healthy)

### Core services health

- [ ] All containers in expected `Up` state: `db`, `redis`, `nextcloud`, `homeassistant`
- [ ] `homebrain-manager` survives a restart: `sudo systemctl restart homebrain-manager`
- [ ] Background task spawned from dashboard (e.g. backup) reaches completion and updates status

### Dashboard

- [ ] Login page loads; rate limiting blocks >5 failed attempts per minute
- [ ] Session cookie is `HttpOnly` + `SameSite=Lax` (check browser devtools)
- [ ] Status cards reflect actual container states (start/stop a container, refresh)
- [ ] Log viewer loads entries for at least one service without errors

### AI inference (HomeBrain / GPU only)

- [ ] OpenClaw chat UI accessible from pre-authenticated dashboard link (no token prompt)
- [ ] Telegram message → OpenClaw → llama-server → response delivered end-to-end
- [ ] Gateway token is stable across a `homebrain-manager` restart
- [ ] `openclaw automations list --all` shows one `homebrain-check` job (hourly, pacing 30m to 12h, isolated, delivery none), and there is no `~/.openclaw/workspace/HEARTBEAT.md`
- [ ] A check-in with nothing to do picks its next run with `next_check` (next run about 12 h away) and sends nothing to Telegram
- [ ] "Remind me in 3 minutes to ..." in Telegram creates a job, and the reminder arrives on time
- [ ] `jq -r '.agents.defaults.memorySearch.provider' ~/.openclaw/openclaw.json` is `none`
- [ ] After a change to the agent's prompt, model, OpenClaw pin or MCP tools: `python3 scripts/evals/evals.py selfcheck` passes, and a model run follows [`plans/AGENT_EVALS.md`](plans/AGENT_EVALS.md) §7

### HomeBrain Vault (Vaultwarden)

- [ ] `docker compose ps vaultwarden` shows the container `Up` and healthy
- [ ] Dashboard tile reflects status (`HEALTHY` / `RUNNING`), shows public URL, and exposes an "Open Vault" link
- [ ] First-run modal: bootstrap with an email → response is `invited` (or `already_bootstrapped`); `VAULT_SIGNUPS_ALLOWED` flips to `false` in `.env`
- [ ] Vault data dir exists at `/home/homebrain/vault-data` with `rsa_key.pem` (or `rsa_key.pkcs8.der`) after first user signup
- [ ] DB user `vaultwarden_user` has grants ONLY on the `vaultwarden` database (`SHOW GRANTS FOR 'vaultwarden_user'@'%'`)
- [ ] `VAULT_ADMIN_TOKEN` in `.env` is an Argon2id PHC string (`$argon2id$…`), NOT plaintext
- [ ] Bitwarden browser extension: log in with `Self-hosted` server URL → add a credential → it persists across reload
- [ ] Bitwarden mobile app (remote mode): log in over `https://<box>.<tailnet>.ts.net:8443` → credential syncs from the browser session in <2s
- [ ] Add a 2 MB PDF as a credential attachment → file lands under `vault-data/attachments/` and decrypts on a second client
- [ ] Send: create a one-time text Send → expires server-side after first view
- [ ] Trigger a backup → archive contains `vault_db/vaultwarden.sql` and `vault_data/rsa_key.*` (live sessions survive)
- [ ] Wipe `/home/homebrain/vault-data` and restore from archive → all clients still authenticate, attachments decrypt
- [ ] Bump `vaultwarden.tag` in `versions.json` → click Update → container recreated, no data loss, sessions still valid
- [ ] Switch deployment mode `local` ↔ `remote` → `VAULT_DOMAIN` updates, vaultwarden container restarts, clients re-resolve
- [ ] Stop vaultwarden manually → dashboard tile flips to `STOPPED`; `docker compose up -d` restores it; `restart: unless-stopped` re-attaches after host reboot

### Vault — LAN HTTPS (Caddy + box CA)

- [ ] `caddy` container reaches healthy within 30 s of first boot
- [ ] In local mode `VAULT_DOMAIN` is `https://vault-homebrain.local`
- [ ] `curl -k https://homebrain.local/healthz` returns HTTP 200
- [ ] Browser at `https://vault-homebrain.local/` shows the Bitwarden web vault (cert warning expected until CA is installed)
- [ ] `/api/vault/local-ca` returns a PEM (`homebrain-ca.pem`) in **both** modes; installing it on a phone removes the warning
- [ ] After CA install, Bitwarden Android app at `https://vault-homebrain.local` connects without trust errors
- [ ] WebSocket sync works: edit a credential in browser ext → mobile updates within 2 s
- [ ] Mode flip local → remote → `redeploy_remote_access.sh` keeps Caddy up; `VAULT_DOMAIN` updates; LAN names still work
- [ ] `nc-homebrain.local` / `vault-homebrain.local` / `ha-homebrain.local` resolve (Avahi) to the box's LAN IP
- [ ] Nextcloud pairing QR in local mode is `https://nc-homebrain.local` (no port)

### Vault — encrypted documents (Nextcloud E2EE)

- [ ] Vault tile shows `E2EE app: DISABLED`, `Folder: MISSING` on a fresh install
- [ ] Click "Set up encrypted folder" → response 200, banner says "Ready"
- [ ] Within 10 s tile shows `E2EE app: ENABLED`, `Folder: CREATED`, "Open in Nextcloud" link appears
- [ ] `Documents (Encrypted)` folder visible in the Nextcloud UI for the admin user
- [ ] Re-running setup is idempotent (no-op + same status)
- [ ] Nextcloud client app prompts to mark the folder as encrypted; once accepted, files added there are E2EE

### Vault — OpenClaw MCP (GPU only)

- [ ] `bw` CLI installed (`npm install -g @bitwarden/cli`); tile shows `CLI installed: YES`
- [ ] Tile shows `Session: LOCKED`; unlock input is visible
- [ ] Unlock with the wrong master password → returns 401, tile stays LOCKED
- [ ] Unlock with the correct master password → response 200, tile flips to `UNLOCKED`
- [ ] Session token persisted at `/home/homebrain/.openclaw/vault.session` mode 600, owner `homebrain`
- [ ] Run `python3 /opt/homebrain/scripts/mcp-vault.py` and pipe a JSON-RPC `tools/list` → returns vault.search/vault.reveal/vault.status
- [ ] `tools/call` `vault.status` → `{unlocked: true, url: …}`
- [ ] `tools/call` `vault.search` with a query → returns metadata only (no `password` field)
- [ ] `tools/call` `vault.reveal` with a valid item ID → returns password + writes to `/var/log/homebrain/mcp-vault-audit.log`
- [ ] Click "Lock session" → session file removed, tile flips to LOCKED
- [ ] After lock, MCP server returns `{unlocked: false, hint: …}` for any tool call

### Backup and restore

- [ ] Trigger backup from dashboard → task completes, backup archive written to external drive
- [ ] Backup excludes NVMe/system drives from candidate list
- [ ] OpenClaw config and agent workspace are present in backup archive
- [ ] Restore from archive → Nextcloud and Home Assistant data intact after restore

**Portable instance secrets survive the round trip.** This is the check that would have caught
the truncation bug: for eight months `restore.sh` shortened `HOMEBRAIN_EMAIL_KEY` from 44 to 43
characters on *every* restore, and nothing anywhere reported it — the MCP servers handed the
still-encrypted token to Home Assistant as a bearer token and the user saw a bare 401.

- [ ] Before backing up: `sudo grep '^HOMEBRAIN_EMAIL_KEY=' /opt/homebrain/.env` — note the value
- [ ] After restoring: **same value, still 44 characters, still ending in `=`**
      (a 43-character key means the merge is truncating again)
- [ ] A stored account token still decrypts:
      `sudo python3 -c "import sys,json;sys.path.insert(0,'/opt/homebrain/scripts');from mcp_common import decrypt_secret;print(decrypt_secret(json.load(open('/home/homebrain/.openclaw/ha_accounts.json'))['accounts'][0]['token'], KEY))"`
      → the plaintext token, **never** a string starting `gAAAAA`
- [ ] Truncate the key by hand, restart `homebrain-manager`, and confirm the dashboard repairs it
      back to 44 characters and logs "Repaired truncated HOMEBRAIN_EMAIL_KEY"

### Always-on behaviour (HomeBrain only)

- [ ] `cat /sys/bus/pci/devices/.../power/control` → `on` (GPU PM disabled)
- [ ] Sleep inhibitor service is active: `sudo systemctl is-active inhibit-sleep`
- [ ] Crash-loop protection: kill `homebrain-manager` process → systemd restarts it within configured limit

### Nextcloud

- [ ] File upload and download work end-to-end
- [ ] Nextcloud cron job runs without errors (`utilities.sh` cron path)

### Household members

One password per person. Files always; vault and Home Assistant opt-in, off by default.

Run `python3 scripts/e2e/household_onboarding.py` with the web requirements, Playwright and Chromium installed.
It simulates accounts and network access. Verify the following on hardware.

- [ ] On home Wi-Fi, open Household → Set up phone for an existing member. Their password stays the same and no new Nextcloud session appears.
- [ ] With remote access on, check the rule, copy a single-use Machines share into the guide and copy the invitation. It contains the share and only their app addresses and usernames. Send the password separately.
- [ ] Accept on a second account. Check access lists the share. With Wi-Fi off, confirm each step on the phone, including a new camera upload. Check the household isolation and revocation steps under Remote access below.
- [ ] In Storage & devices, revoke one Nextcloud session. That phone stops syncing and the other phone still works.
- [ ] Add a files-only person → QR + sheet; they scan Nextcloud and Auto Upload works
- [ ] Tick Vault (requires backup-unlock) → same password logs into Bitwarden at `uid@homebrain.local`; a login probe succeeded before the request returned
- [ ] Tick Home Assistant only when `HA_PASSWORD_MANAGED=true`; they land in `system-users`, not admin; they can control devices
- [ ] Adding Vault later (`Add` on their row) does **not** change the Nextcloud password
- [ ] `New password` resets every service they are already on; a previously paired phone still syncs; computer logins need the new password
- [ ] If they changed the vault password in Bitwarden, the person view says so and `New password` leaves that vault alone, with that sentence
- [ ] Delete with vault ticked requires typing `REMOVE` and the dialog says vault contents are gone forever
- [ ] After restore onto this box (or a fresh one) with master password **or** recovery phrase, `New password` still opens their vault items; `ls /var/lib/homebrain/member_escrow.wrap` is empty

### Home Assistant

- [ ] Dashboard loads and shows at least one entity
- [ ] Admin account created via `utilities.sh` is usable

---

## OpenClaw integrations (Connections page)

E2E on `homebrain@192.168.178.58`. Run after a fresh provision plus the
default Vault bootstrap.

### General

- [ ] Dashboard → Status tab counts the connected services.
- [ ] Some minutes after the first boot, and after the update to the version
      that brought this, the agent opens the owner's files and lists the
      lights of Home Assistant, without any click.
- [ ] Tell the agent to disconnect Home Assistant and restart
      `homebrain-manager` → it stays off. Tell it to connect everything again
      → it is back. Home Assistant → Profile → Security lists one token
      "HomeBrain assistant", not two.
- [ ] Settings → Vault → **Unlock** → the agent finds an entry. **Lock** →
      it cannot.

### Self MCP (`homebrain-self`)

- [ ] `/home/homebrain/.openclaw/homebrain.token` exists, mode 0600.
- [ ] `curl -H "Authorization: Bearer $(cat ~/.openclaw/homebrain.token)" \
      http://127.0.0.1/api/integrations/self/status` returns 200.
- [ ] `POST /api/integrations/self/test` lists its tools.

### Home Assistant

- [ ] Another Home Assistant: generate an LLAT there (Profile → Security) and
      tell the agent to connect it → it lists the devices of both.
- [ ] `ha.call_service` with `homeassistant.restart` restarts HA.
- [ ] Device setup: `sudo -u homebrain python3 scripts/e2e/ha_device_setup.py
      <entity of a device> --write --zigbee` prints `PASS` (without flags it
      changes nothing).
- [ ] Unplug the Zigbee stick and reboot: Home Assistant starts, its automations are on, and ZHA shows
      "retrying setup". The dashboard lists the stick as "not plugged in". An update finishes. Plug the
      stick in again: ZHA loads by itself, without a restart
- [ ] From Telegram, "pair a new Zigbee device": the agent opens joining,
      you reset the device, the agent names the new device and asks for its
      name and room, and HA shows both. Say "now" only after the window has
      closed: the device still joins (`zigbee_join.reopen` in the HA audit
      log), and its entity ids follow the name you give.
- [ ] Moving a device to another integration keeps its entity ids
      (`ha.device_update entity_ids`), so its automations still match.

### Nextcloud

- [ ] `~/.openclaw/nc_accounts.json` has the owner's account, mode 0600.
- [ ] `POST /api/integrations/nextcloud/test` lists files, notes, and share tools.
- [ ] `nc.notes_create` (with consent) appears on a separate NC client.
- [ ] `nc.files_share` with `share_with` of a household username shows the
      file in that user's Nextcloud (no public URL). A public link on a
      LAN-only box reports `link_scope: lan`.
- [ ] `nc.files_mkdir` / `nc.files_move` file a document; `nc.share_delete`
      revokes a link listed by `nc.shares_list`.
- [ ] Revoking the app password in NC's UI flips `nc.health` to
      `unauthorised` within one health-check cycle.

### Vault (existing + new)

- [ ] All `VAULT_PLAN.md §7` steps still pass.
- [ ] `vault.create_login` (with consent) appears in the Bitwarden mobile
      app within 2 s; audit log records the action with `chat_id`.

### Email

Automated with a stand-in for Gmail: `scripts/e2e/owner_gmail.py`. That each
agent has only its person's mailboxes: `scripts/e2e/agent_settings.py`.

- [ ] In Telegram: "Connect my Gmail" → the agent says where to make the app
      password → send it → "What is new in my mail?" lists real unread mail.
- [ ] "Find the mail from <somebody> last year" finds an archived one.
- [ ] A member does the same with their agent, for two Gmail accounts. "What is
      new in my mail?" covers both. The owner's agent does not know them, and
      theirs does not know the owner's.
- [ ] Settings → Owner email → **Your Gmail** with the normal password: it says that an app password
      is needed.
- [ ] `email.list_unread` returns inbox metadata, no bodies.
- [ ] `email.draft` creates a Gmail draft; `email.send_direct` is denied
      (`disabled`) until the toggle, or `homebrain.settings
      email_send_direct`, flips it on.
- [ ] Proton account: `docker compose --profile proton-bridge up -d`
      starts Bridge; `imap_host=127.0.0.1`, `imap_port=12143` works.
- [ ] Flagged account chip shows **Agent mailbox**. `email.list_accounts`
      returns `role: "agent_mailbox"` and the address; the agent can name
      it on a fresh Telegram turn.

### An address made by the box (GPU only)

Automated with stand-ins for AgentMail: `scripts/e2e/agent_address.py`.

- [ ] Nothing asks for it. Settings → Owner email → **An address for your agent** →
      your address → the code arrives from AgentMail → Confirm. A test email
      arrives from the new address.
- [ ] Reply to it with a task → one `email-in` turn, answered by email. Reading
      can take up to 5 minutes to start after the code.
- [ ] In Telegram: "get yourself an email address" does the same by chat.

### Channel linking — Telegram (stock upstream OpenClaw)

HomeBrain runs **stock npm `openclaw`** (no fork, no channel plugins).
Telegram is the only OpenClaw channel and is bundled in core. Email
prompts are a HomeBrain daemon (`email_channel.json`), not
`.channels.email`.

- [ ] Paste a bot token → **Connect your Telegram** opens. **Open Telegram**
      there and tap Start → the window closes by itself, the bot says that
      you are connected, and after half a minute it answers. Somebody else who
      writes to the bot in the meantime is not connected.
- [ ] Household → **assistant +** for a member, who scans the QR code and
      taps Start → their Telegram name and code appear. Choose them,
      **Connect** → the bot tells them that they are approved, and their own
      agent answers. It uses the name from Household, also when the Telegram
      name differs. Pasting the code to the owner's agent does the same.
- [ ] Household → **assistant +** for the person who is also the owner →
      **This is me** → the owner's own agent opens that person's files, in the
      chat that it already has.
- [ ] The member's agent knows their name, opens their files, runs
      `sudo -n true`, and cannot change a HomeBrain setting. A picture, a
      ping and a reminder that they ask for reach them, not the owner.
- [ ] Disconnect → the bot stops answering them. Connect again → it
      remembers them. Remove the member → `~/.openclaw` has no
      `workspace-member-<user>`. Automated, except for sudo and the real
      model: `python3 scripts/e2e/agent_settings.py`.
- [ ] On an upgraded box that previously had WhatsApp: `openclaw plugins list`
      shows neither `homebrain-whatsapp-login` nor `@openclaw/whatsapp`, and
      `~/.openclaw/openclaw.json` has no `.channels.whatsapp` /
      `.plugins.entries.whatsapp` keys (one-shot migration in
      `patch_openclaw_config` + `remove_whatsapp_plugins`).

### Email prompts (GPU only)

Plan: [`plans/AGENT_EMAIL.md`](plans/AGENT_EMAIL.md). Isolated session
`email-in`; agent replies via `email.draft` (or `email.send_direct` if
that toggle is on). HomeBrain does not SMTP the model's last token.

- [ ] `systemctl is-active homebrain-email-watch` → `active` (OpenClaw present)
- [ ] Flag a dedicated agent mailbox, `allow_from` = `CLOUD_EMAIL`
      (distinct address), Enable in AI → Chat → Email.
- [ ] Enable with From = agent mailbox address is refused.
- [ ] Mail from `CLOUD_EMAIL` to the agent address starts an isolated
      `email-in` turn; Telegram DM session is untouched. Reply path is a
      draft (or send_direct). The woken message is IMAP `\Seen` so
      `email.list_unread` no longer lists it.
- [ ] Unflag the agent mailbox: further mail does not wake.
- [ ] `email_channel.json` is mode 0600 and in the backup archive.

### Owner email (GPU only)

`NOTIFY_EMAIL`, set in Settings → Owner email. System mail goes out through
the agent mailbox (else the first connected account). Automated:
`scripts/e2e/owner_email.py` (recipe in its docstring).

- [ ] Save → test email arrives at the owner, From the agent mailbox.
      The agent mailbox's own address is refused as owner email.
- [ ] Nextcloud: `occ config:system:get mail_from_address` is the agent
      mailbox; admin's email is the owner; `lost_password_link` is
      `disabled`; Settings → Basic settings → Send email arrives (real
      provider, so certificate checks stay on).
- [ ] Proton agent mailbox: Nextcloud uses `proton-bridge:25`.
- [ ] Agent: "email me the backup status" → `email.send_owner` delivers
      with send_direct off. `email.list_accounts` names `owner_email`.
- [ ] Owner replies to a health alert with Email prompts on → one
      `email-in` turn, answered with `email.send_owner`.
- [ ] Remove the sending account → Nextcloud moves to the next account,
      or to `mail_smtpmode` `null` with no password left in config.

### Morning briefing

Run `python3 scripts/e2e/morning_briefing.py` with the web requirements, Playwright
and Chromium installed. The browser test uses a simulated inbox, disk and
delivery channels. On a test box with a consenting recipient:

- [ ] Settings → Morning briefing starts off. Pick one destination and verify
      the time zone. Leave the home and invoice options off for the first run.
- [ ] Check that the first briefing timer tick from 08:00 to before noon
      delivers once, including after a late boot. Later checks that day do
      not repeat it. Ordinary health alerts continue independently.
- [ ] Verify the archive time against a data backup. After a week of daily
      samples, compare the free-space trend with the files disk. A drive
      change starts a new history.
- [ ] Enable home alerts. Trigger a watcher after 20:00. Check that the next
      briefing shows the event's local time and state, without its message or photo.
- [ ] Select an inbox containing unread subjects such as `Invoice due 2027-01-15`
      and `Rechnung zahlbar bis 16.01.2027`. Check the counts and dates.
      The subjects stay private and the messages stay unread.
- [ ] Disconnect the destination. Delivery pauses without switching channels.
      Select Off and save. No further briefing is sent.
- [ ] On an AI test box, enable proactive updates. Verify the timer with
      `systemctl list-timers homebrain-briefing.timer`. Check the 07:30 and
      18:00 decisions in `briefing_state.json` against the actual health report,
      watcher events and invoice dates. Confirm the reasoning model completes
      within the 60-second request timeout while owner chat stays usable.
- [ ] With an outstanding warning and the model unavailable, verify the
      fallback arrives once, an hour after the first morning check. Confirm direct alerts still work, and
      verify the recipient again after a reboot.

The browser E2E uses a loopback model fixture for the busy slot, notification
preferences, temporary and persistent backup issues, quiet hours, daily cap,
invalid output and fallback. `python3 scripts/e2e/agent_settings.py` runs the
chat opt-in and fallback through the pinned OpenClaw gateway with fake Telegram.
It also connects a household member and checks the points of the Telegram
section above.

### Cross-cutting

- [ ] All `*.token`, `vault.session`, `email_accounts.json` are mode 0600
      owned by `homebrain`.
- [ ] Single-use redemption: replaying a confirmation_token a second
      time returns "invalid or expired".
- [ ] `backup.sh` archive contains `openclaw_integrations/` and
      `mcp_audit/` trees; `restore.sh` repopulates them with mode 0600.

### HA watchers (GPU only)

Plan: [`plans/HA_WATCHERS.md`](plans/HA_WATCHERS.md). Take `$LOCK` before
writes. Unit tests cover fire/cooldown/seed; this is the box check.

- [ ] `systemctl is-active homebrain-ha-watch` → `active` (OpenClaw present)
- [ ] `homebrain.watcher_set` an `input_boolean` on local HA (`to: on`,
      `wake: false`) → flipping it in HA sends one Telegram text ping.
      Flip again within 120s → silence. Cold start / daemon restart →
      silence.
- [ ] Same watcher on a remote HA account → ping still arrives.
- [ ] Watcher with `camera_entity_id`: still arrives as a photo while
      llama-server is stopped. One still, not two.
- [ ] `wake: true`: a follow-up clerk turn may message; it must not
      append to the main Telegram session (`openclaw sessions` shows
      session key `ha-watch`, not the DM). No duplicate still. No
      self-fired siren.
- [ ] Restore from backup containing `ha_watchers.json` → daemon seeds
      and stays quiet.
- [ ] Full sentence: watcher ping + `ha.automation_upsert` porch light
      on that account. Light still works if this GPU is down.

---

## Master-password recovery phrase

Design: [`plans/RECOVERY_PHRASE.md`](plans/RECOVERY_PHRASE.md). The recovery core
is unit-tested with no Docker/network/root required:

```bash
python3 scripts/tests/test_recovery.py         # must end with "11/11 passed"
python3 scripts/tests/test_master_password.py  # must end with "14/14 passed" (needs Flask)
```

On real hardware:

**P1 — mint / store / show**
- [ ] Fresh provision → the setup success page shows a **6-word recovery phrase**
      distinct from the master password. The generated master password is itself
      a hyphen-joined word passphrase (B1).
- [ ] After clicking through (creds cleaned up), reloading does NOT re-show
      either secret.
- [ ] `grep RECOVERY_ /opt/homebrain/.env` shows `RECOVERY_SCRYPT_HASH` etc. but
      **no plaintext phrase** anywhere on disk.
- [ ] Settings → **Recovery Phrase** card shows "configured"; "Regenerate"
      reveals a new phrase once and the old one stops verifying.

**P2 — verify + dashboard-login recovery (do this from the LAN)**
- [ ] Log out. On the login gate, **Forgot your password?** reveals the recovery
      form. A wrong phrase is rejected (with a ~2s delay); the correct phrase +
      a new password returns "Recovery accepted".
- [ ] Log in with the **new** password. Old password no longer works.
- [ ] Attempt recovery over the **private network** with `RECOVERY_ALLOW_REMOTE=false`
      → refused (403), also when the request's Host header says `homebrain.local`.
      Set it `true` → allowed. From the home network → allowed either way.
- [ ] Exceed the rate limit (>5 attempts/hour) → throttled.

**P3 — full-stack rotation** *(merge gate — verify on BOTH x86 and RPi)*
- [ ] After a recovery reset, check `/var/log/homebrain/setup.log` for
      "Master password rotation complete".
- [ ] **Nextcloud** admin login works with the new password.
- [ ] **Home Assistant** admin login works with the new password, and the log
      says "rotated **and verified**". The rotation confirms by logging in to HA
      before writing `HA_ADMIN_PASSWORD`, so a warning there means `.env` kept
      the OLD password and HA still accepts it — the two never disagree.
      (`hass --script auth` exits 0 even when it changes nothing, so the exit
      status alone proves nothing.)
- [ ] **MariaDB** root authenticates with the new password
      (`docker exec -e MYSQL_PWD=<new> <db> mariadb -u root -e 'SELECT 1'`).
- [ ] **Vault** admin-panel SSO button works (token re-derived); **OpenClaw**
      gateway reachable on a GPU box (token re-derived).
- [ ] A per-user **Vault** item created before recovery still requires that
      user's own unchanged password and still decrypts — recovery did NOT touch
      E2E vaults.
- [ ] **Abort safety:** kill `rotate_master_password.sh` after the MariaDB step
      but before completion → the box stays loginable; re-running recovery is
      idempotent and completes.

---

## Master password: deliberate change + credential download

Same rotation engine as P3 above, entered by a logged-in user who still knows
their password. Run on real hardware (it re-credentials live services).

**Change the password (Settings → Master Password)**
- [ ] Wrong current password → "Invalid current password" after a ~2s delay, and
      `/var/log/homebrain/main_setup.log` shows **no** rotation starting.
- [ ] New password containing a space or quote → rejected with the charset rule.
- [ ] Re-using the current password → "That is already your current password."
- [ ] **Suggest** fills both fields with a readable word passphrase that submits
      without a validation error.
- [ ] A valid change returns "Rotation started"; the global status banner shows
      **Master Password Rotation**, then the log ends with
      "Master password rotation complete".
- [ ] The session stays signed in throughout (no bounce to the login gate).
      Sign out afterwards → the **new** password works, the old one does not.
- [ ] Nextcloud, Home Assistant, MariaDB root, Vault admin SSO and (GPU) the
      OpenClaw gateway all accept/derive the new password — same checks as P3.
- [ ] `grep HA_ADMIN_PASSWORD /opt/homebrain/.env` matches the password Home
      Assistant actually accepts. Regression guard: the change is only recorded
      after a real HA login succeeds, so `.env` can never advertise a password
      HA never took.
- [ ] Backups → **legacy** archives written before the change are flagged as
      needing the old passphrase. Dual-wrapped (HBK1) archives are **not**
      flagged — they still open with the recovery phrase. The automatic
      post-rotation full backup appears unflagged once it finishes.
- [ ] **Abort safety:** stop the DB container, then attempt a change → it fails
      before any `.env` write and the **old** password still works everywhere.
- [ ] Start a change while another task is running → 409, nothing launched.

**Handover window (fresh provision)**
- [ ] Between "Deployment Complete" and clicking *I have saved my password*, the
      login gate accepts **either** the factory password from the device label
      **or** the freshly generated master password. Setup marks itself complete
      before the owner has read anything, so a session lost in that window (tab
      closed, install started on a phone and finished on a laptop) must not lock
      them out of the only page that ever shows the recovery phrase.
- [ ] After the credentials are claimed, the factory password stops working and
      only the master password opens the box.

**Credential download (.txt)**

Sheet text and the DOM contract are covered off-hardware — run these first, they
need no box (see `docs/plans/RECOVERY_SHEET.md` §6):

```
osascript -l JavaScript scripts/tests/test_creds_sheet.js 2>&1  # "all passed", 27 checks
python3 scripts/tests/test_creds_sheet_wiring.py                # "all passed" (needs Flask)
```

The `2>&1` is not decoration: JXA writes `console.log` to **stderr**, so piping
stdout alone shows an empty stream whether the suite passed, failed, or never
ran. (Under `node` in CI it goes to stdout as usual.)

`osascript` is not a stylistic choice — JavaScriptCore is the only JS runtime on
the dev Mac, and it is the same engine Safari runs. Both suites also run in CI
(the first under `node`), so a red build is the first signal, not this list.

On hardware, what the tests above cannot reach — that a real browser honours the
`download` attribute and writes the bytes to disk:
- [ ] Fresh provision → the setup success page's **Download as .txt** saves a
      sheet containing the master password *and* the recovery phrase, with the
      "does NOT unlock individual Vault items" note.
- [ ] Settings → Recovery Phrase → Regenerate → **Download as .txt** saves a
      sheet with the phrase only (no master password).
- [ ] Settings → Master Password → the **Download updated sheet** button appears
      only *after* the rotation reports success, not when it is launched. Force a
      failure (stop the DB container) and confirm no button appears — a sheet
      naming a password the box never took is worse than no sheet.
- [ ] That sheet carries the new password and `Recovery phrase:  unchanged` — and
      no phrase. On a box with **no** phrase configured, that line is absent
      rather than promising one.
- [ ] With `/static/creds_sheet.js` blocked (devtools request blocking), the
      handover page's download button shows a visible error instead of doing
      nothing — the next click deletes the credentials for good.
- [ ] Filename is `homebrain-recovery-<YYYY-MM-DD>T<HH>-<MM>-<SS>.txt`; two
      downloads in the same day — including two clicks of the same button
      seconds apart — do **not** collide into `…(1).txt`.
- [ ] Open the saved file in a plain text editor: no mojibake (the body is ASCII
      by contract) and the line breaks survive.
- [ ] The download works on the LAN over the self-signed HTTPS origin, and on a
      phone — iOS Safari is the weakest link for `<a download>` and setup is
      phone-friendly by design.

---

## Backup unlock (recovery phrase opens archives)

Design: [`plans/BACKUP_UNLOCK.md`](plans/BACKUP_UNLOCK.md). Off-hardware first:

```
python3 scripts/tests/test_backup_crypto.py    # must end with "11/11 passed"
python3 scripts/tests/test_recovery.py
python3 scripts/tests/test_setup_credentials.py
python3 scripts/tests/test_master_password.py
bash scripts/tests/test_backup_unlock.sh
node scripts/tests/test_creds_sheet.js
```

**On hardware (x86 and RPi)**

- [ ] Fresh provision → first full backup: `python3 src/backup_crypto.py inspect --archive <file> --field unlock` prints `master_or_phrase`. Same-box restore with an empty passphrase still works.
- [ ] Dashboard restore of that archive, passphrase = recovery phrase → data comes back.
- [ ] Change master password → pre-change HBK1 archive is **not** flagged "needs previous password"; it opens with the phrase and with the old password; the automatic new backup opens with the new password and with the phrase.
- [ ] Settings → regenerate phrase → local HBK1 archives open with the **new** phrase and fail the old one.
- [ ] Box provisioned before this ships: Settings → Recovery Phrase shows "Enable backup unlock"; after typing the phrase, the next backup is dual-wrapped; a leftover legacy archive still needs the old master password.
- [ ] Dead box: wizard Restore system with **only** the recovery phrase → handover shows a **new** master password and the **same** phrase; Dashboard / Nextcloud / HA accept the new password; files are present.
- [ ] Dead-box control: wizard with the **master** password → box comes back on that password.
- [ ] `BACKUP_ENCRYPT=false` still publishes plaintext `.tar.gz`.
- [ ] While a backup runs, nothing large appears under `/tmp`:
      `find /tmp -type f -printf '%s %p\n' | sort -rn | head -1`. `/tmp` is
      tmpfs on the RPi, so a body staged there is the archive in RAM.
- [ ] Regenerate answers in well under a second. It rewraps archives in a
      **subprocess** on purpose — gunicorn's gevent workers turn a thread into
      a greenlet that never yields on file I/O, and the request dies with
      `WORKER TIMEOUT`. Check `manager.log` for `Could not rewrap` afterwards:
      an archive sealed under a since-rotated master password is skipped by
      design and must then show as `needs previous password` in the list.
- [ ] Archive mtimes are unchanged by a regenerate (retention sorts by mtime,
      and the off-site mirror compares size+mtime).

---

## Remote access (private network)

Design: [`REMOTE_ACCESS.md`](plans/REMOTE_ACCESS.md). Unit tests:
`scripts/tests/test_mesh.py`, `scripts/tests/test_mesh.sh`.

**Local completion checks, 2026-11-14 (macOS; no live tailnet):**

- Existing Python suite: 656 passed, 5 skipped. No new unit tests were added
  during completion; the tests already present in the worktree were retained.
- Mesh shell checks: 24 passed; handover and restore-handover checks: 33 passed.
  Phone/recovery-sheet JavaScript checks, Ruff and ShellCheck passed.
- Chromium smoke check used the actual Remote access card, JavaScript and Flask
  routes with a separate fixture CLI process. Private → public → private,
  failure on the second app port, cleanup and retry, phone-sheet download,
  expiry display and dashboard-only-private behavior passed without JS errors.
  Installation, service restarts and the network itself were not exercised.

**Walked 2026-11-14 on .69 (x86, Ubuntu 26.04), signed out:**

- [x] A box that never used it reports `not_installed`; nothing is installed
      until the owner clicks **Connect**.
- [x] **Connect** installs the pinned client (`tailscale version` = the pin in
      `versions.json`), `tailscaled` is active and enabled, and the card shows
      a sign-in link. 12 s including the download.
- [x] Publishing before sign-in is refused (HTTP 409) and writes nothing.
- [x] The card renders with no page errors.
- [x] Self-test row **Remote access** is `skip` on a local box.

**Not yet walked — needs the owner's Tailscale sign-in.** Everything below is
covered by unit tests against a stand-in CLI and by reading the pinned
release's source, and by nothing else. Treat each as unproven until ticked.

- [ ] Finishing the sign-in in a browser brings the box to **Connected**
      without clicking Connect again.
- [ ] **Turn on remote access** on a network with HTTPS switched off shows the
      link that switches it on, and `.env` is unchanged.
- [ ] With HTTPS on: `.env` carries `MESH_DOMAIN`, `DEPLOYMENT_MODE=remote`,
      and the three app addresses; the redeploy finishes; all containers healthy.
- [ ] From a second device on the private network, mobile data, Wi-Fi off:
  - [ ] `https://<name>:9443` is Nextcloud, logs in, no "untrusted domain" page.
  - [ ] `https://<name>:8443` is Vault; the Bitwarden app logs in and syncs.
  - [ ] `https://<name>:10000` is Home Assistant; the companion app connects.
  - [ ] `https://<name>:4443` is the dashboard; login works; **Chat** opens
        (`/openclaw/`), which proves the allowed-origin entry.
- [ ] The names on the home network still work for all four.
- [ ] **Turn on the lock**: two secrets are shown once; devices already in the
      network keep working; a newly added phone appears under **Waiting** and
      works only after **Approve**.
- [ ] With the access rule **Limited**, someone the box is shared with signs in
      on a new phone: it opens Nextcloud within a minute, without **Approve**.
      A new device of the owner still waits.
- [ ] **Deny** a waiting device: it moves to **Denied devices**, stays there after a
      reload and still cannot reach the box. **Approve** there lets it in.
- [ ] Health check: `sudo tailscale down` → next run reports remote access
      down (crit); `sudo tailscale up` → recovers.
- [ ] Box-to-box: a second box on the same network uses this one's replica
      URL as its off-site target and a backup arrives.
- [ ] Reboot: the box reconnects and the apps are published again.
- [ ] **Turn off remote access** signs the box out, returns `.env` to local,
      and the home-network names still work.
- [ ] Factory reset on a connected box: afterwards `tailscale status` says
      logged out and nothing is published.
- [ ] Raspberry Pi (arm64) install path.
- [ ] Encrypted backup → replacement box: identity is staged, not connected;
      resume only with the source switched off; name, lock signing and phone
      addresses survive. An expired identity offers sign-in again.
- [ ] Restore while the source will stay live: connect as a new device, publish,
      and confirm the staged identity is removed. Older/unencrypted backups
      offer a fresh connection, not a stale identity from another restore.
- [ ] With remote access on, `https://homebrain.local`, `nc-`, `vault-` and
      `ha-homebrain.local` still answer on the LAN, including after a reboot.
- [ ] Turning remote access off removes the Serve listeners (`tailscale serve
      status` is empty) and chat's allowed origins drop the away address.
- [ ] Household: with the default rule the card's access rule says **Not
      limited**. Paste the rule, **Check access**: **Limited**. Share the box with a second account; from that phone on
      mobile data 9443, 8443 and 10000 open, 4443 and SSH do not, the owner's
      laptop does not answer, and the card lists the person as **Three apps
      only**. Revoke: the phone loses the box.

## Nuclear Reset (Destructive — Run Last on Test Hardware)

**Prerequisites**
- A freshly provisioned device that has real user data:
  - At least a few files uploaded to Nextcloud
  - At least one custom entity or automation in Home Assistant
  - At least one credential in the HomeBrain Vault
  - (GPU devices) Some OpenClaw chat history or agent memory
  - An external backup drive mounted at `/mnt/backup` with at least one prior backup

**Test Matrix** (execute on both Local and Remote modes; GPU and non-GPU devices)

- [ ] Trigger with wrong master password → rejected with clear error
- [ ] Trigger with correct password but mistyped or missing phrase → rejected
- [ ] Successful trigger using **default options** (AI models wiped, runtime kept)
- [ ] After reboot:
  - Only the factory password (device label) allows login
  - The **setup wizard** ("Initialize system") appears — *not* a handover
    screen. A reset mints no credentials of its own; the wizard generates the
    master password and its recovery phrase together, exactly as on first boot.
  - `/opt/homebrain/install_creds.json` does **not** exist
  - `docker ps -a` is **empty**. Profile-gated containers (`proton-bridge`,
    `camofox`) must be gone too — a plain `compose down` ignores inactive
    profiles
  - No old Nextcloud files, no old HA config, empty Vault, no `.openclaw` workspace remain
  - No `.openclaw.update-captures`, `mcp-*-audit.log` or `/var/lib/homebrain/media` remain, and `journalctl` starts at the reset
  - AI models directory is gone (on GPU devices)
  - External backup drive is still mounted and previous archives are readable
- [ ] Finish the wizard (GPU devices with automatic AI setup) → the AI installs by itself, nobody presses Install or Enable
- [ ] Repeat with "Also delete AI runtime binaries" checked → after reset the `ai-runtime/` directory is empty (forces reinstall on next AI enable)
- [ ] Power-loss / kill simulation: interrupt the nuclear script (or pull power) mid-run, reboot, re-trigger nuclear reset → second run completes cleanly without leaving the device in a broken state
- [ ] Rate-limit verification: second attempt within 10 minutes is rejected with a clear message
- [ ] Old browser sessions/cookies are fully invalidated after the reset + reboot (trying to use an old session returns 401 and redirects to login)
- [ ] `journalctl -u homebrain-manager` and `/var/log/homebrain/manager.log` contain a clear "NUCLEAR RESET INITIATED" banner with timestamp

All items in this section must pass on real hardware before the PR is eligible for merge.

---

## Update / downgrade guard

`update.sh` refuses to move the stack backwards (Nextcloud cannot start on an
older image once its data has migrated; a half-applied manager downgrade 500s
with `'platform' is undefined`). The decision logic lives in `common.sh` and is
unit-tested with no Docker/network/root required:

```bash
bash scripts/tests/test_update_guard.sh   # must end with "failed: 0"
```

On real hardware, verify read-only (no update is executed):

- [ ] Inspect current state: `cat /opt/homebrain/version.json` and
      `grep -Eo 'nextcloud:[0-9]+\.[0-9]+\.[0-9]+' /opt/homebrain/docker-compose.yml`
- [ ] **Downgrade is blocked:** from a beta/dev install, trigger a `stable`
      update to an older tag (e.g. `sudo bash scripts/update.sh stable v1.1.0`).
      It must abort *before* rsync with "Refusing downgrade: …" and exit 1; the
      dashboard and Nextcloud stay untouched.
- [ ] **Forward/equal still works:** a normal `beta`/`dev` → `main` update (or
      `stable` → newer tag) proceeds as before and the stack comes back healthy.
- [ ] **Override path:** `sudo ALLOW_DOWNGRADE=1 bash scripts/update.sh stable v1.1.0`
      logs the override warning and proceeds (only with a backup in hand).

OS security updates are nightly `unattended-upgrades` (no automatic reboot).
The dashboard **Run now** button is the same path, on demand — not a full
`apt-get upgrade`. After a kernel/libc patch the health banner asks for a
restart; **Restart box** is the button for that.

- [ ] Dashboard *Check now* on a box newer than GitHub `latest` does **not**
      offer an install. *Run now* writes `=== Upgrade complete ===` only if
      `unattended-upgrade` succeeded. A forced `false` in the chain must show
      as a failed task, not success.
- [ ] With `/var/run/reboot-required` present, the health banner shows the
      restart nag (not hidden) and **Restart now** / **Restart box** confirms
      then reboots. Stop the test before confirming on a box you cannot lose.

---

## Sign-off checklist

Complete before merging to `main`:

- [ ] All applicable sections above pass on the target hardware
- [ ] No new errors in `/var/log/homebrain/` or `journalctl -u homebrain-manager`
- [ ] `docker compose ps` shows all expected services healthy after a full stack restart
- [ ] Tested both fresh-install and re-run (idempotency) where relevant
- [ ] PR description notes which sections were tested and on which variant/configuration
