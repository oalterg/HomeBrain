# Restore a replacement HomeBrain from another HomeBrain

**Implemented, and proven on a Raspberry Pi · 2026-12-28.** Still open: a run
over Tailscale's own service with Tailnet Lock, and a WAN transfer. See the
[disaster recovery guide](../DISASTER_RECOVERY.md#verification-and-limits).

## What the owner should be able to do

The original appliance and its USB drive are gone. A second HomeBrain holds an
encrypted full backup behind Tailscale. From a browser on the replacement's
local network, the owner can recover the household using the credentials they
saved offline. No shell or access to the original hardware is required.

1. Sign in to the setup wizard and select **Restore system → Another HomeBrain**.
2. Authorize temporary private network access and complete any device approval.
3. Enter the receiver's WebDAV address, folder and replica credentials. Choose a
   full backup by date and size.
4. Check space, download the archive and close the temporary connection. Show
   progress and allow cancellation or retry before installation starts.
5. Verify the download with the master password used at backup time or, for a
   [dual-wrapped archive](BACKUP_UNLOCK.md), the recovery phrase.
6. Install and restore through the existing local restore path. Confirm access
   to the restored data, choose a permanent network identity and explicitly
   decide whether to restart replication.

## Findings before implementation

The [documented drill](../DISASTER_RECOVERY.md) used same-host SFTP. A fresh
replacement cannot reach the private WebDAV receiver from the wizard. A normal
Tailscale sign-in would make [stage_mesh_identity](../../scripts/common.sh)
skip the saved identity, as intended for an already connected appliance.

The original [wizard](../../src/templates/welcome.html) also enabled mirroring to list
archives. [Initial setup](../../src/app.py) deployed the stack before
[restore.sh](../../scripts/restore.sh) fetched the archive. A failed transfer
can leave the owner with a fresh installation. In an isolated shell probe,
a simulated mount failure exited with status 32 under `set -e` before
`ensure_staging_dir` could fall back to internal storage.

## Delivery plan

### PR 1 — Make recovery safe without the original drive

- Handle a failed mount in restore staging. Keep the existing safeguard that
  stops scheduled backups when a configured USB drive disappears.
- Reuse the remote list, size and fetch helpers with temporary credentials.
  Allow only reads during recovery. Skip the write probe, upload and pruning.
  Keep credentials out of persistent settings, logs and command arguments.
- Budget for the download, installation and extraction on the actual target
  filesystems. Account for shared space. Stop before deployment if the
  archive cannot fit or its size cannot be established.
- Expose the [existing replica password reset](../../scripts/utilities.sh)
  separately from **Disable and delete received archives**. Warn that senders
  need the new password. Verify the received archives survive rotation.
- Offer a printable [recovery sheet](RECOVERY_SHEET.md) at replication setup.
  Record the receiver URL, folder and account. Explain how to keep the replica
  password, archive unlock secret and independent network recovery details
  available offline. Resetting the replica password cannot unlock an archive.

### PR 2 — Prove temporary network access on two machines

First validate the [pinned clients](../../config/versions.json) against the
actual receiver. Try an [ephemeral Tailscale node](https://tailscale.com/docs/features/ephemeral-nodes)
with a separate socket, in-memory state and a
[userspace proxy](https://tailscale.com/docs/concepts/userspace-networking)
used only by the recovery transfer. Publish no services. Leave the system
daemon, DNS settings and permanent identity alone.

Require browser authorization, private name resolution, verified HTTPS on
port 9443 and a successful full download. Test cleanup on completion, cancel,
timeout and reboot. Verify that no temporary access survives. Proceed to the
wizard only once these checks pass.

Test [Tailnet Lock](https://tailscale.com/docs/features/tailnet-lock) with a
surviving signer. If the lost appliance was the only signer, explain the need
for independent network recovery. Also test a fallback using an already
authorized computer to copy the encrypted archive to USB for local restore.

### PR 3 — Add the guided wizard

Scope the new source to a HomeBrain WebDAV replica. Keep USB, SFTP, S3 and
ordinary WebDAV available. Stage the selected full archive before starting
setup, verify the transfer and pass that exact local file to the existing
restore flow. Never substitute a same-named file. Clean up partial downloads
and secrets on failure. Keep mirroring off until the owner opts in.

Offer **Resume as the same device** only if the saved identity is available,
still trusted and the owner confirms the old appliance is permanently offline.
For theft, advise revoking the old device and connecting as new. Explain
when phones need pairing again. Preserve an already signed-in box's identity.

### PR 4 — Run and document the recovery drill

The [isolated results](../DISASTER_RECOVERY.md#verification-and-limits) cover
the transfer and file restore. For the hardware drill, use the
[Playwright walkthrough](../../scripts/e2e/replica_recovery.py) with the
environment variables listed in its docstring. Use a dual-wrapped full test
archive. The default run cancels before installation. Only pass `--install`
on a disposable replacement, and confirm the restored contents separately.

Use a disposable replacement and a separate receiver. Take the original
offline and remove its USB drive. Run the browser flow on x86 and Raspberry Pi.
Record hardware, archive size, elapsed time and results in the recovery guide.

| Exercise | Evidence required |
| --- | --- |
| Restore a representative full archive over the private network | Verify Nextcloud files, a Vaultwarden entry, Home Assistant configuration and household logins. |
| Restore with each supported secret | The original password works on the password path. The phrase path issues a working new password. |
| Try invalid credentials, insufficient space and an interrupted download | The owner can retry without a reset. No partial archive is used. |
| Resume a trusted identity, then separately test a revoked identity | Existing phone addresses work when eligible. Fresh enrollment works when required. |
| Compare the receiver before and after each run | Archive names and checksums match. No uploads, write probes or deletions occur during recovery. |
| Reboot and check the next backup | Temporary access and secrets are gone. Local backups work and replication waits for consent. |
| Repeat existing USB and independent offsite restores | Both paths still work. |

**Release criterion.** A household owner completes the two-machine recovery
from a browser, verifies their data and regains access without putting the
surviving backup at risk.
