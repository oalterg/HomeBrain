# Simpler setup and Tailscale

**Status:** 2026-12-29. Steps 1 and 2 are built and tested. Steps 3 and 4 are
planned.
**Problem:** Users say that setup and Tailscale are too complicated. The owner
goes to the Tailscale console for HTTPS, sign-in expiry and the access rule,
then again for each person. The dashboard shows every rare setting all the time.
**Essence:** The box does the console work. Each person gets one message. The
dashboard shows the main task, and the rest opens on a click.

Related: [`REMOTE_ACCESS.md`](REMOTE_ACCESS.md) (the two rules, the lock, sharing).

## Steps

Steps 1 and 2 are one pull request, because the new parts of the dashboard replace
the removed ones. Steps 3 and 4 get their own. Each one must remove more code than
it adds, or say why not.

1. **Clean up and fold.** No new function.
   - One install command: `install` starts `provision.sh` itself.
   - First screen: **Set up as new** or **Restore a backup**.
   - Settings, and the rare parts of Backup and Connectivity, are closed lines.
     A link from another tab opens the line that it points to.
   - Remove the leftovers of the public address (Funnel), which was never
     released, and the phone setup sheet, which step 2 replaces.
   - Remove the OS user `admin`. No service uses it, and `provision.sh` stops on
     an Ubuntu image that has a group with that name.
   - Finish the first setup of Home Assistant. HomeBrain left two of its four
     steps open, so a household member was refused after the sign-in until the
     owner had opened Home Assistant once.
2. **One-day key and one invitation.** The owner pastes a Tailscale API access
   token that expires after one day. The box then:
   - joins the network, switches on HTTPS and switches off its key expiry
   - writes the access rule, only over Tailscale's own default policy
   - makes five single-use share links, and deletes the token.

   Before that, the same list offers a word name for the network: Tailscale's DNS
   page → **Rename tailnet** gives `cat-crocodile.ts.net` instead of
   `tail1a2b3c.ts.net`. The API has no call for this, so the owner does it.

   **Copy invitation** gives one message for each person: the share link, the
   addresses, and a link that opens the Home Assistant app with its address
   filled in. The password goes separately. No link leaves the box before the
   access rule is confirmed. The sign-in without a key stays as the fallback.
   Status lists remote access before phones, because phones then need no
   certificate of the box.
3. **Simpler lock.** Put its two secrets on the recovery sheet. Show the owner's
   own waiting phone for approval on the same screen.
4. **A name for each app, without ports.** Build this as soon as Tailscale is
   ready; it does not wait for the other steps. See below.

**While we work:** use the one request helper `api()` in `dashboard.js` for each
function that we change. Approximately 90 calls still repeat the same lines. Do
not convert them all at once: that is a large change without a benefit for users.

## Evidence (2026-12-29)

| Shown | Before | Prototype |
|---|---|---|
| Remote access, connected | 232 words, 5 buttons | 76 words, 2 buttons |
| Phone setup for one person | 171 words, 5 buttons | 76 words, 2 buttons |
| Settings tab, height | 3247 px | 535 px |
| Product code | | 220 lines fewer |

- Virtual machine without a GPU (Ubuntu 24.04): the one install command takes
  227 s on a fresh system, with downloads. Setup takes 115 s after the button
  (measured before the change). No tab of the dashboard has a page error.
- The checks of the CI workflow pass, except the factory reset, which was not
  run. Some checks were changed to match the new texts. No check was added.
- The key steps work on a new, real Tailscale account at the first try: the box
  joined, its key expiry is off, the access rule is in force, the four addresses
  have valid Let's Encrypt certificates, and five share links exist. The token is
  gone from the account, and no log contains it.
- A second real account accepted a share link. The box shows this person with
  access to the three apps only.
- Android phone, connected through a Tailscale relay: Nextcloud and Vault work
  from the invitation, and the dashboard does not open. The Home Assistant app
  showed a connection error, caused by the open setup steps (step 1). It works
  after the correction.
- The error cases pass against a simulated Tailscale API: edited policy, expired
  key, key of another network, refused share links.
- iPhone: a tap on a Nextcloud login link does not open the app
  ([nextcloud/ios#530](https://github.com/nextcloud/ios/issues/530)), and
  Bitwarden has no link for a server address. Those two addresses are therefore
  copied. A separate page with buttons would not help, so there is none.

**Not proven yet:** the invitation on an iPhone.

## Step 4: names without ports

| Now | Then |
|---|---|
| `https://homebrain.<network>.ts.net:9443` | `https://nc.homebrain.<network>.ts.net` |
| `https://homebrain.<network>.ts.net:8443` | `https://vault.homebrain.<network>.ts.net` |
| `https://homebrain.<network>.ts.net:10000` | `https://ha.homebrain.<network>.ts.net` |

**Start signal.** `tailscale status --json` shows `dns-subdomain-resolve` in
`Self.CapMap`, and `nc.<box name>` resolves. On 2026-12-29 the name did not
resolve on a test network (client 1.106.6). Tailscale reopened
[issue 1196](https://github.com/tailscale/tailscale/issues/1196) on 2026-11-02
"as we prepare to roll out", without a date.

**What the build must do**

- Use the new names only on a box that has the capability. Tailscale can switch
  it on for one network at a time.
- Keep the port addresses, so that connected phones continue to work.
- Open 443 on the private network without a conflict with Caddy: a `serve` on 443
  stopped the home names before (`REMOTE_ACCESS.md` §9).
- Keep the `.local` names unreachable from the private network. The dashboard
  takes them for the home network (`_is_lan_request` in `src/app.py`).
- Add 443 to the access rule and to the two checks that read it (`_only_mine`
  and `_apps_only` in `src/mesh.py`). Owners who pasted the old rule need the
  new one. The dashboard must stay closed to other people on 443.
- Take the names from `config/names.json`.

## Rejected

- **A public address:** no extra app on the phone, but three login pages on the
  internet.
- **One Tailscale device for each app:** no ports today, but three invitations
  for each person.
- **Tailscale during the installation:** one more way to do the same thing. The
  Status tab shows it as an open job directly after setup.

## Risks

- **The token has full access to the owner's network** until the box deletes it,
  or for one day at most. The box never stores it. `REMOTE_ACCESS.md` rejects a
  long-lived key, and that stays so.
- **More people than share links:** the owner pastes a new one-day key. Unused
  links expire after 30 days. A box that was set up before this change has no
  links yet. The invitation then comes without one, which is enough for a new
  phone of a person who already has access.
- **A person whose own network has the lock on** (another HomeBrain owner) must
  approve the shared box in their own dashboard first. Until then their devices
  drop it. Seen in the test on 2026-12-29.
- **A public address that somebody opens by hand** with `tailscale funnel` is no
  longer shown in the dashboard. The next publish still removes it.
- **A new network name on a box in use** breaks the old addresses, and every phone
  needs the new ones. Such a box best waits for step 4, which changes the
  addresses anyway.
- **Test before step 4:** the new names work for a person the box is shared with.
- **Undo:** revert the pull request. Addresses and accounts do not change.
