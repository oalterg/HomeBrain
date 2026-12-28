"""A first-boot browser connection owns one read-only off-site transfer."""
from contextlib import ExitStack, contextmanager, nullcontext
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import tempfile
import time

import backup_crypto
import names
import recovery


class RestoreError(Exception):
    pass


def send(ws, **data):
    ws.send(json.dumps(data))


def receive(ws, timeout=600):
    message = ws.receive(timeout=timeout)
    if not message:
        raise RestoreError("Recovery session expired. Connect again.")
    data = json.loads(message)
    if not isinstance(data, dict) or not all(isinstance(v, str) for v in data.values()):
        raise RestoreError("Invalid recovery request.")
    return data


@contextmanager
def process(args, **kwargs):
    # The browser can leave mid-transfer. Stop the entire utility process
    # group (including rclone) before deleting the private staging directory.
    proc = subprocess.Popen(args, start_new_session=True, stderr=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, **kwargs)
    try:
        yield proc
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGTERM)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()


def utility(script, action, *args, env=None, timeout=300):
    result = subprocess.run(["bash", script, action, *args], env=env,
                            capture_output=True, timeout=timeout)
    if result.returncode:
        if action == "recovery_list":
            raise RestoreError("Could not list backups. Check access, address, folder and credentials.")
        raise RestoreError("Could not prepare the recovery software. Check internet access and retry.")
    return result.stdout


@contextmanager
def private_network(ws, script, stage):
    # State and login links live only for this WebSocket. The normal daemon
    # must stay signed out for restore.sh to stage the original identity.
    # /run can be noexec. Put only binaries in the install tree and use the
    # same session name so a retry after power loss can reclaim both paths.
    with ExitStack() as cleanup:
        state = cleanup.enter_context(tempfile.TemporaryDirectory(dir="/run", prefix="hb-restore-"))
        root = Path(script).parent.parent / stage.name
        root.mkdir(mode=0o700)
        cleanup.callback(shutil.rmtree, root)
        utility(script, "recovery_client", str(root))
        sock = Path(state) / "ts.sock"
        cli = [root / "tailscale", f"--socket={sock}"]
        args = ["setpriv", "--pdeathsig=TERM", root / "tailscaled", "--state=mem:",
                f"--statedir={state}", f"--socket={sock}", "--tun=userspace-networking",
                "--no-logs-no-support", "--outbound-http-proxy-listen=127.0.0.1:0"]
        # Let the daemon bind its own free port. Read the pinned client's
        # startup message from an anonymous file, never the setup log.
        with tempfile.TemporaryFile(dir=state) as log, subprocess.Popen(
                args, stderr=log, stdout=subprocess.DEVNULL) as daemon:
            try:
                for _ in range(100):
                    proxy = re.search(rb"HTTP proxy listening on (127\.0\.0\.1:\d+)\n",
                                      os.pread(log.fileno(), 65536, 0))
                    if proxy and sock.exists():
                        break
                    if daemon.poll() is not None:
                        raise RestoreError("Temporary private network failed to start.")
                    time.sleep(.1)
                else:
                    raise RestoreError("Temporary private network did not start in time.")
                subprocess.run([*cli, "up", "--hostname=homebrain-recovery", "--shields-up",
                                "--accept-dns=false", "--timeout=2s", "--json"],
                               capture_output=True, timeout=15)
                for _ in range(300):
                    info = json.loads(subprocess.check_output(
                        [*cli, "status", "--json"], stderr=subprocess.DEVNULL, timeout=10))
                    message = "Waiting for Tailscale sign-in and device approval."
                    if info.get("BackendState") == "Running":
                        lock = json.loads(subprocess.check_output(
                            [*cli, "lock", "status", "--json"], stderr=subprocess.DEVNULL, timeout=10))
                        if not lock.get("Enabled") or lock.get("NodeKeySigned"):
                            yield "http://" + proxy[1].decode()
                            return
                        name = (info.get("Self") or {}).get("HostName") or "homebrain-recovery"
                        message = f"Tailnet Lock is on. Approve {name} from a trusted signing device."
                    send(ws, auth=info.get("AuthURL") or "", message=message)
                    if ws.receive(timeout=2) is not None:
                        raise RestoreError("Finish private network sign-in first.")
                raise RestoreError("Private network approval timed out. Connect again.")
            finally:
                daemon.terminate()
                try:
                    daemon.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    daemon.kill()


def remote_config(data, proxy):
    host = data.get("host", "").strip()
    kind = data.get("type")
    user = data.get("user", "")
    if proxy:
        kind, user = "webdav", "replica"
        port = names.NAMES["nextcloud"]["port"]
        if not re.fullmatch(rf"https://[a-z0-9-]+\.[a-z0-9-]+\.ts\.net:{port}/remote\.php/dav/files/replica/?", host):
            raise RestoreError(f"Enter the private HTTPS WebDAV URL from Receive Backups, including port {port}.")
    if not host or kind not in ("webdav", "sftp", "s3"):
        raise RestoreError("Enter the off-site type and address.")
    env = dict(os.environ, OFFSITE_TYPE=kind, OFFSITE_HOST=host, OFFSITE_USER=user,
               OFFSITE_PASS=data.get("pass", ""), OFFSITE_PATH=data.get("path", "").strip(),
               RCLONE_CONFIG=os.devnull, RCLONE_RETRIES="1", RCLONE_MULTI_THREAD_STREAMS="0",
               RCLONE_LOCAL_NO_PREALLOCATE="true")
    if proxy:
        env.update(https_proxy=proxy, HTTPS_PROXY=proxy, NO_PROXY="", no_proxy="")
    return env


def check_space(stage, size, encrypted):
    # Match restore.sh's encrypted extraction estimate. Reserve another copy
    # for the restored data and room on the system disk for deployment.
    home = Path(os.environ.get("HOMEBRAIN_HOME", "/home/homebrain"))
    needs = {}
    for location, amount in [(stage, size), (home, size * (3 if encrypted else 5)),
                             (Path("/var/lib/docker"), 4 * 1024**3)]:
        while not location.exists():
            location = location.parent
        dev = location.stat().st_dev
        previous, _ = needs.get(dev, (0, location))
        needs[dev] = previous + amount, location
    for required, location in needs.values():
        if required > shutil.disk_usage(location).free:
            raise RestoreError(f"Insufficient space for recovery. Allow {required / 1024**3:.1f} GiB free on the disk containing {location}.")


def download(ws, script, stage, proxy):
    send(ws, connected=True)
    env = remote_config(receive(ws), proxy)
    entries = json.loads(utility(script, "recovery_list", env=env, timeout=90))
    archives = {}
    # Private replicas encode the backup time in the name. A later re-upload
    # can make an older archive look newer by modification time.
    order = "Name" if proxy else "ModTime"
    for entry in sorted(entries, key=lambda e: e.get(order, ""), reverse=True):
        name = entry["Name"]
        if not re.fullmatch(r"(?:homebrain|nextcloud)_backup[\w.-]*\.tar\.gz(?:\.gpg)?", name):
            continue
        if proxy and not re.fullmatch(r"homebrain_backup_\d{4}-\d\d-\d\d_\d\d-\d\d-\d\d\.tar\.gz\.gpg", name):
            continue
        size = entry.get("Size") or 0
        if isinstance(size, int) and size > 0:
            archives[name] = size
    if not archives:
        raise RestoreError("No complete backups with a known size found. Check the folder and full backup history.")
    send(ws, archives=[dict(name=n, size=f"{archives[n] / 1024**2:.2f} MB",
                            type="Data only" if "_data_only_" in n else
                            "System snapshot" if "_system_" in n else "Full system")
                       for n in archives])
    choice = receive(ws)
    name = choice.get("archive")
    if name not in archives:
        raise RestoreError("Choose a backup from this connection.")
    size = archives[name]
    check_space(stage, size, name.endswith(".gpg"))
    archive = stage / name
    # A remote file might grow between listing and selection. Cap the transfer
    # even if a different object now has the selected name.
    env["RCLONE_MAX_TRANSFER"] = f"{size + 1}B"
    done, moved = 0, time.monotonic()
    with process(["bash", script, "recovery_fetch", name, str(stage)], env=env) as transfer:
        while transfer.poll() is None:
            try:
                now = sum(p.stat().st_size for p in stage.iterdir())
            except FileNotFoundError:  # rclone renamed the completed partial file.
                continue
            if now != done:
                done, moved = now, time.monotonic()
            # rclone keeps trying for a long time when the other side goes quiet.
            send(ws, progress=min(99, done * 100 // size), stalled=time.monotonic() - moved > 60)
            if ws.receive(timeout=1) is not None:
                raise RestoreError("Transfer interrupted.")
        if transfer.returncode or not archive.is_file() or archive.stat().st_size != size:
            raise RestoreError("Incomplete download. Reconnect and retry.")
    return archive


def verify(ws, archive):
    # Check the whole stream before provisioning, including GPG integrity.
    # A bad unlock can be retried without downloading the archive again.
    while True:
        send(ws, unlock=True)
        # A download can take hours. Never discard it because nobody was there
        # to type the secret; closing the page still ends the session.
        secret = receive(ws, timeout=None).get("secret", "").strip()
        phrase = recovery.looks_like_recovery_phrase(secret)
        if not phrase and not recovery.is_valid_new_password(secret):
            send(ws, retry="Enter the master password or recovery phrase.")
            continue
        key = None
        offset = 0
        if archive.name.endswith(".gpg"):
            header, offset = backup_crypto.read_header(archive)
            if header:
                dek = backup_crypto.unwrap_dek(header, secret)
                if dek is None:
                    send(ws, retry="That secret could not open this archive. Try again.")
                    continue
                key = backup_crypto.dek_to_passphrase(dek)
            elif phrase:
                send(ws, retry="This older backup needs its original master password.")
                continue
            else:
                key = secret
        send(ws, message="Checking archive integrity before installation…")
        with archive.open("rb") as source, tempfile.TemporaryFile(dir="/run") as password:
            source.seek(offset)
            args = ["gzip", "-t"]
            if key:
                password.write((key + "\n").encode())
                password.seek(0)
                args = ["gpg", "--batch", "--pinentry-mode", "loopback", "--no-symkey-cache",
                        "--passphrase-fd", str(password.fileno()), "--decrypt"]
            with process(args, stdin=source, pass_fds=(password.fileno(),)) as check:
                while check.poll() is None:
                    if ws.receive(timeout=1) is not None:
                        raise RestoreError("Verification interrupted.")
                if check.returncode:
                    raise RestoreError("Archive verification failed. Check the original password and backup.")
        return secret


def fetch(ws, script, stage):
    source = receive(ws).get("source")
    if source not in ("replica", "offsite"):
        raise RestoreError("Choose a recovery source.")
    private = source == "replica"
    utility(script, "ensure_rclone")
    with private_network(ws, script, stage) if private else nullcontext(None) as proxy:
        archive = download(ws, script, stage, proxy)
    return archive, verify(ws, archive)
