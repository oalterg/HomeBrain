# HomeBrain

**Your private local cloud, agent wired into everything.**

The appliance, the build, and release news live at **[homebrain.house](https://homebrain.house)**. This repository is the software.

Nextcloud, Home Assistant, Vaultwarden, and a local AI agent are four products. HomeBrain is the appliance that makes them one: a single password, a backup that restores the whole box, updates that will not brick you, and — on a GPU — an agent that operates it so you never need a shell.

No subscriptions. No HomeBrain account. No HomeBrain servers.

A browser wizard configures it. Your files, vault and home stay on the box, and away from home you reach them over your own private network. What does leave is spelled out below: messages to the agent pass through Telegram or your mail provider, and a web search sends only the query.

<p align="center">
  <img src="res/screenshot.png" alt="The HomeBrain dashboard: service status with this box's certificate, the local AI stack, and system resources" width="860">
</p>

<p align="center"><sub>Solarized Light, with a dark theme a click away. The dashboard loads nothing from the internet — no CDN, no web fonts, no analytics — so it renders identically on a box with the WAN unplugged.</sub></p>

A GPU runs the agent. Without one, the same install is **HomeCloud**: files, home, vault. ARM or x86_64.

---

## Why this, not four apps

- **One secret, one recovery** — dashboard, files, smart home, and backup encryption share a master password. People you add get one password of their own, for files and (if you tick them) vault and Home Assistant. A recovery phrase, shown once, resets the lot — including issued member vaults, unless they changed that password in the Bitwarden app.
- **Private from anywhere** — away from home the apps travel over a private network on your own Tailscale account. No port forwarding, no public address, no HomeBrain server, and nothing in between that can read your traffic.
- **An agent that acts** — calendar, lights, files, email, the web. Every token is generated on your GPU. You message it on Telegram or by email, and both can read what passes through them.
- **Backup that restores the composition** — not four separate dumps. Scheduled, encrypted, off-site, one click from the dashboard.
- **It runs itself** — pinned versions, downgrades blocked, a factory reset back to the wizard. Health alerts while the box is up.

---

## How you reach it

At home, open `https://homebrain.local`. The apps have names of their own — `nc-homebrain.local`, `vault-homebrain.local`, `ha-homebrain.local` — all HTTPS on 443, no ports. Install this box's certificate (a link on the Status tab) on each phone once, and the browser and the apps trust it.

Away from home, the apps travel over a private network on your own Tailscale account: **Connectivity → Remote access**, connect, sign in, then turn remote access on. HomeBrain runs no server for it. Encryption ends on your phone and on the box; Tailscale carries the traffic and cannot read it. Turn on the network lock to control which new devices are admitted. Each phone that should reach the apps away from home runs the Tailscale app; nothing on the box is given a public address. Save the phone setup sheet from the same card for the app addresses and joining steps. On your own devices, a browser takes the short form: `homebrain/` for the dashboard, `homebrain/nc/`, `homebrain/vault/` and `homebrain/ha/` for the apps. At home it also works without Tailscale when the router knows device names. Household members get the box shared to their own Tailscale account: they reach Nextcloud, Vault and Home Assistant, and nothing else of yours. Encrypted backups carry the device identity; after a restore you choose whether to resume it. Design and limits: [REMOTE_ACCESS.md](docs/plans/REMOTE_ACCESS.md).

<p align="center">
  <img src="res/remote.png" alt="The Remote access card: the private-network chip, and the Nextcloud, Vault, Home Assistant and dashboard addresses on the owner's tailnet" width="860">
</p>

<p align="center"><sub>Each app, and the dashboard, gets an HTTPS address on your tailnet, reachable only over the private network.</sub></p>

There are no tunnels. Pangolin and Cloudflare both decrypted your traffic on a machine that is not the box, so they were removed.

With a GPU, Telegram is the daily interface to the agent. Pair it after setup. Everyone else in the household gets an assistant of their own under **Household**, with its own memory and their files. Telegram's servers can read a bot chat; it is optional. The agent can have its own email address too: enter yours, type in the code that arrives, and HomeBrain does the rest. Mail from an address you allow starts a task. That is optional: the mailbox is free, on an account in your name at AgentMail, a US company that can read its mail; you can connect one from another provider instead.

---

## The agent's reach

Dim the living room. Fetch the latest invoice from Nextcloud. Find something on the web. Each integration is one row: connect it, test it, revoke it. The agent talks to every service from there. More than one account per service is fine — two homes, two Nextcloud users, several mailboxes. Tell the agent "connect my Gmail" and it works in your own mailbox too: it finds, answers and files mail as you, and sends by itself only if you allow it. Everyone's files and mail are for their own assistant. Web research needs no row: the agent searches through its own search engine on the box and reads pages in its own browser, so a search sends only the query, from your own connection.

<p align="center">
  <img src="res/agent.png" alt="Agent integrations — Home Assistant, Nextcloud, Vault and Email, each with a connection state and per-account rows — above the Telegram and Email channels that carry the agent" width="860">
</p>

<p align="center"><sub>Below the integrations sits the other half: the channels the agent answers on. Telegram pairs with a code, not a port. Email wakes the agent only for mail from addresses you allow.</sub></p>

---

**Settings → Morning briefing** sends one daily update to your paired Telegram chat or owner email. It starts off. Choose a destination and time zone to receive backup status and a storage forecast at 08:00, or on a late start before noon. The forecast needs a week of readings and estimates time remaining when the files disk could fill within 90 days.

You can include the last five Home Assistant watcher alerts recorded since 20:00 and check one connected inbox for possible invoices. HomeBrain scans the newest 100 unread subjects for English or German invoice terms and explicit due dates such as `2027-01-15` or `15.01.2027`. It leaves mail unread and skips bodies and attachments. The delivery provider sees the briefing, including any device names, event states, invoice counts and dates you choose to include.

On AI boxes, **Let local AI decide when to notify me** replaces the daily message with reviews at 07:30 and 18:00. You can ask the assistant to change your notification preferences. Quiet days stay silent. The model sees invoice counts and dates only. HomeBrain writes the message and sends it to your selected destination. Health and watcher alerts continue independently. If the morning review cannot finish within an hour, the full briefing goes out instead, until noon. See [Proactive updates](docs/plans/PROACTIVE_AGENT.md).

## The model is a setting

<p align="center">
  <img src="res/assistant.png" alt="The Models card: a model dropdown, and the downloaded models with their sizes, one marked in use" width="860">
</p>

<p align="center"><sub>Download a model, switch to it, delete the ones you are not using. The previous model stays on disk, so switching back is instant. Weights are fetched once, from the dashboard — never at inference time.</sub></p>

---

## Where the backup goes

<p align="center">
  <img src="res/backup.png" alt="The Backup and Storage tab: schedule and retention, the backup drive and disk usage, and an off-site copy mid-upload" width="860">
</p>

<p align="center"><sub>A schedule, a drive, and somewhere off-site — the whole backup story is one tab. Archives are encrypted before they leave the box, so the target never sees your data. New archives open with your master password or your recovery phrase. WebDAV, SFTP or S3 — or a second HomeBrain, which hands out a dedicated <code>replica</code> account for exactly this.</sub></p>

---

## Architecture

```
Nextcloud          Docker     Files, calendars, contacts
Home Assistant     Docker     Smart-home automation
Vaultwarden        Docker     Password manager (Bitwarden-compatible)
MariaDB            Docker     Nextcloud + Vault database
Caddy              Docker     HTTPS for the .local names
Tailscale          systemd    Private network             optional
SearXNG            Docker     Web search for the agent
Camofox            Docker     Web browser for the agent   GPU only
llama-server       systemd    Local LLM inference         GPU only
whisper-server     systemd    Speech-to-text              GPU only
OpenClaw           systemd    AI agent on Telegram        GPU only
```

Versions are pinned and updated from the dashboard in one click.

---

## Hardware

| | HomeBrain | HomeCloud |
|---|---|---|
| CPU | AMD Ryzen 5 / Intel i5 or better | Raspberry Pi 5 |
| RAM | 32 GB | 8 GB |
| Storage | 512 GB NVMe | SSD |
| GPU | AMD Radeon RX 9060 XT (16 GB) or Intel Arc Pro B60 (24 GB) | — |
| OS | Ubuntu 24.04 LTS or 26.04 LTS | Raspberry Pi OS Trixie 64-bit |

On AMD, inference is Vulkan via Mesa RADV. No ROCm. On the Arc Pro B60 it is SYCL on Intel oneAPI, about twice Vulkan's speed there; llama.cpp is built from source for it at install. The B60 is an x8 card, so it trains at PCIe 4.0 x8 on a B550 board. Its BIOS needs Above 4G Decoding and Resizable BAR on, and CSM off, or the VRAM window stays 256 MB and provisioning stops. Throughput and tuning: [BENCHMARKS.md](docs/BENCHMARKS.md).

---

## Install

```bash
# Ubuntu 24.04+ / Raspberry Pi OS 64-bit
curl -fsSL https://raw.githubusercontent.com/oalterg/HomeBrain/main/install | sudo bash
sudo /opt/homebrain/scripts/provision.sh
```

Open `https://homebrain.local`, log in, and initialize. Setup starts on the home network; turn on Remote access from the dashboard afterwards. The wizard shows the generated master password and recovery phrase **once**. (Restoring from backup: enter the old master password to keep it, or the recovery phrase to decrypt and set a new one.)

`provision.sh` prepares the host and starts the manager. It prints a factory password once if you did not pass `--factory-pass`; that password opens the wizard and is stored in `factory_config.txt` (mode 600). On AMD GPU hardware a reboot is recommended so kernel parameters take effect; it is not required to open the wizard.

---

## Documentation

| Doc | What's in it |
|-----|-------------|
| [BENCHMARKS.md](docs/BENCHMARKS.md) | Inference throughput, quantization comparisons, tuning notes |
| [DISASTER_RECOVERY.md](docs/DISASTER_RECOVERY.md) | Getting your data back onto new hardware after the box is gone |
| [REMOTE_ACCESS.md](docs/plans/REMOTE_ACCESS.md) | Reaching the box from outside with no HomeBrain server and nothing a third party can read |
| [ROADMAP.md](docs/ROADMAP.md) | Shipped features and what's next |
| [PRODUCT_REVIEW_2026-08.md](docs/plans/PRODUCT_REVIEW_2026-08.md) | Why the glue is the product, and the findings we will act on |

Photos, the hardware and an update list: [homebrain.house](https://homebrain.house).

## License

BSD-3-Clause — see [LICENSE](LICENSE).
