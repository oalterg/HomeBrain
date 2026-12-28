# Disaster recovery

Getting your data back when the box is gone — stolen, burned, drowned, or the
disk simply died. This is the procedure the off-site copy exists for.

If the **box still runs** and only the backup drive failed, you do not need this
page: open the dashboard, go to **Backup**, pick an archive marked ☁️ and press
Restore. That path is fully dashboard-driven.

---

## What you need before you start

1. **The off-site details** — type (SFTP / WebDAV / S3), host or URL, username,
   password, and remote folder. Same values you entered when you set the
   off-site copy up.
2. **The master password or the recovery phrase.** New archives (HBK1) open
   with either secret. Type whichever you have.
   - If you enter the **master password**, this box comes back on that
     password — same as before.
   - If you enter the **recovery phrase**, this box gets a **new** master
     password (shown once on the handover screen). The phrase itself stays
     the same.
   - Archives made before backup-unlock still need the master password that
     encrypted them. The recovery phrase cannot open those older files.
3. **Room for the download and restore.** The wizard stages off-site backups
   on internal storage. For an encrypted archive, it estimates four times the
   archive size for download, extraction and restored files, plus 4 GiB for
   installation when these share a disk. Highly compressed data or large
   container images may need more.
4. **For a private replica, independent access to Tailscale.** Keep a second
   signing device or the lock recovery secrets offline if Tailnet Lock is on.
   A signing key inside the archive cannot approve its own download.

While the original still runs, use **Backup & Storage → Off-site Copy →
Download printable recovery instructions**. Check the address, account and
folder on the form first. Store the passwords separately. If the replica
password is missing, the receiving owner can use **Receive Backups → Reset
replica password** and update every sender. **Do not disable the receiver.**
Disabling deletes the received archives. Changing this password cannot
replace the secret that opens your archive.

---

## Procedure

On the replacement's local network, sign in with its factory password and
select **Restore system**. Choose the source.

- **On the backup drive** — plug in the old drive, press **Find my backup
  drive**, select an archive and enter the unlock secret.
- **Another HomeBrain on my private network** — enter the receiving box's
  WebDAV URL, replica password and folder. The URL should look like
  `https://receiver.example.ts.net:9443/remote.php/dav/files/replica`.
  Select **Connect and list backups**, follow the Tailscale sign-in link,
  then return to the wizard. Approve the temporary device if prompted.
  With Tailnet Lock, sign it from a trusted device. This source lists
  encrypted full HomeBrain backups only.
- **Other off-site storage** — select SFTP, WebDAV or S3 and enter the
  connection details. Use this for a server the replacement can reach
  directly.

For either off-site source, select the archive and press **Download backup**.
Keep the wizard open. You can cancel or reconnect after an interruption.
A retry starts a new download. The temporary private connection closes before
you enter the archive secret. Select **Verify backup**, then **Install and
restore**. A failed transfer or verification leaves setup available.

The master password from backup time becomes the restored password if you
used it. With a recovery phrase, save the new master password shown at
handover. The phrase stays the same.

Check your files, Home Assistant and vault, then follow
[Remote access after a restore](#remote-access-after-a-restore). The wizard
does not save off-site credentials or enable replication. Configure off-site
copies again only after checking the restored data and destination.

Walked 2026-08-12 on `homebraintest.local` (RPi4, no backup drive):

- **Wizard restore** — canary survived nuclear reset → Restore system from
  off-site SFTP. The box comes back on the **old** master password.
- **Two-pass** — nuclear reset → wizard as a **new** box → dashboard
  restore from off-site with the old passphrase. Canary restored;
  dashboard login is the **new** master password. All six containers
  healthy.

The fetch staged on the internal disk (`ensure_staging_dir`). Not proven:
a WAN transfer of a multi-tens-of-GB archive.

The two-pass path below still works when the wizard is already past and the
box is up. The new box keeps **its own** master password; you type the old
one only as the archive passphrase.

### Alternative: install first, then restore from the dashboard

#### 1. Install HomeBrain on the new hardware, normally

Provision and complete the setup wizard exactly as you would for a new box.
Let it generate a new master password and write it down.

This feels wrong — you are setting up a box you are about to overwrite — but
the restore needs a running stack to restore *into*. The throwaway Nextcloud
and Home Assistant it creates are replaced wholesale in step 4.

The new box keeps its **own** master password afterwards. It does not inherit
the old one, and you do not need them to match.

#### 2. Give it somewhere to stage the download

Dashboard → **Backup** → **Storage**.

- If you have attached a backup drive, select it as usual.
- If this box has no drive, tick **"No drive — keep backups on the internal
  disk"**. The download needs a writable staging area either way.

#### 3. Point it at your off-site copy

The installed dashboard lists only enabled destinations. Its connection test
writes a probe and scheduled mirroring can upload or prune archives. Only
enable **Backup → Off-site Copy** if you intend to resume replication.
For read-only recovery after setup, use an authorized computer to copy the
archive to a backup drive and restore locally.

#### 4. Restore

Dashboard → **Backup** → pick the ☁️ archive → **Restore**.

- Confirm the warning. It wipes the throwaway data from step 1.
- When prompted for a passphrase, enter **the old box's master password or
  its recovery phrase**.
- The archive downloads first. On a slow connection this takes a long time and
  the dashboard will sit on the restore log — that is normal. If there is not
  enough free space the restore refuses up front rather than filling the disk.

#### 5. Afterwards

- Log in with the **new** box's master password from step 1.
- Nextcloud, Home Assistant, Vaultwarden and the AI agent's workspace come back
  as they were. Issued household passwords come back too: restore re-wraps
  `member_escrow.json` under this box's recovery key, and no wrap file is left
  behind. Vaults someone changed themselves in the Bitwarden app stay theirs.
- Connected accounts (email, extra Home Assistant or Nextcloud logins) survive:
  the archive carries the key those tokens are encrypted with, which is why the
  restore works across two boxes with different master passwords.
- Set up the off-site copy properly now (enable the schedule), and generate a
  fresh recovery phrase under **Settings → Recovery Phrase**.

---

## If the restore refuses

| Message | Meaning |
| --- | --- |
| `Decryption failed — wrong passphrase or corrupt archive` | The secret is not the master password or recovery phrase that can open this archive. Legacy (pre-unlock) archives still need the master password from backup time. |
| `Not enough space to fetch …: needs N MB, M MB free` | The staging area is too small. Attach a drive, or free space, and retry. Nothing was downloaded. |
| `Failed to mount backup drive` | The box expects a drive that is not attached. Either attach it or tick the no-drive option in step 2. |
| `Could not fetch … from the off-site remote` | Credentials, host or folder are wrong, or the remote is unreachable. Use the connection test on the Off-site Copy form. |

---

## Check that your files are actually off-site

Pre-update *system snapshots* stay on the backup drive. They restore settings,
Home Assistant, and the vault — not your Nextcloud files, and not the app
release (code, image pins, deps). Restoring one uses whatever HomeBrain
release is installed now and may repeat that release's migration, so they
are not an app rollback. They are not copied off-site. On the Backup page,
the ☁️ entries are what you would be restoring from after losing the box;
they should say "Full System". Leftover system snapshots from older versions
are removed on the next off-site copy once a full archive is present locally.

The usual cause of a remote that only held snapshots was a too-old rclone:
versions before 1.64 cannot split a large upload into chunks, so a
multi-gigabyte archive is sent as a single request and the receiving server
rejects it with *413 Request Entity Too Large*, while the small snapshots went
through. HomeBrain now installs a current rclone before every off-site copy.
If your remote is missing full archives from before that fix, they upload on
the next copy — allow plenty of time, since a full archive can take many hours.

An upload interrupted by a restart is picked up again within the hour, and
after a reboot, by the off-site resume timer. Archives already at the remote are
skipped, so only the one that was in flight repeats.

## Remote access after a restore

Encrypted backups now carry the box's Tailscale device and signing keys. Restore
stages that identity without connecting it: two live boxes using the same key
would keep disconnecting each other.

After restoring, open **Connectivity → Remote access** on the home network:

- If the original was stolen or you cannot trust it, revoke its access in
  Tailscale, choose **Connect as a new device** and pair phones again.
- If the old box is still trusted and permanently offline, choose **Resume as the
  same device**. This restores its network identity and publication settings,
  then reapplies the app addresses. Existing phone addresses remain valid if
  the device is still registered in your tailnet.
- If the old box will keep running, choose **Connect as a new device** and
  sign in. Turning remote access on discards the staged identity. Pair phones
  to the new addresses, and save a new phone setup sheet.
- A box already signed in keeps its own identity when data is restored.

An expired or removed device may need signing in again. The recovered signing
key can resume its role only while it remains trusted by your network. Keep
the two lock disablement secrets offline even when you have a backup. Tailnet
Lock's cached log is fetched again from the control plane on replacement
hardware; the backup carries the identity, not an offline coordination service.

Older backups and unencrypted archives do not carry the identity. Connect as a
new device. If the lost box was your only signing device, use a saved secret
on a remaining device: `tailscale lock disable <secret>`. Connect the replacement
and turn the lock on again. Without another signing device or a disablement
secret, a locked network cannot admit the replacement.

## Verification and limits

On 2026-12-23 the [browser drill](../scripts/e2e/replica_recovery.py) ran
in Chromium against an isolated Debian ARM64 VM. Two Tailscale peers used
a test Headscale control server and an HTTPS WebDAV receiver on port 9443.
Both the master password and recovery phrase reached handover. The lab used
a stand-in deployment and ran the real restore script through Nextcloud file
copy and identity staging. Receiver logs showed only reads. Wrong credentials,
insufficient space, a truncated archive, cancellation and a broken connection
all left the wizard available. A forced VM power-off during a 96 MiB transfer
left a partial file. On the next attempt the wizard reclaimed the space,
preserved a local file with the same archive name and recovered the remote
canary from a 3 MiB encrypted archive.

On 2026-12-28 the whole recovery ran on a Raspberry Pi 4, with Chromium on
another computer and a Nextcloud receiver on a second machine, joined by a test
Headscale server. A v2026.12.13.2 box with a household member made an 848 MB
archive, then went through a factory reset. A new install recovered it with only
the recovery phrase. Files, Home Assistant, both vaults and all logins were back
12 minutes after **Install and restore**, the box took its old network identity
again, and after a reboot it made its own local backup. The receiver saw only
reads. A wrong password, a cancelled download, a closed browser, a full disk and
a power cut at 12 % each left the wizard usable. If the browser goes silent, the
wizard is free again after about 3 minutes.

The same archive was then restored on the wiped box from its USB drive with the
master password, in the same time. The other archives on the drive were not
touched, and it was mounted again after a reboot. With the second box paused for
a minute, the page said so and the download went on by itself afterwards.

**The page has to stay open for the whole download**, with the computer awake.
A download that breaks off starts again from the beginning.

The [hardware checklist](plans/DISASTER_RECOVERY.md#pr-4--run-and-document-the-recovery-drill)
still needs a run over Tailscale's own service, phone reconnection, Tailnet
Lock and a representative WAN transfer.

A full-system archive can be tens of gigabytes. The fetch refuses up front
if the staging disk is too small. If the wizard stages on the internal disk
it now records `BACKUP_INTERNAL=true` so the next backup does not look for
a drive that is not there.

Verified 2026-08-12: wizard restore, no backup drive, SFTP off-site (same
host), canary restored. Verified 2026-07-24: fetch from a live WebDAV
remote onto a box with a different master password, including the
cross-instance key import, up to the point of unpacking into the stack.
