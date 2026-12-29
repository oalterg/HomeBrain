# Camofox browser

Status: built, 2026-11-20. It replaces OpenClaw's Chrome-driven browser tool on AI boxes. A hand-installed trial ran on .69 from 2026-11-19. Updated 2026-12-29: camofox-browser 1.20.0, Camoufox 158.0.1-beta.41, `browser.download`, one browser session per person, and `browser.handover`.

## Goal

The agent can read sites that block automated browsers, such as Google, Reddit and Cloudflare-protected pages, under three conditions:
- No third party sees what it browses.
- The browser can't take over the box.
- It costs no more prompt than the Chrome tool did.

## Decisions

1. **The browser is a container built on the box,** like Proton Bridge.
   - Its image is `homebrain-camofox`, built from `config/camofox/` with the pins in `config/versions.json`.
   - Chrome used to run on the host as `homebrain`, a docker-group user, so a browser exploit there was root on the box.
2. **HomeBrain ships its own MCP server,** `scripts/mcp-browser.py` (`homebrain-browser`), not the upstream OpenClaw plugin.
   - 14 tools: `browser.open`, `snapshot`, `click`, `type`, `press`, `select`, `scroll`, `back`, `wait`, `screenshot`, `download`, `upload`, `handover`, `close`.
   - The browser user and session come from its settings, so the model never fills those in. The owner's agent and each member's agent have their own (`CAMOFOX_USER`), so nobody's agent uses somebody else's logins.
   - The upstream plugin's `autoStart` path can't turn crash reports off. It never runs.
3. **camofox-browser runs unmodified.** Lending it to a person and uploading files are plugins of ours (`config/camofox/handover`, `upload`), loaded the way it loads its own.
   - The MCP server re-windows snapshots to 24,000 characters itself, the same way camofox's `windowSnapshot()` does it at 80,000.
   - That fits OpenClaw's 32,000-character cap per tool result, which drops the middle of anything longer.
   - It checks the server's window shape and falls back, saying so, if a camofox-browser bump changes it.
4. **Camoufox comes from its author's release** (`daijro/camoucat`, the project's new name; `daijro/camoufox` redirects there), checked against the pinned sha256 at build time.
   - Upstream's Dockerfile downloads it with no checksum.
   - During daijro's outage on 2026-11-19, jo-inc's mirror carried the same file: byte-identical, same sha256.
5. **The version is 158.0.1-beta.41,** the one camofox-browser 1.20.0 is built and tested with.
   - Move to another Camoufox only with a camofox-browser release that pins it.
   - The browser sits read-only in `/opt/camoufox`. The image build writes its `version.json`, which the release zip lacks and the server insists on, and bakes in the fingerprint model, so nothing is downloaded at run time.
   - The build runs the server's own bundle check, because `/health` answers "ok" even when no browser can start.
6. **Owner decisions (2026-11-20):**
   - Camofox replaces Chrome everywhere.
   - Raspberry Pis don't get it, since they get no AI stack.

## How it fits together

- **`ensure_camofox`** (`scripts/common.sh`) runs on AI boxes: in `setup_openclaw`, and in `update.sh` before the OpenClaw refresh.
  - It builds the image when the tag for the current pins and files (`<browser>-<camoufox>-<release>-<checksum of config/camofox>`) is missing, tags it `:current`, starts it, and removes old tags.
  - Then it purges the Chrome or Chromium HomeBrain had installed.
  - A failed build is a warning. The box keeps the browser it had.
- **`get_compose_args`** adds `--profile camofox` once `homebrain-camofox:current` exists.
  - Every compose call goes through it, so no `up --remove-orphans` path stops the browser.
  - The service has no `build:` and uses `pull_policy: never`, so `up` never builds it.
- **The `camofox` service:**
  - published on `127.0.0.1:9377` only, on its own network, so it can't reach the database or Redis by name;
  - no volumes, `cap_drop: ALL`, `no-new-privileges`, 3 GB memory limit;
  - the server restarts the browser, and loses every website login, when its processes add up to more than `BROWSER_RSS_RESTART_THRESHOLD_MB`. That sum counts shared memory once per process, about 1.6 times the real use;
  - the server's own heap is 512 MB. At upstream's 128 MB it crashed after 7 to 10 heavy pages;
  - `CAMOFOX_ACCESS_KEY`, generated per box into `.env`, is required on every request;
  - crash reports off.
- **Wiring:**
  - `SPEC_BUILDERS["browser"]` returns a spec only while the image and the key both exist.
  - `_startup_wire_if_needed` wires or unwires it when the manager starts, and `update.sh` restarts the manager after building.
  - The browser isn't a Connections card.
- **Downloads:** `browser.download` clicks a link or button and waits up to 30 s for the file, or saves the PDF the page shows. `browser.open` on a file's address saves it too.
- **Uploads:** `browser.upload` puts files from this box into an upload field, 50 MB at most, or answers the file dialog that a button opens. The files travel in the request, so the container keeps no copy. Upstream has an upload too, but it always takes the first file field of the page and needs the files on its own disk.
  - A PDF on screen comes out of the browser's own viewer. That works for files a page built itself (`blob:` addresses) and for links that work only once.
  - It reads the file from the container over the loopback API and writes it to `~/.openclaw/media/browser/` (folder 0700, files 0600), where the Nextcloud and Telegram tools can take it. Files older than 24 h are deleted.
  - The server keeps a finished download for 15 minutes, 50 MB at most.
- **Signing in:** the agent reads the login from the vault of its person (`vault.search`, `vault.reveal`) and types it in itself. The password goes from the vault to the model to the page, all on the box; the Telegram preview of a tool call shows the field, not the text.
- **Handover:** some steps need a person: a code, an "I am human" box, or a login that isn't in the vault.
  1. The agent calls `browser.handover` and gets a link, `https://<dashboard>/browser/<token>`. It gives the link to the person with OpenClaw's `ask_user`, which waits for them.
  2. The page shows the agent's browser live, on a phone or a computer. The person taps, types and pastes, then presses **Done**.
  3. Done ends the handover and presses "Ready to recheck" in the chat for them. The agent carries on.
  - **The link is the key.** Members have no dashboard password. It's random, ends after 30 minutes or with Done, and works at home and over Tailscale only.
  - **One person at a time.** All sessions share one screen. During a handover the other people's windows are moved out of the picture, and their agents get "try again in a few minutes".
  - **The agent doesn't see the password.** It can't use the browser until the handover ends, and a password that was typed but not sent is cleared first. A password in an ordinary text field isn't recognised.
  - **Logins last** until the browser restarts (an update, a reboot) or a day passes without the agent using it. Nothing is written to disk.
  - **The picture is VNC** without an open port: `src/browser_view.py` starts `x11vnc` in the container for each viewer and carries it over a WebSocket. The page uses noVNC, one file in `src/static/novnc.js`.
  - **The window takes the shape of the person's screen** and gets its old size back afterwards.
  - **Cost:** 10 MB more image. While somebody watches: about 20 MB of memory and 2% of one CPU core.
- **Updates:** OpenClaw keeps its tool servers running until the gateway restarts, and a chat keeps the tools it started with until the tool settings change. So each `homebrain-*` server in `openclaw.json` carries a checksum of `scripts/mcp*.py` (`HOMEBRAIN_TOOLS`, written by `household_agents.stamp`). An update that changes a tool restarts the gateway and gives running chats the new list. A tool that was taken away stays in a running chat's list, but OpenClaw refuses the call, until `/new`: a member's chat lists the owner's browser that way after the update to per-person browsers.
- **OpenClaw config:** with the image present, `patch_openclaw_config` turns OpenClaw's own `browser` plugin off, drops `.browser`, and removes `browser` from the main agent's `alsoAllow`.
- **Audit:** `browser.open` writes the URL or search to `mcp-browser-audit.log`, and the Logs tab shows it under Agent activity.

## Measured on .69 (x86_64), 2026-11-20

- **Build:** 2 min 46 s.
- **Image:** 3.16 GB, of which Camoufox unpacked is 1.29 GB.
- **Memory:** 418 MiB idle, 537 MiB after a browsing run.
- **Sites:** Google search returned real results with no captcha, Reddit loaded, and nowsecure.nl (Cloudflare) passed.
- **Paging:** a 453k-character Wikipedia article read in windows 0, 21800, 43600 and 65400, each result 24,074 characters.
- **Tools:** all 11 work over stdio. Paging right after a click retries correctly.
- **Network** (DNS replies captured in the container's namespace):
  - 60 s idle: no lookups at all.
  - Browsing: only the sites visited and what their pages load.
  - Nothing to Mozilla, askjo or Sentry.
  - Names resolve through Docker's resolver. Camoufox has no DNS-over-HTTPS settings.
- **`tools/list`:** 4,053 characters for the 11 tools.

## Measured with 1.20.0 / 158.0.1-beta.41, 2026-12-29

- **Update:** a real `update.sh` from the 152 browser took 2 minutes on a CI machine and used 1.2 GB more disk. The build alone took 4.5 minutes on .69, with a 1.3 GB download (twice the old one).
- **End to end:** after that update the agent signed in to a test portal, downloaded two invoices and filed them in Nextcloud, byte-identical.
- **Downloads:** link, form, slow file (9 s), file behind a login, PDF shown in the same or a new tab, page-built file saved or shown, 30 MB page-built PDF, one-time PDF. All arrive byte-identical on x86_64 and arm64.
- **Sites from .69 (home connection), old and new version side by side, twice:** Reddit and Google work in both. The scrapingcourse.com Cloudflare challenge stops both. From a data centre, Reddit blocks both.
- **Memory:** 24 page loads of eight heavy sites with up to 12 tabs open. 128 MB heap: 2 crashes in each of 2 runs. 512 MB heap and the 3 GB limit: none in 2 runs, one browser restart each.
- **Network:** nothing while idle for 45 s. In use, the visited sites plus Firefox's plugin check (`aus5.mozilla.org`, `ciscobinary.openh264.org`). Camoufox leaves that check on because sites can tell when H.264 is missing. It carries the browser version and system, not the sites visited.

## Risks

- **Camoufox is a beta Firefox fork,** pinned at 158, and its security fixes trail Firefox's. The container is the mitigation, not a fix.
- **The browser can reach the LAN,** like any browser on it. A page can make it fetch local addresses.
- **Upstream churn.** On a camofox-browser bump, check `SERVER_CHARS`/`SERVER_TAIL` in `mcp-browser.py` against `lib/snapshot.js`, and check which Camoufox version it supports.
- **Untrusted pages** can carry prompt injection. The workspace `AGENTS.md` treats browser content as untrusted data.
- **DataDome sites** still block.
- **Cloudflare's "Verify you are human" box** stops the agent on some sign-in pages (1&1, 2026-12-28). HomeBrain does not solve captchas for it: the person ticks the box in a handover. That worked at 1&1 on 2026-12-29, and the agent then downloaded the invoice without another check.
- **Whoever has the link has the browser** for up to 30 minutes, with that person's logins. It goes through Telegram, whose servers can read it but can't reach the box.
