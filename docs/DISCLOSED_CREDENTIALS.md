# Disclosed credentials — what to rotate, in what order

**Status:** open. Nothing here has been rotated; #4 and #5 were retired on 2026-12-06. Written 2026-08-02 at the owner's request;
no production box was touched to produce it.

The gitignored `misc` file at the repo root holds live credentials for the production boxes.
It has been read into AI agent sessions repeatedly, which is what makes this a disclosure rather
than a filing problem: every one of those sessions sent the file's contents to a model provider,
and neither you nor I can un-send them. The July product review flagged it; this is the follow-up.

**One piece of good news, checked rather than assumed:** `misc` has never been committed. It is
absent from every ref in the repository (`git log --all -- misc` is empty) and is not tracked
today. There is no history to rewrite, and no public exposure. The exposure is agent sessions and
an unencrypted file on a laptop.

**Treat every credential below as known to a third party.** Moving the file into the Vault does
not change that — the values already left. Only new values do.

---

## Inventory

Values are deliberately not reproduced here. This table describes what each credential *is*, so
you can decide the order to burn them in.

| # | Credential | What it opens | If someone has it |
|---|---|---|---|
| 1 | **Recovery phrase** (6 words, production box) | Resets the master password *without knowing it* | Complete takeover of the box: dashboard, Nextcloud, Home Assistant, Vault. Highest blast radius on this list. |
| 2 | **Master password** (production, and the AMD64 test server) | Dashboard, Nextcloud, Home Assistant, Vault | Same as above, minus the need to reset anything. |
| 3 | **Home Assistant long-lived token** (berlin, valid into 2036) | Full HA REST/WebSocket API | Every device HA controls — locks, cameras, alarms — plus anything HA is configured to shell out to. Does not expire on its own. |
| 4 | **Registrar secret** (+ URL) | `Authorization: Bearer` on the registrar Cloudflare Worker | Creates Zitadel accounts in your org at will. Account-creation abuse against the identity provider, billed to you. HomeBrain no longer calls the registrar, so no box needs this secret; the deployed Worker is what keeps it useful. |
| 5 | **Pangolin `NEWT_ID` / `NEWT_SECRET`** (in the provisioning command lines) | Connects a tunnel client as *your site* | Impersonating the box at the tunnel edge — traffic for your domain can be answered by someone else's machine. HomeBrain no longer runs a tunnel, so no box needs this pair; the site in the Pangolin control plane is what keeps it useful. |
| 6 | **SSH logins** for the production and test boxes | Shell on the box, and the boxes' SSH passwords are weak (`admin`) | Root, via the `docker` group. See section 1 of [`plans/INBOUND_AGENT_CONTENT.md`](plans/INBOUND_AGENT_CONTENT.md). |
| 7 | **Factory password** (`42`, in the provisioning command lines) | The box before setup completes, and during the handover window | Low on a long-provisioned box; high on a freshly reset one. |
| 8 | **An account pair** (`OliAidana` + password) | Unclear from the file | I could not identify the service from the file, and did not guess. You know what it is — rotate it or strike it from this list. |

---

## Order

Dependencies first, so nothing you rotate gets rolled back by a step that follows it.

1. **Recovery phrase (#1) before the master password (#2).** The phrase resets the password, so a
   rotated password is worth nothing while an old phrase is live.
2. **Master password (#2).** Rotating it re-derives the dependent secrets (Vault, the agent's
   self-MCP token) as part of the same flow.
3. **HA token (#3).** Independent of #2 — the token is separate from the HA login password that
   the master-password rotation touches. It must be revoked in Home Assistant itself.
4. **SSH (#6).** Independent, and the cheapest to do.
5. **Registrar secret (#4) and Pangolin credentials (#5).** Both live outside the box — a
   Cloudflare Worker env var and the Pangolin control plane. No box uses either any more, so
   retire them rather than rotate them.
6. **Factory password (#7)** only matters at the next reset or reprovision. Use a new one then.

---

## Steps

### 1. Recovery phrase
Dashboard → **Settings → Recovery Phrase → Regenerate**. The new phrase is shown once; write it
down before closing the page. The old phrase stops working the moment the new hash is stored
(only a scrypt hash is kept — the box cannot show you either phrase again).

**Verify:** Settings → Recovery Phrase reports a phrase is set, and the old phrase is rejected by
the "verify" step of the reset flow.

### 2. Master password
Dashboard → **Settings → Master Password → change**. This drives `rotate_master_password.sh`,
which re-credentials each running service *before* rewriting `.env`, so a failure leaves the box
as it was rather than half-rotated.

**Verify, on the box, not from the confirmation message:**
- Log out and back into the dashboard with the new password.
- Log into Nextcloud as the admin user with the new password.
- Log into Home Assistant with the new password. *This one has lied before:* HA rotation reported
  success for months while writing nothing (#145). Do not skip it.
- The old password is rejected everywhere.

### 3. Home Assistant long-lived token
Dashboard → **AI → What it can use → Home Assistant** → **Disconnect**, then **Connect**. HomeBrain
deletes its old token "HomeBrain assistant" and creates a new one. For a token that you made
yourself: Home Assistant → profile → **Security → Long-lived access tokens** → delete it.

**Verify:** the old token returns `401` from `GET /api/` on the HA base URL, and the new one
returns `200`. A revoked HA token fails immediately — there is no cache to wait out.

### 4. Registrar secret
**Done** 2026-12-06 (owner).

HomeBrain no longer signs boxes up: the Cloud Account flow and the registrar went in v2026.11.14,
and an update drops `REGISTRAR_*` from `factory_config.txt`. In Cloudflare, delete the registrar
Worker with its secrets and KV namespace. Delete the Zitadel accounts it created once you no
longer need them.

**Verify:** the Worker URL no longer answers.

### 5. Pangolin `NEWT_ID` / `NEWT_SECRET`
**Done** 2026-12-06 (owner): the Pangolin server and its sites are deleted.

HomeBrain no longer runs a tunnel: an update drops the keys from `.env` and `factory_config.txt`,
and removes the `newt` container and its image. Once every box has updated, delete the sites (and
their resources) in the Pangolin control plane, and remove the DNS records that point the boxes'
domains at it. Until then the leaked pair can still connect as the site. Nothing needs the
Pangolin server behind `pangolin.homebrain.house` after that; if you run it yourself, shut it
down.

**Verify:** the sites are gone from the control plane, and the old public hostnames no longer
resolve or no longer answer.

### 6. SSH
On each box: `passwd` for every account that has a password, choosing something not derived from
the product name. Better, while you are there:

```
# /etc/ssh/sshd_config.d/01-homebrain.conf
PasswordAuthentication no
PermitRootLogin no
```

after installing your public key with `ssh-copy-id`. Password auth is the single biggest practical
risk on this list, because item 6 hands over root by way of the `docker` group.

The `01-` matters. sshd keeps the first value it reads and reads `sshd_config.d/*.conf` in
alphabetical order. Raspberry Pi OS and Ubuntu cloud images ship `50-cloud-init.conf` with
`PasswordAuthentication yes`, which wins over any file that sorts after it.

With remote access on, SSH is not reachable over the private network
(`scripts/tailnet_firewall.sh`), only from the home network. Settings -> System Configuration ->
**SSH over remote access** opens it for developers. The self-test then fails while SSH still takes
passwords.

**Verify:** `sudo sshd -T | grep -i passwordauthentication` prints `no` (reading the file is not
enough), key login works, password login is refused, and you still have a session open while
you test — do not lock yourself out of a box you cannot reach physically.

### 7. Factory password
Not rotatable in place; it is baked into `factory_config` at provisioning time. Choose a new one at
the next reprovision, and do not reuse `42`.

---

## Then deal with the file itself

Rotating without changing how the credentials are stored just resets the clock.

- **Do not re-create `misc` with the new values.** The reason the old ones leaked is that they sat
  in a plaintext file inside a repository that agents read.
- Put the new values in the Vault (Vaultwarden is already in the stack, backed up and reachable over the private network).
- If a note file is unavoidable, keep it outside the repository tree entirely — an agent working
  in this directory can read anything under it, and `.gitignore` governs commits, not reads.
- `AGENTS.md` is the place to say "never read `misc`" if you keep it. A rule an agent can see is
  worth more than one it cannot.

## What was not done

Nothing was rotated, and no production box was touched — that was the instruction. Once you have
run the steps above, the honest end state is that every value in the old file is dead. Until then,
assume all of them are live in someone else's hands.
