# Remote access — no HomeBrain server, nothing a third party can read

**Status:** shipped 2026-11-14, private network only. Signed in and working
on .69. The lock, resume from a real backup, arm64 and the phone apps have not
been walked on hardware; the list is in
[`TESTING.md`](../TESTING.md#remote-access-private-network). §9 says what was
built and where it differs from the proposal below, including the public
address, which was built and taken out.
**Date:** 2026-11-13, built 2026-11-14
**Essence:** The box joins a mesh VPN on the owner's own account and
publishes the dashboard and the three apps on its own name there. No server
in the path can decipher the traffic, and HomeBrain runs none of them.

Related: [`PRODUCT_REVIEW_2026-11.md`](PRODUCT_REVIEW_2026-11.md) (why this is
the missing element), [`LAN_HTTPS.md`](LAN_HTTPS.md) (the LAN face this must
sit beside), the Pangolin and Cloudflare tunnels (what it replaced; removed,
see §9 "Tunnels removed"),
[`HOUSEHOLD_ACCOUNTS.md`](HOUSEHOLD_ACCOUNTS.md) (members' phones).

---

## 1. The two rules

1. **HomeBrain operates no servers.** Not a tunnel, not a relay, not an
   account service, not DNS.
2. **No third-party server can decipher the traffic.** Any machine between a
   phone and the box that the owner does not physically hold sees ciphertext
   only. Encryption ends on the phone and on the box.

Rule 2 is stricter than "we trust the provider." A provider that terminates
TLS fails it, however reputable.

Reaching a box behind a home router needs a rendezvous somewhere; that is
physics (August review §A3). These rules do not forbid a rendezvous. They say
whose it is (not HomeBrain's) and what it may see (who connects and when,
never what is said).

---

## 2. How each path measures up

| Path | HomeBrain server | Third party can decipher | Verdict |
|---|---|---|---|
| Factory Pangolin (`*.homebrain.house`) | Yes | Yes — TLS ends at the Pangolin edge | Fails both. Retire. |
| Owner-run Pangolin on a VPS | No | Yes — TLS ends on a machine the hosting company holds | Fails rule 2. |
| Owner's Cloudflare Tunnel | No | Yes — Cloudflare terminates TLS | Fails rule 2. |
| Plain WireGuard + port forward | No | No | Passes, but does not work behind carrier-grade NAT (Starlink). Not a product. |
| Tor onion services | No | No | Passes, but needs Orbot on every phone and is slow. Not a product. |
| **Mesh VPN, private** | No | No, with Tailnet Lock on (§3) | **Passes.** |
| **Mesh VPN public address (Funnel)** | No | No — TLS ends on the box (§3, one caveat) | **Passes with a caveat.** |
| Telegram bot | No | **Yes** — bot chats are not end-to-end encrypted | **Stated exception to rule 2.** See §7. |
| Off-site backup (rclone) | No | No — archives are encrypted before they leave | Passes. |
| Health alert email | No | Yes — the owner's mail provider reads the alert | Fails rule 2 for alert text only. See §7. |

---

## 3. How a mesh VPN works

Tailscale is the candidate. Its client is open source; its coordination
service is not something HomeBrain runs.

1. **Each device runs a client that holds its own private key.** WireGuard
   underneath. The key never leaves the device.
2. **A coordination service introduces the devices.** It hands each device
   the others' public keys and current network addresses.
3. **Devices then connect to each other directly, encrypted end to end.**
   Both sides dial outward, which gets through home routers and
   carrier-grade NAT with no port forwarding.
4. **If a direct connection fails, traffic goes through a relay** that sees
   only ciphertext.
5. **Each device gets a stable private address and a name** under the
   owner's network domain (`<name>.<tailnet>.ts.net`).

### What Tailscale's documentation says (read 2026-11-13)

- **Free plan:** "Free forever", up to 6 users, unlimited user devices, for
  non-commercial use.
- **Funnel** publishes a device on the public internet at its `ts.net`
  name. It "can only listen on ports 443, 8443, and 10000." The client on
  the device "terminates the TLS connection." "Funnel relay servers do not
  decrypt the traffic between public devices and your device." Traffic is
  "subject to non-configurable bandwidth limits" (figures not published).
  It is "available for all plans" and "currently in beta."
- **Tailnet Lock:** without it, "if Tailscale were malicious, and stealthily
  inserted new nodes into your network, then Tailscale could send or receive
  traffic to your existing nodes in plaintext." With it, new devices must be
  signed by a key the owner holds before others accept them. Available on
  the free plan.

### What that means for rule 2

- **Private mesh passes only with Tailnet Lock on.** Without it the
  coordination service is trusted not to add a device of its own. HomeBrain
  must turn the lock on at join time, not offer it as an option. The box and
  the owner's first phone are the signing devices.
- **Funnel passes on the relay.** The relay forwards an encrypted stream it
  cannot open.
- **Funnel's caveat (my inference, not from the documentation):** the public
  name lives in a DNS zone Tailscale controls. A party controlling a name
  can obtain a certificate for it and point the name elsewhere. That would
  be an active, publicly logged attack rather than passive reading, but it
  is not excluded by design the way the private mesh with the lock is.
  State it; do not hide it.
- **What the third party does see:** which devices exist, when they connect,
  their network addresses, and for Funnel the public name being reached.
  Metadata, not content.

---

## 4. The design

One dependency, two modes.

| Service | At home (unchanged) | Away | Why that mode |
|---|---|---|---|
| Dashboard | `https://homebrain.local` | Private mesh only | Holds the master password. Never on the public internet. |
| OpenClaw chat (`/openclaw/`) | via dashboard | Private mesh only | Same session, same reason. |
| Box-to-box backup | — | Private mesh only | Two boxes, no phones involved, strongest path available. |
| Nextcloud | `https://nc-homebrain.local` | Public address | Phone app with nothing extra installed; members' photo backup. |
| Vault | `https://vault-homebrain.local` | Public address | Bitwarden app with nothing extra installed. |
| Home Assistant | `https://ha-homebrain.local` | Public address | Companion app with nothing extra installed. |

An owner who wants the strictest setting turns the public address off and
puts the mesh app on every phone. That is a switch, not a second design.

### What the owner does

1. Creates a free account with the mesh provider (Google or Apple sign-in).
2. Dashboard → Connectivity → **Remote access** → pastes one join key.
3. The box joins, turns on the lock, requests its certificate, and shows the
   addresses.
4. Installs the mesh app on their own phone and signs in. That phone becomes
   the second signing device.

### What a household member does

With the public address on: nothing new. Their sheet lists one server URL per
app, as today.

With it off: install the mesh app, accept an invitation, leave it on.

---

## 5. Open questions — settle before building

**Q1. Three ports on one name.** Funnel offers one name and ports 443, 8443
and 10000. Three apps fit exactly: one port each. `LAN_HTTPS.md` exists
because "ports are an implementation leak." The alternative is one port with
path prefixes, which Nextcloud and Home Assistant handle badly. Proposal:
accept ports on the away address, hidden inside a QR code, never typed.

**Q2. One URL or two per app.** At home the name is `nc-homebrain.local`;
away it is `<name>.<tailnet>.ts.net:8443`. Home Assistant's app has separate
home and away URLs. Nextcloud and Bitwarden take one. Options: phones use
the away address everywhere (simple; home traffic then depends on the
internet being up), or the LAN resolves the away name to the box locally.
Needs a test, not an argument.

**Q3. Bandwidth.** The Funnel limit is unpublished. Phone photo and video
upload is the workload that will find it. Measure on the test box with a
real camera roll before committing.

**Q4. Beta.** Funnel is labelled beta. The private mesh is not. If Funnel
proves unreliable, the fallback is the strict setting for everyone.

**Q5. Members and the six-user cap.** Only relevant with the public address
off. Six covers most households; state the number.

**Q6. Plan terms.** The free plan is for non-commercial use. An owner using
their own account at home fits. HomeBrain must not sign owners up, hold
their keys, or resell the service.

**Q7. One VPN at a time.** A phone runs a single VPN. A member with a work
VPN cannot use the strict setting. Another reason the public address is the
default for apps.

**Q8. Trusted proxies.** Nextcloud, Home Assistant and Vaultwarden each have
a list of proxies and hostnames they accept (`configure_nc_ha_proxy_settings`
in `common.sh`). A new name and a new front door are a third copy of that
fact. One owner per fact (August review §C2).

---

## 6. Build order

1. **Prove it by hand on the test box.** Join, lock, Funnel three ports,
   connect all three phone apps from mobile data, upload a camera roll,
   replicate a backup between two boxes over the mesh. Answers Q1–Q4. No
   code until this passes.
2. **Join from the dashboard.** Host-level service, not a container.
   `detect_platform` covers ARM and x86. Self-test row with three outcomes.
3. **Lock on by default,** with the owner's phone as second signer and a
   recovery path written into `DISASTER_RECOVERY.md`. A lost signing key
   must not strand the box.
4. **Public address switch** and the proxy/hostname settings behind it.
5. **Onboarding sheet and QR** for owner and member phones.
6. **Replica card** shows the mesh address.
7. **Migrate `berlin` and `miami`,** then retire the factory tunnel,
   registrar and Cloud Account card (review §5 S6). Registrar and Cloud
   Account card are removed, and so is the tunnel on the box side; the two
   boxes still need remote access turned on, and the factory Pangolin shut
   down.
8. **Demote Cloudflare and owner-run Pangolin.** Both fail rule 2. Done by
   removal (§9 "Tunnels removed").

---

## 7. Decisions rule 2 forces elsewhere

These are the owner's to make. They are outside the tunnel but inside the
rule.

**Telegram — decided 2026-11-14: stated exception.** Telegram stays the
default chat. The README, the AI card and the Messaging Channels card now
say that Telegram can read a bot chat. Rule 2 reads "…except the messenger
you choose to link." The reasoning that was on the table:

Bot chats are readable by Telegram's servers: prompts, replies, camera
stills, delivered files. Under rule 2 as written, Telegram fails. Two honest
positions:

- **Exception, stated.** Telegram stays the default chat because it needs no
  app and pushes. The README and the Messaging Channels card say Telegram
  can read it. Rule 2 then reads "…except the messenger you choose to link."
- **Opt-in.** Once the mesh exists, the box's own chat at `/openclaw/` is
  reachable from anywhere over a path that passes rule 2. It becomes the
  default; Telegram is offered with the warning. The cost is push: nothing
  wakes the phone when the agent has something to say, and alerts, watcher
  pings and media delivery all assume a messenger today.

The owner chose the first. The box's own chat is reachable over the private
network anyway (`https://<name>:4443`, then Chat), so the second stays open
without more work.

**Health alert email.** The alert text passes through the owner's mail
provider. Low sensitivity ("backup failed"). Keep, and keep the text free of
anything personal.

**The dashboard sentence.** Fixed: "Inference never leaves the device. Chat
goes through the messenger you link below."

---

## 8. Non-goals

- A HomeBrain-run relay, coordination server, or DNS.
- A self-hosted coordination server as the default. It needs a public
  machine, which is a server the owner runs. Fine for experts, unsupported.
- A native HomeBrain mobile app.
- Plain WireGuard with port forwarding.
- Path-prefix hosting of Nextcloud or Home Assistant.

---

## 9. What was built (2026-11-14)

Code: `src/mesh.py` (the only place that runs the client), routes under
`/api/mesh/` in `src/app.py`, `ensure_tailscale` in `scripts/common.sh`, the
**Remote access** card on the Connectivity tab.

### Differences from the proposal

- **Sign-in link, not a pasted key.** §4 said "pastes one join key." The
  client offers a sign-in link with no key at all, so the owner clicks
  **Connect**, opens the link, and signs in. HomeBrain never holds a
  credential for the owner's account.
- **Three explicit steps, not one.** Connect, then **Turn on remote access**,
  then optionally **Give the phone apps a public address**. Turning it on
  restarts three services and changes every away address, so it does not
  happen as a side effect of signing in. The public address is off until
  asked for: it puts three login pages on the internet.
- **The lock is a button, not automatic.** §3 said HomeBrain must turn it on
  at join time. It is tailnet-wide: it changes how every device on the
  owner's existing network is admitted, and it produces secrets that must be
  written down. The card shows "The lock is off" as a warning until it is
  on, and says what that means. Rule 2 is not met for the private path until
  the owner presses it. This is the one place the build is weaker than the
  rule, on purpose; revisit after the hardware walk shows what init does to a
  network that already has devices.
- **No support secret.** `lock init` is run without
  `--gen-disablement-for-support`. That flag gives Tailscale a secret that
  turns the lock off.
- **A third remote provider, not a new mode.** Turning it on writes the same
  keys the tunnel writes (`DEPLOYMENT_MODE`, `NEXTCLOUD_TRUSTED_DOMAINS`,
  `HA_TRUSTED_DOMAINS`, `VAULT_DOMAIN`, …) plus `MESH_DOMAIN`. Trusted
  domains, the vault URL, pairing links and the replica URL follow with no
  second copy of those facts (Q8). It is now the only remote provider; the
  tunnels are removed.

### The addresses

| Service | Address | Public address allowed |
|---|---|---|
| Nextcloud | `https://<name>:9443` (was 443 as built; see below) | No |
| Vault | `https://<name>:8443` | No |
| Home Assistant | `https://<name>:10000` | No |
| Dashboard and chat | `https://<name>:4443` | No |

A public address can only use 443, 8443 and 10000. Three apps take all
three, so the dashboard sits on a port that cannot be made public. That is
structural, and `test_mesh.py` pins it.

**Nothing else of the box is on the private network.** The box joins as a
full device, so without a filter every port it listens on was reachable from
the whole network: SSH with a password login, Caddy's 80/443, mDNS (issue
#300). `scripts/tailnet_firewall.sh` drops everything on `tailscale0` except
the four ports above, port 80 for the short addresses (below), ping, and
replies to connections the box opened.
tailscaled runs it before it starts (a systemd drop-in written by
`ensure_tailnet_firewall`), so a box whose filter cannot be installed does not
join the network. The rules sit in mangle PREROUTING, ahead of Tailscale's
accept-everything `ts-input` and Docker's port forwarding.
Settings -> System Configuration -> **SSH over remote access** lets SSH
through as well, for developers; the self-test fails while SSH then still
takes passwords. Tailscale's own peer port is dropped with the rest, so
Taildrop to the box does not work.

### Open questions, answered or not

- **Q1 (ports).** Accepted as proposed.
- **Q2 (one URL or two).** Built as one: the away address is the app's
  address, as it is with a tunnel today. Cost: with the public address on, a
  phone at home also goes out through the relay. Not measured.
- **Q3, Q4 (bandwidth, beta).** Open. Need the signed-in walk.
- **Q8 (proxies).** No new proxy entry needed: the client proxies from the
  host, so requests arrive from the Docker bridge like Caddy's do. From the
  pinned source (`ipn/ipnlocal/serve.go`), it keeps the original `Host` and
  sets `X-Forwarded-Host`, `X-Forwarded-Proto` and `X-Forwarded-For`. Read,
  not observed.
- **New: Vault attachments.** Vaultwarden builds attachment links from its
  one configured address, which becomes the away address. On the home
  network by `.local` name, attachment downloads may point at the away name.
  Same as a tunnel box today. Unchecked.
- **New: lost box with the lock on.** See
  [`DISASTER_RECOVERY.md`](../DISASTER_RECOVERY.md#remote-access-after-a-restore).
  Encrypted backups now carry the device/signing key. Restore stages it;
  **Resume as the same device** is explicit, because the original box must be
  permanently offline. Old and unencrypted backups need a new sign-in.

### Not built

- Migrating production boxes off the factory tunnel and shutting down that
  infrastructure (§6 step 7). The box side is removed (see "Tunnels removed");
  turning remote access on for each box and shutting the factory Pangolin
  down are the owner's.
- Any change to the setup wizard. Remote access is turned on after setup.


### Completion of the dashboard and recovery paths

- The registrar worker, registration API/gate, Cloud Account card and remote
  heartbeat sender are removed. Old provisioning arguments are accepted and
  ignored. Saved notification recipients still work without contacting a
  registration service.
- Turning remote access off clears the Tailscale listeners, and redeploy
  refreshes chat's allowed origins.
- **Save phone setup sheet** explains joining the private network, approval
  when the lock is on, and all four app addresses. Household pairing also
  explains when Tailscale is required. The card shows sign-in expiry.
- Encrypted backups carry `tailscaled.state`; restore stages it root-only.
  Resuming requires the owner to confirm that the old device is offline. A
  new restore replaces any previously staged identity, and factory reset
  removes staged and pre-resume keys.
- Publication failure clears all listeners, leaves app configuration unchanged,
  and offers a retry. If cleanup itself fails, the error explicitly says apps
  may still be public. The dashboard is always served privately on 4443.

### The public address was taken out (2026-11-14)

§4 gave the three phone apps a public address (Funnel). It was built, and
removed before release on the owner's question "do we need it at all?":

- It is the one path with a rule-2 caveat (§3): the name lives in a DNS zone
  Tailscale controls.
- It puts three login pages on the internet.
- It is labelled beta and its bandwidth limit is unpublished (Q3, Q4).
- On .69 the owner's first click on it never returned. Funnel itself was
  allowed on that network and a hand-run `tailscale funnel` succeeded at once,
  so the hang was in the dashboard path; it was not root-caused before the
  feature was cut.

What remains: every address is private, every phone needs the Tailscale app.
`mesh.publish()` runs `serve` only, which also takes away a public address
switched on by hand, and the card reports one if it sees it. The tables in §2,
§4 and "The addresses" above describe the proposal; read "public address" there
as not shipped.

### Found on the first signed-in box (.69, 2026-11-14)

- **Turning remote access on took the LAN names down.** The client binds
  `<tailnet address>:<port>` on the host for every published port. With
  Nextcloud on 443, Docker could no longer publish Caddy on "443, every
  address", Caddy did not start, and `homebrain.local` and the three app
  names stopped answering. From the pinned source that host listener only
  serves traffic from the box to itself, retries forever, and cannot be
  switched off.
  First fix, abandoned: publish Caddy's 443 on the LAN address and loopback
  only. It worked until a reboot, where Docker started before the box held
  its LAN address and Caddy came up with no ports at all.
  Shipped fix: Nextcloud's private-network port is **9443**, and no published
  port is one Caddy uses. Nothing about the LAN edge changes. Only 443 was
  ever tied to the public address, which is gone.
- **A failed publish cleared a working one.** Found by reading. A publish
  that fails while remote access is already on now leaves it as it was, so an
  owner on the dashboard through the private address is not cut off.
- `publish()` retires ports left from an earlier layout, which is how .69
  moved from 443 to 9443.

These paths are checked locally; the signed-in hardware checklist remains in
`docs/TESTING.md`. No real-tailnet or phone validation is implied by local checks.

### Household members: share the box, do not invite (2026-11-20)

Members used to be invited as users of the owner's network (Users, Invite).
On the first real household that meant an email per person, a second trip to
approve each one, and then a member who reached every device on the owner's
network: Tailscale's default rule lets every device reach every port on every
other one, so a member could reach the owner's laptop and the box's SSH.

Now the owner **shares the box** with each person (Machines, `homebrain`,
Share, a single-use invite link). The person signs in with their own account
and accepts. A share reaches the shared machine only, needs no approval, and
is revoked per person. One rule, pasted once, keeps shared users to the three
app ports and leaves the owner's devices as they were; `mesh.household_rule()`
builds it from `APPS`.

The **Household** section of the Remote access card runs this. It lists who
has accepted a share (and flags anyone who is still a member), offers the
rule with Copy and a link to the policy editor, and says **Limited** only
when the rules the network sends the box (`tailscale debug netmap`,
`PacketFilterRules`) let nothing but the owner's own devices past the three
app ports. A source it cannot read as one of the owner's addresses counts as
someone else.

Still no key on the box. Creating share links and writing the policy need the
Tailscale API and a long-lived credential that can rewrite the owner's rules
and share any of their devices. The owner chose the two console steps over
that. Costs: the card cannot see a link nobody has accepted yet, and
`debug netmap` is a debug command whose output Tailscale does not promise to
keep. If it changes, the card says it could not read the rules; it never
says Limited.

Seen on the Pi (2026-11-20, 1.104.7), one share accepted: the box's rules
give the owner's four devices every port and the shared device 9443, 8443
and 10000 only, each address listed singly; the check reads Limited. Status
names neither the shared device (`device-of-shared-to-user`) nor its user,
so names come from the netmap's profiles. Not yet walked: the apps from that
person's phone on mobile data.

**Shared devices need no approval (2026-12-25).** The lock blocks every new
device, also the second phone of someone who has accepted a share. The owner
could not tell whose it was, so the approval checked nothing. Now
`mesh.approve_shared()` signs a waiting device within 15 seconds when the rules
let its address reach the three app ports and nothing else. The owner's own new
devices still wait: they reach every port. So does everything when the rule is
not pasted. The cost: Tailscale could add a device as a shared one, and the box
would sign it. It would then stand before the sign-in pages of the apps.
Rejected: a second approval per person, because the box does not learn whose
waiting device it is.

Not in scope: Tailscale's declarative sharing (alpha, three networks at most,
both sides edit their policy).

### Short addresses (2026-12-25)

The question was whether the `.local` names could work from anywhere on the
private network. They cannot:

- Apple devices look up a two-part `.local` name by multicast on the local
  network only, and Tailscale does not carry multicast. Android with a VPN on
  sends `.local` to ordinary DNS instead (AOSP `res_cache.cpp`:
  `is_mdns_supported_transport_types`), which does not know the name.
- The names are not unique. Two boxes on one LAN both answer for
  `nc-homebrain.local`.

Tailscale already gives the owner's devices the box's bare name, so that is
what the owner types:

| Typed | Goes to |
|---|---|
| `homebrain/` | Dashboard |
| `homebrain/nc/` | Nextcloud |
| `homebrain/vault/` | Vault |
| `homebrain/ha/` | Home Assistant |

Port 80 on `tailscale0` reaches Caddy, which hands a bare name to the
dashboard's `/go/<word>` route and nothing else; that answers with a page that
opens the app's real address, whose certificate is valid.

**At home without Tailscale (2026-12-28).** Many routers (a FRITZ!Box, for one)
resolve `homebrain` to the box too. The route used to redirect there as well, to
an address that exists only with Tailscale on. The box cannot tell the two
visitors apart: Tailscale masquerades what it forwards into Docker, and Docker
proxies IPv6, so Caddy sees the bridge gateway for both. The browser can. The
page asks for the private-network address and opens the home name
(`https://nc-homebrain.local`) when it does not answer. That name uses the box's
own certificate, so a device without it shows a warning.

**One list.** `config/names.json` holds each app's name at home, its short word
and its private-network port. Python reads it through `src/names.py`, the shell
through `name_of` (`common.sh`), the dashboard's pages get it from Python, and
the private-network filter and the mDNS publisher read it directly.
`config/Caddyfile` is static and repeats the home names; `test_lan_https.sh`
fails when the two differ, or when code writes a name by hand. The
`@homebrain.local` in member accounts is part of a login, not an address, and
does not come from there.

- **443 stays closed.** No certificate exists for a bare name, and Caddy serves
  the `.local` names there, which the dashboard takes for the home network.
  Chrome and
  Firefox do not try HTTPS first on one; Safari may, and WebKit gives up after
  at most 3 seconds. From their sources, not measured on a phone.
- **The last slash matters.** Without it Chrome treats `homebrain/nc` as a
  search until the address is in its history. Firefox on Android searches for
  both: it wants a dot, a colon or `http://` (`UrlStringUtils.isURLLike`).
- **The owner's devices only.** Someone the box is shared with knows it by its
  full name, and the access rule does not give them port 80.
- **Phone apps keep the full address.** They store one URL, and it has to be the
  one with the certificate.
- **An update has to restart Caddy.** `up -d` leaves it running when only the
  mounted Caddyfile changed, so new routes used to wait for the next reboot.

Considered: Tailscale Services give each app a name without a port, but the
serving device must have a tag instead of an owner, which breaks the sign-in
and the household share. Names under the box's own
(`nc.homebrain.<tailnet>.ts.net`, tailscale issue 1196) would replace the ports;
the pinned client has the code, Tailscale has not switched it on. The plan
for that day: [`SIMPLER_SETUP.md`](SIMPLER_SETUP.md), step 4.

### Tunnels removed (2026-11-26)

Pangolin (factory and owner-run) and Cloudflare Tunnel are gone from the
product: the `newt` and `cloudflared-*` services, the dashboard's Tunnel card
and Status row, the wizard's access-mode choice, the `/api/tunnel*` routes,
`provision.sh`'s tunnel arguments and repoint, and the handover gate that held
a tunnel down until the credentials were claimed. Both failed rule 2, and the
private network covers what they did.

- **Update cleanup.** Every box moved to the private network before its
  update, so the update only cleans up: `retire_tunnel` (`common.sh`, called
  by `update.sh`) drops the `PANGOLIN_*`, `NEWT_*` and `CF_*` keys from `.env`
  and the tunnel and registrar keys from `factory_config.txt`;
  `up --remove-orphans` removes the tunnel container and
  `prune_superseded_images` its image. The Pangolin server, sites and
  `*.homebrain.house` tunnel hostnames are deleted.
- **Provisioning.** `provision.sh [FACTORY_PASS]` or `--factory-pass`. The old
  tunnel arguments are refused with a pointer here, rather than silently
  ignored; the retired registrar arguments are still ignored.
  `factory_config` lines from older provisioning are inert.
- **Health.** The checker's remote-access row reads the private network only.
  Its id stays `tunnel` so a box does not re-alert on the rename.
