from __future__ import annotations

import ctypes
import contextlib
import os
import re
import struct
import sys
import time
import base64
import shutil
import secrets
import string
import subprocess
import threading
import json
import hashlib
import hmac
import logging
import shlex
import tempfile
import platform
import requests
import fcntl
from pathlib import Path
from functools import wraps
from datetime import datetime, timedelta
from flask import Flask, render_template, jsonify, redirect, request, Response, session, abort, send_file, stream_with_context, g
import migration
import restore_download
import backup_crypto
import selftest
import integrations
import recovery
import activation
import household
import household_agents
import locks
import picture
import media_jobs
import vault_account
import vault_admin
import owner_vault
import member_escrow
import mesh
import names
import nighttime
import browser_view
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from flask_sock import Sock

app = Flask(__name__)


@app.before_request
def protect_power_transition():
    # self/settings calls another route, which takes the guard itself.
    if (request.method in ("GET", "HEAD", "OPTIONS") or "/nighttime" in request.path
            or request.path == "/api/integrations/self/settings"):
        return
    guard = nighttime.operation()
    try:
        guard.__enter__()
    except nighttime.NighttimeError as e:
        return jsonify({"error": str(e)}), 409
    g.power_guard = guard


@app.teardown_request
def release_power_transition(_error):
    guard = g.pop("power_guard", None)
    if guard:
        guard.__exit__(None, None, None)

# --- Platform Record ---
# Which hardware this is gets decided in exactly one place: detect_platform() in
# common.sh, which writes /opt/homebrain/.platform.json (refreshed at boot by the
# manager unit). Reading it here rather than re-probing is what keeps bash and
# Python from disagreeing about what counts as a GPU — they used to, and bash
# was the one that was wrong on anything that was not x86_64 + AMD.
_PLATFORM_RECORD: dict | None = None

def get_platform() -> dict:
    """The platform record: arch, gpu_driver, gpu_backend, gpu_memory, has_gpu.

    Falls back to asking common.sh directly if the file has not been written yet
    (fresh checkout, manager started before the first provision), then to a
    no-GPU record. Cached for the process lifetime — hardware does not change
    under a running manager.
    """
    global _PLATFORM_RECORD
    if _PLATFORM_RECORD is not None:
        return _PLATFORM_RECORD

    record = None
    try:
        with open(f"{HOMEBRAIN_ROOT}/.platform.json") as f:
            record = json.load(f)
    except (OSError, ValueError):
        try:
            out = subprocess.run(
                ["/bin/bash", "-c",
                 f"source {HOMEBRAIN_ROOT}/scripts/common.sh >/dev/null 2>&1 && emit_platform_json -"],
                capture_output=True, text=True, timeout=15,
            ).stdout
            record = json.loads(out)
        except (OSError, ValueError, subprocess.SubprocessError):
            record = None

    if not isinstance(record, dict) or "has_gpu" not in record:
        record = {"arch": platform.machine(), "gpu_driver": "none",
                  "gpu_backend": "none", "gpu_memory": "none",
                  "platform_tag": f"{platform.machine()}-none", "has_gpu": False}
    _PLATFORM_RECORD = record
    return record

def has_gpu() -> bool:
    """Whether an AI-capable compute GPU is available.

    An explicit HAS_GPU in the environment still wins, so an operator can force
    the answer; otherwise it comes from the platform record.
    """
    val = os.environ.get("HAS_GPU", "").lower()
    if val in ("true", "1", "yes"):
        return True
    if val in ("false", "0", "no"):
        return False
    return bool(get_platform().get("has_gpu"))

# Cache for delta-based GPU compute utilisation (avoids relying on gpu_busy_percent,
# which reports spurious 92-100 % on GFX12/RDNA4/Navi44 hardware regardless of load).
_gpu_fdinfo_cache: dict = {"ts": 0.0, "ns": 0, "util_pct": 0}

def _amdgpu_compute_util() -> int:
    """Return GPU compute utilisation % derived from drm-engine-compute delta (fdinfo).

    On GFX12/RDNA4 (e.g. RX 9060 XT / Navi44) the sysfs gpu_busy_percent attribute is
    stuck at ~92-100 % regardless of actual shader load.  Instead we read the cumulative
    drm-engine-compute nanoseconds from /proc/*/fdinfo for every amdgpu client, deduplicate
    by drm-client-id, and compare with the previous sample to derive a true utilisation %.
    Returns 0 on the first call (no prior baseline), then accurate deltas thereafter.
    """
    import glob as _glob
    global _gpu_fdinfo_cache
    seen: set = set()
    total_ns: int = 0
    for fdinfo_dir in _glob.glob("/proc/[0-9]*/fdinfo"):
        try:
            for fd_path in _glob.glob(f"{fdinfo_dir}/*"):
                try:
                    data = open(fd_path).read()
                    if "amdgpu" not in data:
                        continue
                    client_id = compute_ns = None
                    for line in data.splitlines():
                        if line.startswith("drm-client-id:"):
                            client_id = line.split(":", 1)[1].strip()
                        elif line.startswith("drm-engine-compute:"):
                            compute_ns = int(line.split(":", 1)[1].strip().split()[0])
                    if client_id and compute_ns is not None and client_id not in seen:
                        seen.add(client_id)
                        total_ns += compute_ns
                except Exception:
                    pass
        except Exception:
            pass
    now = time.monotonic()
    prev_ts = _gpu_fdinfo_cache["ts"]
    prev_ns = _gpu_fdinfo_cache["ns"]
    if prev_ts > 0:
        dt = now - prev_ts
        dns = total_ns - prev_ns
        if dt > 0 and dns >= 0:
            _gpu_fdinfo_cache["util_pct"] = min(100, round(dns / (dt * 1e9) * 100))
    _gpu_fdinfo_cache["ts"] = now
    _gpu_fdinfo_cache["ns"] = total_ns
    return _gpu_fdinfo_cache["util_pct"]

def get_gpu_stats() -> dict:
    """GPU utilisation, memory and temperature, read the way this driver exposes them.

    The JSON keys are shared across drivers, so the dashboard has no per-card
    branch. An RX 9060 XT and an Arc Pro B60 publish the same object; which
    reader runs comes only from the platform record. `memory_label` is the
    wording, because on a unified-memory part "VRAM" is the wrong noun.
    """
    driver = get_platform().get("gpu_driver", "none")
    if driver == "amdgpu":
        return _gpu_stats_amdgpu()
    if driver == "nvidia":
        return _gpu_stats_nvidia()
    if driver in ("xe", "i915"):
        return _gpu_stats_intel()
    return {"available": False}

def _gpu_stats_amdgpu() -> dict:
    """Read GPU stats from sysfs — AMD amdgpu driver (no rocm-smi dependency)."""
    import glob as _glob
    import re as _re
    result = {"available": False}
    try:
        # /sys/class/drm/card* also matches connector subdirs like card0-HDMI-A-1
        # which expose a `device` symlink but lack the amdgpu mem_info_* attrs.
        # Match only top-level card nodes (cardN) and pick the first one that
        # actually exposes VRAM info.
        card_re = _re.compile(r"/sys/class/drm/card\d+/device$")
        bases = [b for b in _glob.glob("/sys/class/drm/card*/device") if card_re.match(b)]
        base = next((b for b in bases if os.path.exists(f"{b}/mem_info_vram_total")), None)
        if not base:
            return result
        result["util_percent"] = _amdgpu_compute_util()
        vram_used = int(open(f"{base}/mem_info_vram_used").read().strip())
        vram_total = int(open(f"{base}/mem_info_vram_total").read().strip())
        result["vram_used_gb"] = round(vram_used / (1024**3), 1)
        result["vram_total_gb"] = round(vram_total / (1024**3), 1)
        result["vram_percent"] = round(vram_used / vram_total * 100) if vram_total else 0
        result["memory_label"] = "VRAM"
        temp_paths = _glob.glob(f"{base}/hwmon/hwmon*/temp1_input")
        if temp_paths:
            result["temp_c"] = round(int(open(temp_paths[0]).read().strip()) / 1000, 1)
        result["available"] = True
    except Exception:
        pass
    return result

def _gpu_stats_nvidia() -> dict:
    """Read GPU stats from nvidia-smi — one call, no NVML binding to install."""
    result = {"available": False}
    try:
        out = subprocess.run(
            ["nvidia-smi",
             "--query-gpu=utilization.gpu,memory.used,memory.total,temperature.gpu",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=5,
        )
        if out.returncode != 0 or not out.stdout.strip():
            return result
        util, used_mib, total_mib, temp = (
            f.strip() for f in out.stdout.strip().splitlines()[0].split(",")
        )
        used_gb, total_gb = int(used_mib) / 1024, int(total_mib) / 1024
        result["util_percent"] = int(util)
        result["vram_used_gb"] = round(used_gb, 1)
        result["vram_total_gb"] = round(total_gb, 1)
        result["vram_percent"] = round(used_gb / total_gb * 100) if total_gb else 0
        # On Grace-class parts this pool is shared with the CPU, so calling it
        # VRAM would misrepresent both what it is and what is competing for it.
        result["memory_label"] = (
            "GPU memory" if get_platform().get("gpu_memory") == "unified" else "VRAM"
        )
        if temp.isdigit():
            result["temp_c"] = float(temp)
        result["available"] = True
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return result

# xe publishes neither mem_info_vram_* nor a usable size in the PCI BAR.
# The BAR is the resized window (32 GB on an Arc Pro B60), not the 24 GB of
# VRAM. Used and total come from DRM_XE_DEVICE_QUERY memory regions.
_XE_CLASS_VRAM = 1
_XE_QUERY_MEM_REGIONS = 1
_XE_REGION = struct.Struct("=HHIQQQQ6Q")  # drm_xe_mem_region, 88 bytes
_xe_util_cache: dict = {"ts": 0.0, "busy": {}, "total": {}, "pct": 0}
_xe_ioctl = None


class _XeDeviceQuery(ctypes.Structure):
    """drm_xe_device_query. Size is part of the ioctl number, so it stays here."""
    _fields_ = [
        ("extensions", ctypes.c_uint64),
        ("query", ctypes.c_uint32),
        ("size", ctypes.c_uint32),
        ("data", ctypes.c_uint64),
        ("reserved", ctypes.c_uint64 * 2),
    ]


# DRM_IOWR('d', DRM_COMMAND_BASE + DRM_XE_DEVICE_QUERY, struct drm_xe_device_query)
_XE_DEVICE_QUERY = (
    (3 << 30) | (ctypes.sizeof(_XeDeviceQuery) << 16) | (ord("d") << 8) | 0x40
)

def _intel_drm_devices() -> list:
    """(driver, PCI sysfs dir, render node) for xe and i915 render nodes."""
    import glob as _glob
    found = []
    for node in sorted(_glob.glob("/sys/class/drm/renderD*")):
        name = os.path.basename(node)
        try:
            device = os.path.realpath(os.path.join(node, "device"))
            driver = os.path.basename(os.path.realpath(os.path.join(device, "driver")))
        except OSError:
            continue
        if driver in ("xe", "i915"):
            found.append((driver, device, f"/dev/dri/{name}"))
    return found

def _xe_vram_totals(blob: bytes):
    """(used, total) bytes across VRAM-class regions, or None.

    drm_xe_query_mem_regions is a u32 count, a u32 pad, then 88-byte regions.
    System memory is a different class and is not VRAM.
    """
    if len(blob) < 8:
        return None
    num = struct.unpack_from("=I", blob, 0)[0]
    if not 0 < num <= 16:
        return None
    used = total = 0
    found = False
    off = 8
    stride = _XE_REGION.size
    for _ in range(num):
        if off + stride > len(blob):
            return None
        mem_class, _inst, _page, total_size, used_size = _XE_REGION.unpack_from(blob, off)[:5]
        off += stride
        if mem_class != _XE_CLASS_VRAM or total_size <= 0:
            continue
        found = True
        used += used_size
        total += total_size
    return (used, total) if found else None

def _linux_ioctl(fd, request, arg):
    """ioctl via a private libc handle.

    Setting argtypes on CDLL(None).ioctl would change the prototype seen by
    the rest of the process. libc.so.6 is a separate handle.
    """
    global _xe_ioctl
    if _xe_ioctl is None:
        libc = ctypes.CDLL("libc.so.6", use_errno=True)
        libc.ioctl.argtypes = [ctypes.c_int, ctypes.c_ulong, ctypes.c_void_p]
        libc.ioctl.restype = ctypes.c_int
        _xe_ioctl = libc.ioctl
    ctypes.set_errno(0)
    rc = _xe_ioctl(fd, ctypes.c_ulong(request & 0xFFFFFFFF), arg)
    if rc < 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))

def _xe_query_vram(node: str):
    """(used, total) VRAM bytes from DRM_XE_DEVICE_QUERY, or None.

    `used` stays zero unless the caller is root or has CAP_PERFMON. The
    manager unit runs as root, which is what makes the figure real.
    """
    try:
        fd = os.open(node, os.O_RDONLY | getattr(os, "O_CLOEXEC", 0))
    except OSError:
        return None
    try:
        query = _XeDeviceQuery(query=_XE_QUERY_MEM_REGIONS)
        _linux_ioctl(fd, _XE_DEVICE_QUERY, ctypes.byref(query))
        if query.size <= 0 or query.size > 1_000_000:
            return None
        buf = ctypes.create_string_buffer(query.size)
        query.data = ctypes.addressof(buf)
        _linux_ioctl(fd, _XE_DEVICE_QUERY, ctypes.byref(query))
        return _xe_vram_totals(buf.raw[:query.size])
    except OSError:
        return None
    finally:
        os.close(fd)

def _xe_util_percent(pdev: str) -> int:
    """Busy fraction of the render and compute engines, from xe fdinfo.

    drm-total-cycles is the GT timestamp; drm-engine-capacity is how many
    instances share that class. The first sample has no baseline and reports
    the previous value (0 until a second poll).
    """
    import glob as _glob
    seen: set = set()
    busy = {"rcs": 0, "ccs": 0}
    total: dict = {}
    cap: dict = {}
    for fd_path in _glob.glob("/proc/[0-9]*/fdinfo/*"):
        try:
            with open(fd_path) as fh:
                text = fh.read()
            if "drm-driver:" not in text:
                continue
            fields = {}
            for line in text.splitlines():
                if ":" not in line:
                    continue
                key, val = line.split(":", 1)
                fields[key.strip()] = val.strip()
            if fields.get("drm-driver") != "xe" or fields.get("drm-pdev") != pdev:
                continue
            client = fields.get("drm-client-id")
            if not client or client in seen:
                continue
            seen.add(client)
            for eng in ("rcs", "ccs"):
                cycles = fields.get(f"drm-cycles-{eng}")
                elapsed = fields.get(f"drm-total-cycles-{eng}")
                if not cycles or not elapsed:
                    continue
                busy[eng] += int(cycles.split()[0])
                total[eng] = max(total.get(eng, 0), int(elapsed.split()[0]))
                raw_cap = fields.get(f"drm-engine-capacity-{eng}")
                if raw_cap:
                    cap[eng] = max(cap.get(eng, 1), int(raw_cap.split()[0]) or 1)
        except (OSError, ValueError):
            continue
    now = time.monotonic()
    prev_ts = _xe_util_cache["ts"]
    pct = _xe_util_cache["pct"]
    if prev_ts > 0:
        ratios = []
        for eng, b in busy.items():
            prev_total = _xe_util_cache["total"].get(eng)
            if eng not in total or prev_total is None:
                continue
            dtot = total[eng] - prev_total
            dbusy = b - _xe_util_cache["busy"].get(eng, 0)
            if dtot <= 0 or dbusy < 0:
                continue
            ratios.append(dbusy / dtot / cap.get(eng, 1))
        pct = min(100, round(max(ratios) * 100)) if ratios else 0
    _xe_util_cache["ts"] = now
    _xe_util_cache["busy"] = busy
    _xe_util_cache["total"] = total
    _xe_util_cache["pct"] = pct
    return pct

def _intel_pkg_temp(device: str):
    """Package temperature in °C. Any other hwmon temp is a fallback, so a
    missing 'pkg' label does not leave the dashboard shimmering."""
    import glob as _glob
    fallback = None
    for label_path in _glob.glob(f"{device}/hwmon/hwmon*/temp*_label"):
        try:
            label = open(label_path).read().strip()
            raw = int(open(label_path.replace("_label", "_input")).read().strip())
        except (OSError, ValueError):
            continue
        temp = round(raw / 1000, 1)
        if label == "pkg":
            return temp
        if fallback is None:
            fallback = temp
    return fallback

def _gpu_stats_intel() -> dict:
    """Temperature, engine utilisation and VRAM for xe. i915 is temperature only.

    Same keys as the amdgpu reader when the card has discrete VRAM. The
    memory-region query is that counter; a missing query leaves the meter unset
    rather than inventing a total from the PCI BAR.
    """
    result = {"available": False}
    try:
        devices = _intel_drm_devices()
        if not devices:
            return result
        xe_devs = [device for driver, device, _node in devices if driver == "xe"]
        chosen = xe_devs[0] if xe_devs else devices[0][1]
        best = None
        for driver, device, node in devices:
            if driver != "xe":
                continue
            totals = _xe_query_vram(node)
            if totals and (best is None or totals[1] > best[1]):
                best = totals
                chosen = device
        if best:
            used, total = best
            result["vram_used_gb"] = round(used / (1024 ** 3), 1)
            result["vram_total_gb"] = round(total / (1024 ** 3), 1)
            result["vram_percent"] = round(used / total * 100) if total else 0
            try:
                result["util_percent"] = _xe_util_percent(os.path.basename(chosen))
            except (OSError, ValueError):
                pass
        temp = _intel_pkg_temp(chosen)
        if temp is not None:
            result["temp_c"] = temp
        result["memory_label"] = (
            "VRAM" if get_platform().get("gpu_memory") == "discrete" else "GPU memory"
        )
        result["available"] = True
    except (OSError, ValueError):
        pass
    return result

def get_cpu_temp() -> float | None:
    """CPU temperature in °C.  Checks hwmon first (k10temp on AMD, coretemp
    on Intel), then falls back to thermal_zone (RPi / ARM)."""
    import glob as _glob
    for hwmon in _glob.glob("/sys/class/hwmon/hwmon*/"):
        try:
            name = open(f"{hwmon}name").read().strip()
        except OSError:
            continue
        if name in ("k10temp", "coretemp", "cpu_thermal"):
            try:
                return round(int(open(f"{hwmon}temp1_input").read().strip()) / 1000, 1)
            except (OSError, ValueError):
                continue
    try:
        return round(int(open("/sys/class/thermal/thermal_zone0/temp").read().strip()) / 1000, 1)
    except (OSError, ValueError):
        return None


def get_models():
    """Load flat model list from platform_models.json."""
    models_path = os.path.join(INSTALL_DIR, 'config', 'platform_models.json')
    with open(models_path) as f:
        data = json.load(f)
    return data.get("models", []), data.get("default", "")


def model_offered_here(model, plat=None):
    """Whether this box's pinned llama.cpp build can load a catalog entry.

    An entry with a "platforms" list (platform tags, or tag-driver keys like
    x86_64-sycl-xe, as the profiles use) is offered only there. Without the
    gate an owner could pick, say, Qwen4 on a Vulkan box whose release binary
    cannot load the architecture, and llama-server would crash-loop into its
    start limit with the agent down until the next switch.
    """
    allowed = model.get("platforms")
    if not allowed:
        return True
    plat = plat or get_platform()
    tag = plat.get("platform_tag") or ""
    return tag in allowed or f"{tag}-{plat.get('gpu_driver') or 'none'}" in allowed

# --- Configuration & Constants ---
# Boot config path detection (filesystem-based)
FACTORY_CONFIG = "/boot/firmware/factory_config.txt" if os.path.isdir("/boot/firmware") else "/opt/homebrain/factory_config.txt"
HOMEBRAIN_ROOT = os.environ.get("INSTALL_DIR", "/opt/homebrain")
INSTALL_DIR = HOMEBRAIN_ROOT # Alias for backward compatibility if needed
SETUP_STARTED_MARKER = f"{INSTALL_DIR}/.setup_started"
# Present only while a wizard-driven off-site restore is running. The install
# and the restore stream into one log, and the page has to know which "Ready
# for Handover" line means it is safe to show the owner their credentials.
RESTORING_MARKER = f"{INSTALL_DIR}/.restoring"
# Written by `utilities.sh finish_restore` when the chained restore exited
# non-zero. Outlives the task status, which run_background_task resets to idle
# ten seconds after the task ends — so a refresh a minute later still learns
# that the files did not come back.
RESTORE_FAILED_MARKER = f"{INSTALL_DIR}/.restore_failed"
REGISTRATION_MARKER = f"{INSTALL_DIR}/.registration_complete"
ENV_FILE = f"{INSTALL_DIR}/.env"
ENV_TEMPLATE = f"{INSTALL_DIR}/config/.env.template"
COMPOSE_FILE = f"{INSTALL_DIR}/docker-compose.yml"
OVERRIDE_FILE = f"{INSTALL_DIR}/docker-compose.override.yml"
LOG_DIR = "/var/log/homebrain"
BACKUP_DIR = "/mnt/backup"
# The no-drive location (BACKUP_INTERNAL=true). Named so restore can still
# find archives here after a factory reset regenerates .env.
INTERNAL_BACKUP_DIR = "/var/backups/homebrain"
BACKUP_CRON_FILE = "/etc/cron.d/homebrain-backup"
BACKUP_TIMER_FILE = "/etc/systemd/system/homebrain-backup.timer"
LEGACY_BACKUP_CRON_FILE = "/etc/cron.d/nextcloud-backup"
PROVISION_SCRIPT = f"{INSTALL_DIR}/scripts/provision.sh"
VERSION_FILE = f"{INSTALL_DIR}/version.json"
REPO_API_URL = "https://api.github.com/repos/oalterg/HomeBrain"
SCRIPT_UPDATE = f"{INSTALL_DIR}/scripts/update.sh"
SCRIPT_UPDATE_DEPS = f"{INSTALL_DIR}/scripts/update-deps.sh"
VERSIONS_FILE = f"{INSTALL_DIR}/config/versions.json"
SCRIPT_BACKUP = f"{INSTALL_DIR}/scripts/backup.sh"
SCRIPT_RESTORE = f"{INSTALL_DIR}/scripts/restore.sh"
SCRIPT_DEPLOY = f"{INSTALL_DIR}/scripts/deploy.sh"
SCRIPT_REDEPLOY = f"{INSTALL_DIR}/scripts/redeploy_remote_access.sh"
SCRIPT_UTILITIES = f"{INSTALL_DIR}/scripts/utilities.sh"
SCRIPT_NUCLEAR   = f"{INSTALL_DIR}/scripts/nuclear_reset.sh"
SCRIPT_ROTATE    = f"{INSTALL_DIR}/scripts/rotate_master_password.sh"
SCRIPT_MOVE_NC_DATA = f"{INSTALL_DIR}/scripts/move_nc_data.sh"
INSTALL_CREDS_PATH = f"{INSTALL_DIR}/install_creds.json"
STAGING_CREDS_PATH = f"{INSTALL_DIR}/.install_creds_staging"

STATUS_FILE = os.path.join(tempfile.gettempdir(), "homebrain_task_status.json")

# The update-offer helpers live with the health checker, so the dashboard and
# the checker share one implementation. Import-safe: healthcheck.py is
# constants and functions with its entry point behind __main__. Resolved
# relative to this file so a dev checkout works like the installed tree, and
# appended so nothing in scripts/ can shadow a stdlib or site-packages module.
sys.path.append(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts"))
try:
    from healthcheck import (
        beta_ahead,
        stable_update_offer,
    )
except ImportError:
    # Degrade to today's behaviour rather than taking the whole dashboard down
    # over the update badge.
    def stable_update_offer(installed_ref, latest_tag):
        latest_tag = (latest_tag or "").strip()
        installed_ref = (installed_ref or "").strip()
        if not latest_tag:
            return False, "No releases found."
        if latest_tag != installed_ref:
            return True, f"New Release Available: {latest_tag}"
        return False, f"Up to date ({latest_tag})"

    def beta_ahead(installed_ref, remote_sha):
        remote = (remote_sha or "").strip()
        local = (installed_ref or "").strip()
        if not remote:
            return False
        if not local or local in ("main", "unknown"):
            return True
        return local[:7] != remote[:7]

LOG_FILES = {
    "setup": f"{LOG_DIR}/main_setup.log",
    "backup": f"{LOG_DIR}/backup.log",
    "restore": f"{LOG_DIR}/restore.log",
    "update": f"{LOG_DIR}/manager_update.log",
    "manager": f"{LOG_DIR}/manager.log",
    "nuclear": f"{LOG_DIR}/nuclear_reset.log",
    "storage": f"{LOG_DIR}/storage.log",
}


def compose_ps_q(service):
    """Container ID of a compose service, or "" if not created/running."""
    try:
        return subprocess.check_output(
            ["docker", "compose", "-f", COMPOSE_FILE, "ps", "-q", service],
            stderr=subprocess.DEVNULL,
        ).decode().strip()
    except Exception:
        return ""

JOURNAL_SERVICES = {"openclaw", "llama-server"}


def journal_match(target):
    """journalctl selector for a log target.

    The OpenClaw gateway is a *user* unit — utilities.sh installs
    ~/.config/systemd/user/openclaw-gateway.service — so `-u openclaw` matches
    nothing and journalctl prints "-- No entries --" and exits 0, i.e. an empty
    log pane with no error. Root cannot use `--user` for another account
    either; it selects a user unit by unit name plus uid.
    """
    if target == "openclaw":
        import pwd
        sel = ["_SYSTEMD_USER_UNIT=openclaw-gateway.service"]
        try:
            sel.append(f"_UID={pwd.getpwnam('homebrain').pw_uid}")
        except KeyError:
            pass          # unit name alone is enough; the box has one agent
        return sel
    return ["-u", target]


# The MCP servers each append JSON lines to $LOG_DIR (mcp_common.audit).
AUDIT_SERVERS = ("homeassistant", "nextcloud", "vault", "email", "homebrain", "browser")


def read_agent_audit(limit=200):
    """One merged, human-readable view of the MCP audit logs.

    Formatted server-side rather than served as raw JSON: renderLogs() in
    dashboard.js classifies a line by the level token in it, and a line with
    none falls under "Debug / raw", which is unchecked by default. Raw JSON
    would render an empty console. Emitting a level instead reuses the existing
    filter, colouring and escaping, and makes "show only failures" work.
    """
    records = []
    for name in AUDIT_SERVERS:
        # logrotate (config/logrotate-homebrain) runs weekly with copytruncate
        # and delaycompress: just after a rotation the live file is empty and
        # last week's records sit uncompressed in .1. Without it the view says
        # "no activity" on a box that has plenty.
        path = os.path.join(LOG_DIR, f"mcp-{name}-audit.log")
        lines = []
        for part in (path + ".1", path):
            try:
                with open(part) as f:
                    lines += f.readlines()
            except OSError:
                continue                 # server never ran — not an error
        for line in lines[-limit:]:
            try:
                records.append(json.loads(line))
            except ValueError:
                continue                 # a torn line must not blank the view

    if not records:
        return "No agent activity recorded yet."

    records.sort(key=lambda r: r.get("ts", ""))   # ISO-8601 UTC sorts lexically
    out = []
    for r in records[-limit:]:
        action = r.get("action", "?")
        if action.endswith(".fail") or "error" in action:
            level = "ERROR"
        elif "too_large" in action:
            level = "WARN"
        else:
            level = "INFO"
        # Collapse whitespace in values: an upstream error body can carry real
        # newlines (HA records a 500 page verbatim), and one record spilling
        # onto three console lines leaves two of them without a level token,
        # which the default filters then hide. One record, one line.
        extra = " ".join(f"{k}={' '.join(str(v).split())}"
                         for k, v in r.items()
                         if k not in ("ts", "server", "action"))
        out.append(f"{r.get('ts', '')} {level} "
                   f"{r.get('server', '?')}.{action} {extra}".rstrip())
    return "\n".join(out)

# --- Logging Configuration (Global & Robust) ---
# Configure logging immediately so Gunicorn or Dev server both use it
log_file = LOG_FILES["manager"]

# --- Security: Factory Auth ---
SECRET_KEY_FILE = f"{INSTALL_DIR}/.secret_key"


def harden_env_file():
    """Assert .env is root-only at every manager start.

    It holds MASTER_PASSWORD, every service credential, the vault admin token
    and the off-site password. On .58 it was found owned by `homebrain` — the
    account the AI agent runs as — so reading the master password took nothing
    more than `cat`. No code path in the tree explains that, so assert the end
    state rather than hunt the cause. Mirrors common.sh:harden_env_file for the
    bash side.
    """
    try:
        if os.path.exists(ENV_FILE):
            os.chown(ENV_FILE, 0, 0)
            os.chmod(ENV_FILE, 0o600)
    except Exception as e:
        logging.warning(f"Could not harden {ENV_FILE}: {e}")


harden_env_file()

def load_persistent_secret_key():
    """Ensures sessions remain valid across service restarts."""
    try:
        # Open file in read/write mode, creating if not exists
        # Open file in append binary mode to ensure existence and acquiring lock
        with open(SECRET_KEY_FILE, 'ab+') as f:
            # Acquire exclusive lock to prevent race conditions between workers
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                f.seek(0)
                key = f.read()

                if len(key) >= 32:
                    return key
                
                # Generate new key
                key = secrets.token_bytes(32)
                with open(SECRET_KEY_FILE, 'wb') as fw:
                    fw.write(key)
                os.chmod(SECRET_KEY_FILE, 0o600)
                return key
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)
    except Exception as e:
        logging.error(f"Secret Key Error: {e}. Using ephemeral key.")
        return secrets.token_bytes(32)

app.secret_key = load_persistent_secret_key()


def _enforce_vault_signups_lockdown():
    """If at least one vault user already exists, force VAULT_SIGNUPS_ALLOWED=false
    and (if currently true) restart the vaultwarden container so the env takes
    effect. Runs once at manager startup as a defence-in-depth measure: someone
    hand-editing .env back to SIGNUPS_ALLOWED=true would otherwise expose the
    public vault to fresh-account creation. Idempotent and silent on first
    boot when no users exist yet."""
    try:
        with open(ENV_FILE) as f:
            env = {}
            for line in f:
                if "=" in line and not line.strip().startswith("#"):
                    k, v = line.strip().split("=", 1)
                    env[k] = v.strip("'\"")
    except OSError:
        return

    if env.get("VAULT_ENABLED", "true").lower() == "false":
        return

    db_pass = env.get("VAULT_DB_PASSWORD")
    db_name = env.get("VAULT_DB_NAME", "vaultwarden")
    db_user = env.get("VAULT_DB_USER", "vaultwarden_user")
    if not db_pass:
        return

    try:
        db_cid = compose_ps_q("db")
        if not db_cid:
            return
        out = subprocess.check_output(
            ["docker", "exec", "-e", f"MYSQL_PWD={db_pass}", db_cid,
             "mariadb", "-u", db_user, "-N", "-s", "-e",
             f"SELECT COUNT(*) FROM `{db_name}`.users;"],
            stderr=subprocess.DEVNULL, timeout=4,
        ).decode().strip()
    except Exception:
        return

    user_count = int(out) if out.isdigit() else 0
    if user_count == 0:
        return  # First boot, leave signups open until the wizard creates a user

    if env.get("VAULT_SIGNUPS_ALLOWED", "true").lower() == "true":
        logging.warning(
            "Vault has %d user(s) but SIGNUPS_ALLOWED=true — locking down.",
            user_count,
        )
        update_env_var("VAULT_SIGNUPS_ALLOWED", "false")
        try:
            subprocess.run(
                ["docker", "compose", "-f", COMPOSE_FILE, "--env-file", ENV_FILE,
                 "up", "-d", "vaultwarden"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30,
            )
        except Exception:
            pass


# Run the lockdown check after the env loader is defined. We can't call it at
# module import time because update_env_var is defined later — register a
# Flask deferred startup hook instead.
@app.before_request
def _vault_signups_check_once():
    if getattr(app, "_vault_signups_checked", False):
        return
    app._vault_signups_checked = True
    try:
        _enforce_vault_signups_lockdown()
    except Exception as e:
        logging.warning("Vault signups lockdown check failed: %s", e)

app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE='Lax',
    PERMANENT_SESSION_LIFETIME=timedelta(days=7),
    SESSION_REFRESH_EACH_REQUEST=True
)

def _asset_version():
    """Cache-buster for /static. Newest mtime under static/, so an update
    that ships new CSS/JS invalidates the browser cache on restart."""
    try:
        static_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
        return str(int(max(
            os.path.getmtime(os.path.join(static_dir, f))
            for f in os.listdir(static_dir)
        )))
    except Exception:
        return "0"

ASSET_VERSION = _asset_version()

@app.context_processor
def inject_platform():
    # The two product names have always meant "with the AI stack" and "without
    # it". Architecture was only ever a proxy for that, and a wrong one as soon
    # as an aarch64 box has a compute GPU.
    if has_gpu():
        product = {"product_name": "HomeBrain", "product_suffix": "Brain"}
    else:
        product = {"product_name": "HomeCloud", "product_suffix": "Cloud"}
    return {"platform": product, "asset_v": ASSET_VERSION, "names": names.NAMES}

def get_factory_password():
    """Reads the factory password securely from config."""
    try:
        with open(FACTORY_CONFIG, 'r') as f:
            for line in f:
                if line.startswith("FACTORY_PASSWORD="):
                    return line.strip().split("=", 1)[1]
    except: pass
    return None

# 1. Define Filter to suppress noisy polling logs
class AccessLogFilter(logging.Filter):
    def filter(self, record):
        msg = record.getMessage()
        # Filter out frequent polling endpoints to prevent log flooding
        if any(x in msg for x in ["GET /api/task_status", "GET /api/status", "GET /api/logs/", "GET /api/picture", "GET /api/video"]):
            return False
        return True

logging.basicConfig(filename=log_file, level=logging.INFO, 
                    format='%(asctime)s - %(levelname)s - %(message)s')

# Apply filter to relevant loggers
for logger_name in ["werkzeug", "gunicorn.access", "root"]:
    logging.getLogger(logger_name).addFilter(AccessLogFilter())


task_lock = threading.Lock()
current_task_status = {"status": "idle", "message": "", "log_type": "setup"}

def write_status(status):
    global current_task_status
    try:
        # Use mkstemp for secure file creation (prevents race conditions)
        # Use system temp dir to ensure write permissions regardless of user (root/www-data)
        fd, temp_path = tempfile.mkstemp(dir=tempfile.gettempdir(), text=True)
        with os.fdopen(fd, 'w') as f:
            json.dump(status, f)
        os.chmod(temp_path, 0o644)  # Set safe perms
        os.rename(temp_path, STATUS_FILE) # Atomic replacement
    except Exception as e:
        logging.error(f"Failed to write status file: {e}. Using in-memory fallback.")
        current_task_status = status  # Fallback to global if file fails
    else:
        current_task_status = status


def picture_unit_active(kind="picture"):
    """True while a media oneshot is in progress, even if the manager restarted."""
    try:
        result = subprocess.run(
            ["systemctl", "is-active", f"homebrain-{kind}.service"],
            capture_output=True, text=True, timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.stdout.strip() in ("activating", "active")


# backup.sh:LOCK_FILE. The scheduled run is a systemd oneshot and never
# writes the dashboard task file, so the banner stays "System Active"
# unless we look at the lock ourselves. Reading /proc/locks, not taking
# the lock: a 2s status poll that flocked it would make a backup starting
# in that window fail with "already running". The lock is dropped before
# the off-site upload, so this is the local backup only. An hours-long
# mirror must not keep the banner up or refuse the next backup.
BACKUP_LOCK_FILE = "/var/run/homebrain-backup.lock"
PROC_LOCKS_FILE = "/proc/locks"


def backup_is_running():
    """True while some backup.sh still holds the backup lock."""
    try:
        st = os.stat(BACKUP_LOCK_FILE)
    except OSError:
        return False
    want = (os.major(st.st_dev), os.minor(st.st_dev), st.st_ino)
    try:
        with open(PROC_LOCKS_FILE) as f:
            lines = f.readlines()
    except OSError:
        return False
    for line in lines:
        parts = line.split()
        # "2: FLOCK  ADVISORY  WRITE 109143 00:1b:10320 0 EOF"
        if len(parts) < 6 or parts[1] != "FLOCK":
            continue
        dev_ino = parts[5].split(":")
        if len(dev_ino) != 3:
            continue
        try:
            got = (int(dev_ino[0], 16), int(dev_ino[1], 16), int(dev_ino[2]))
        except ValueError:
            continue
        if got == want:
            return True
    return False


def task_running():
    """True when a background task is in flight.

    Reads the status file (shared across gunicorn workers), not only the
    in-process global that write_status used to leave stale. A picture job
    is owned by systemd, so it still counts after the manager process restarts.
    """
    if read_status().get("status") == "running":
        return True
    return bool(media_jobs.active()) or picture_unit_active() or picture_unit_active("video")


def claim_task(status):
    """Atomically reserve the long-job slot across gunicorn workers.

    `task_running()` then `write_status()` is a race: two workers can both
    see idle and both start. Hold a file lock around the check+write so
    only one running job exists. Returns False if the slot is taken.
    """
    lock_path = STATUS_FILE + ".lock"
    try:
        with open(lock_path, "a+") as lockf:
            locks.wait_for_lock(lockf)
            try:
                if task_running():
                    return False
                write_status(status)
                return True
            finally:
                fcntl.flock(lockf, fcntl.LOCK_UN)
    except OSError as e:
        logging.error(f"Failed to claim task slot: {e}")
        with task_lock:
            if task_running():
                return False
            write_status(status)
            return True


def start_background_task(task_name, command, log_type):
    """Reserve the shared slot, then run. False if another job holds it."""
    if not claim_task({
        "status": "running",
        "message": f"{task_name} in progress...",
        "log_type": log_type,
    }):
        return False
    threading.Thread(
        target=run_background_task, args=(task_name, command, log_type)
    ).start()
    return True


def read_status():
    # 1. Try reading from file (Active Background Task)
    try:
        if os.path.exists(STATUS_FILE):
            with open(STATUS_FILE, 'r') as f:
                return json.load(f)
    except Exception as e:
         logging.error(f"Failed to read status file: {e}")

    # 2. Check Physical State (No active task file)
    # If credentials exist, we are in the Handover Phase.
    # We report 'success' to ensure the dashboard/installer shows the completion state.
    if os.path.exists(INSTALL_CREDS_PATH):
        return {"status": "success", "message": "Setup complete"}
    
    # 3. Default: System Active / Idle
    return {"status": "idle", "message": "", "log_type": "setup"}

# Initialize status on startup
try:
    # On startup, any 'running' task in the status file is dead.
    # We remove the file to force a reset to the true persistent state (Idle or Handover).
    if os.path.exists(STATUS_FILE):
        logging.info("Startup: Cleaning up previous task status file.")
        os.remove(STATUS_FILE)
except Exception as e:
    logging.error(f"Startup status cleanup failed: {e}")
    # Ensure in-memory fallback is clean
    current_task_status = {"status": "idle", "message": "", "log_type": "setup"}

@app.route("/api/task_status")
def get_task_status():
    status = read_status()
    # Don't rewrite a real task. A scheduled backup leaves the slot idle, and
    # that is the case the banner otherwise renders as "System Active".
    if status.get("status") == "idle" and backup_is_running():
        status = dict(status)
        status["backup_running"] = True
        status["message"] = "Backup in progress..."
    return jsonify(status)

# Rate limits live in the stack's Redis (loopback-published) so all gunicorn
# workers share one counter — in-memory storage counted per worker, turning
# "5 per minute" into 15. Uses remote IP for identification. If Redis is down
# (e.g. during boot) the limiter falls back to per-worker memory rather than
# failing requests.
limiter = Limiter(
    get_remote_address,
    app=app,
    default_limits=["2000 per minute"], # High limit to prevent dashboard polling blocks
    storage_uri="redis://127.0.0.1:6379/1",
    in_memory_fallback_enabled=True,
)

# Mount the OpenClaw integrations module — adds /api/integrations/* routes
# for the Connections dashboard card and the bearer-token endpoints used
# by the homebrain-self MCP server. See src/integrations.py.
integrations.register_integrations(app, limiter)

# WebSocket support for the /openclaw reverse-proxy. Requires gunicorn to
# run with a gevent worker class (see config/homebrain-manager.service).
sock = Sock(app)
# Lambdas: both are defined further down.
browser_view.register(app, sock, lambda: get_env_config(), lambda: is_local_mode())

# --- Security: Split-Horizon Auth Middleware ---
@app.before_request
def security_middleware():
    # 1. Static Resources
    if request.endpoint == 'static' or request.path == '/favicon.ico':
        return

    # 1b. The short addresses: they lead to a page with its own login.
    if request.endpoint == 'go':
        return
    
    # 2. Universal Authentication Check
    # Require valid session for ALL traffic (Welcome, Setup, Dashboard, API).
    if session.get('authenticated'):
        return

    # 3. Allow Login Handler
    if request.path == '/login':
        return

    # 3b. Bearer-token endpoints for the OpenClaw self-MCP. The integrations
    # module checks the bearer token itself; we just have to bypass the
    # session gate so it gets a chance to.
    if request.path.startswith('/api/integrations/self/'):
        return

    # 3b'. The agent's browser, lent to a person: the token in the address is
    # the key, and browser_view checks it.
    if request.path.startswith('/browser/'):
        return

    # 3c. Recovery-phrase break-glass. These must work while the user is locked
    # out, so they bypass the session gate exactly like /login. The handlers
    # enforce their own protections (LAN-origin, strict rate-limit, the phrase
    # itself). Only the pre-auth pair is whitelisted; status/regenerate stay
    # gated because they are management actions for an already-logged-in user.
    if request.path in ('/api/recovery/verify', '/api/recovery/reset'):
        return

    # 4. Default: Block & Show Login Gate
    abort(401)


@app.route('/login', methods=['POST'])
@limiter.limit("5 per minute") 
def login():
    password = request.form.get('password')
    # Determine which password(s) to enforce based on state
    if is_setup_complete():
        # Post-Setup: Secure Generated Master Password
        env = get_env_config()
        candidates = [env.get('MANAGER_PASSWORD')]
        # Setup writes .setup_complete before the owner has ever seen the
        # generated password — claiming install_creds.json is what proves they
        # have. In that window keep honouring the factory password from the
        # device label: otherwise a session lost mid-install (closed browser,
        # started on a phone and finished on a laptop) locks the owner out of
        # the one page that would have shown them their master password AND
        # their recovery phrase, leaving a factory reset as the only way back.
        # The window closes the moment they claim the credentials, and the box
        # starts with remote access off (it is turned on from this dashboard),
        # so the exposure stays LAN-local and strictly shorter than pre-setup.
        if is_handover_pending():
            candidates.append(get_factory_password())
    else:
        # Pre-Setup: Factory Sticker Password
        candidates = [get_factory_password()]

    supplied = (password or "").encode()
    if any(c and hmac.compare_digest(supplied, c.encode()) for c in candidates):
        session['authenticated'] = True
        session.permanent = True  # Keep session active across browser restarts
        return jsonify({"status": "success", "redirect": "/"})
    
    time.sleep(2) # Mitigation against timing attacks
    return jsonify({"error": "Invalid Password"}), 401


@app.route("/api/setup/credentials")
def get_one_time_credentials():
    creds_file = INSTALL_CREDS_PATH
    if os.path.exists(creds_file):
        try:
            with open(creds_file, "r") as f:
                data = json.load(f)
            # The handover screen must not tell someone their files are back
            # when the restore died. Credentials are still handed over — they
            # are the only copy — but the screen says what actually happened.
            data["restore_failed"] = os.path.exists(RESTORE_FAILED_MARKER)
            env = get_env_config()
            data["owner_vault"] = {
                "email": env.get("VAULT_OWNER_EMAIL", ""),
                "status": ("skipped" if env.get("VAULT_ENABLED", "true") == "false" else
                           "managed" if env.get("VAULT_OWNER_PASSWORD_MANAGED") == "true" else
                           "independently managed" if env.get("VAULT_OWNER_ID") else "setup incomplete"),
            }
            return jsonify(data)
        except Exception as e:
            logging.error(f"Failed to read creds file: {e}")
    
    return jsonify({"error": "Credentials not found."}), 410  # Use 410 Gone for permanent absence

@app.route("/api/setup/cleanup_credentials", methods=["POST"])
def cleanup_credentials():
    """Called by the frontend after successfully rendering the success page."""
    # REGISTRATION_MARKER: boxes set up before the account service was retired
    # may still carry one.
    if os.path.exists(INSTALL_CREDS_PATH):
        os.remove(INSTALL_CREDS_PATH)
    if os.path.exists(REGISTRATION_MARKER):
        os.remove(REGISTRATION_MARKER)
    if os.path.exists(RESTORING_MARKER):
        os.remove(RESTORING_MARKER)
    if os.path.exists(RESTORE_FAILED_MARKER):
        os.remove(RESTORE_FAILED_MARKER)
    session.pop('authenticated', None) # Force re-login with new master password
    return jsonify({"status": "ok"})

# --- Helpers ---
def get_local_version():
    if os.path.exists(VERSION_FILE):
        try:
            with open(VERSION_FILE, "r") as f:
                return json.load(f)
        except:
            pass
    return {"channel": "unknown", "ref": "unknown", "updated_at": "unknown"}

def roll_setup_log():
    """Move the setup log aside, keeping one predecessor — same contract as
    deploy.sh's own roll, which no-ops when this has already run."""
    try:
        os.replace(LOG_FILES["setup"], LOG_FILES["setup"] + ".1")
    except OSError:
        pass   # nothing to roll, or an unwritable log dir deploy.sh will report


def run_background_task(task_name, command, log_type):
    # The one deliberate shell=True in this codebase: callers hand over
    # internally-built command strings with log redirection (>> file 2>&1) and
    # shlex.quote() at every interpolation. Never pass request data here
    # unquoted. The shared slot is already reserved by start_background_task.
    status = {
             "status": "running",
             "message": f"{task_name} in progress...",
             "log_type": log_type,
         }

    try:
        with nighttime.operation():
            result = subprocess.run(
                command, shell=True, check=True,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            )
        if result.stdout:
            app.logger.info(f"[{task_name}] {result.stdout}")
        status["status"] = "success"
        status["message"] = f"{task_name} completed successfully."
        write_status(status)
    except subprocess.CalledProcessError as e:
        if e.output:
            app.logger.error(f"[{task_name} failed] {e.output}")
        status["status"] = "error"
        status["message"] = f"{task_name} failed. Check logs."
        write_status(status)
    except Exception as e:
        status["status"] = "error"
        status["message"] = str(e)
        write_status(status)

    time.sleep(10)
    current = read_status()
    if current["status"] != "running":
        current["status"] = "idle"
        write_status(current)


def get_env_config():
    config = {}
    if os.path.exists(ENV_FILE):
        with open(ENV_FILE, "r") as f:
            for line in f:
                if "=" in line:
                    key, value = line.strip().split("=", 1)
                    val_str = value.strip()
                    if val_str.startswith(("'", '"')) and val_str.endswith(val_str[0]):
                        inner = val_str[1:-1]
                        if val_str[0] == "'":
                            inner = inner.replace("'\\''", "'")
                        config[key] = inner
                    else:
                        config[key] = val_str
    return config


def backup_storage_dir():
    """Where archives live: the backup drive, or an internal path in the
    no-drive mode (BACKUP_INTERNAL=true). Drive-management flows keep using
    the BACKUP_DIR constant — that is where a physical drive mounts."""
    return get_env_config().get("BACKUP_MOUNTDIR") or BACKUP_DIR


def backup_search_dirs():
    """Everywhere an archive of this box could be — the configured location
    first, then the other one.

    Backups have to survive a factory reset and still be restorable, and a
    reset regenerates .env from the template. The no-drive setting goes with
    it, so a box that had been keeping archives internally comes back looking
    only at /mnt/backup and reports "no backups" while the owner's archives
    sit untouched a directory away. Reading from both places costs nothing;
    writing still goes wherever the setting says."""
    dirs = [backup_storage_dir(), BACKUP_DIR, INTERNAL_BACKUP_DIR]
    seen = []
    for d in dirs:
        if d not in seen and os.path.isdir(d):
            seen.append(d)
    return seen


def find_backup(filename):
    """Absolute path of an archive by bare name, or None."""
    for d in backup_search_dirs():
        path = os.path.join(d, filename)
        if os.path.isfile(path):
            return path
    return None


def backup_storage_internal():
    return get_env_config().get("BACKUP_INTERNAL", "false") == "true"


def ensure_env_file():
    """Make sure .env exists before anything tries to write to it.

    update_env_var appends, and on a missing file every branch below raises
    into a bare `except: return False` that no caller checks — the write is
    dropped and the endpoint still answers "success". That was invisible while
    /start_setup was the only thing that wrote before the file existed. The
    wizard's restore door reaches /api/backup/offsite first, so on a fresh box
    the off-site credentials the owner had just typed went nowhere.

    Seeding from the template is what start_setup did inline; it just has to
    happen on whichever write lands first.
    """
    if os.path.exists(ENV_FILE):
        return
    try:
        if os.path.exists(ENV_TEMPLATE):
            shutil.copyfile(ENV_TEMPLATE, ENV_FILE)
        else:
            with open(ENV_FILE, "w") as f:
                f.write("# Auto-generated by HomeBrain Manager\n")
        os.chmod(ENV_FILE, 0o600)
    except OSError as e:
        logging.error(f"Could not create {ENV_FILE}: {e}")


def update_env_var(key, value):
    try:
        ensure_env_file()
        # If value is None, remove the line
        if value is None:
            subprocess.run(["sed", "-i", f"/^{key}=/d", ENV_FILE])
            return True

        # Avoid shell=True for grep
        rc = subprocess.call(["grep", "-q", f"^{key}=", ENV_FILE])
        
        # Escape single quotes and wrap value in single quotes 
        # to prevent execution when sourced by bash (e.g. VAR=$(payload))
        safe_val_bash = str(value).replace("'", "'\\''")
        quoted_val = f"'{safe_val_bash}'"

        if rc == 0:
            # Use | delimiter for sed. Escape \ first (sed treats \X as escape
            # sequences in replacement), then escape | delimiter.
            sed_val = quoted_val.replace("\\", "\\\\").replace("|", "\\|")
            subprocess.run(["sed", "-i", f"s|^{key}=.*|{key}={sed_val}|", ENV_FILE])
        else:
            with open(ENV_FILE, "r+") as f:
                content = f.read()
                if content and not content.endswith("\n"):
                    f.write("\n")
            
            with open(ENV_FILE, "a") as f:
                f.write(f"{key}={quoted_val}\n")
        return True
    except:
        return False


def sanitize_domain(value):
    """Reduce a domain to a bare hostname.

    Every away address is derived from this value, so a scheme, path or the
    trailing dot of a DNS name poisons them all: Nextcloud rejects the host as
    untrusted, and Vaultwarden mounts its routes under the path it parses out
    of DOMAIN, so the image healthcheck's /alive probe 404s and the container
    reports unhealthy forever. Seen on a production disaster-restore.
    """
    value = (value or "").strip()
    value = re.sub(r"^[A-Za-z][A-Za-z0-9+.-]*://", "", value)
    value = re.split(r"[/?#]", value, maxsplit=1)[0]
    return value.split(":", 1)[0].rstrip(".")


def is_setup_complete():
    return os.path.exists(f"{INSTALL_DIR}/.setup_complete")


def is_handover_pending():
    """True while the generated credentials are still waiting to be claimed.

    Deploy marks setup complete before the owner has read anything, so the
    existence of the credentials — anywhere — is what says the master password
    and recovery phrase have not been handed over yet.

    The staging path counts, and must. This gates login()'s rule that the
    factory password keeps working until the owner has claimed their real one.
    On a restore the credentials now sit in staging for the whole restore while
    .setup_complete is already present, so reading only the final path would
    reject the factory password for as long as the restore runs — in favour of
    a master password the owner has by definition never been shown. A session
    lost in that window (closed browser, moved to a laptop) would have no way
    back in. Found on the hardware E2E for this change.
    """
    return os.path.exists(INSTALL_CREDS_PATH) or os.path.exists(STAGING_CREDS_PATH)


def is_setup_started():
    return os.path.exists(SETUP_STARTED_MARKER)


def is_local_mode():
    """Returns True when running in LAN-only mode: no name on the owner's
    private network (mesh.py), or remote access explicitly turned off.
    Same rule as common.sh:is_local_mode.
    """
    env = get_env_config()
    if not env.get("MESH_DOMAIN"):
        return True
    return env.get("DEPLOYMENT_MODE", "remote") == "local"


def get_lan_ip():
    """Returns the primary LAN IP of this machine."""
    import socket
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "localhost"


def _is_lan_request():
    """True when the browser reached the dashboard from the home network.

    The browser writes the Host header and the private network passes it on
    unchecked, so a home name proves nothing there. tailscaled hands requests
    over on loopback and always sets X-Forwarded-For. Caddy, the home network's
    way in, arrives over the Docker bridge, and the box's own tools forward
    nothing.
    """
    try:
        host = request.host.split(":", 1)[0].lower()
    except RuntimeError:
        return False
    if request.remote_addr in ("127.0.0.1", "::1") and "X-Forwarded-For" in request.headers:
        return False
    if host in ("localhost", "127.0.0.1", "[::1]"):
        return True
    if host in names.HOME:
        return True
    if re.match(r"^10\.", host):
        return True
    if re.match(r"^192\.168\.", host):
        return True
    if re.match(r"^172\.(1[6-9]|2[0-9]|3[01])\.", host):
        return True
    return False


def calculate_sha256(filepath):
    sha256_hash = hashlib.sha256()
    with open(filepath, "rb") as f:
        for byte_block in iter(lambda: f.read(4096), b""):
            sha256_hash.update(byte_block)
    return sha256_hash.hexdigest()


@sock.route("/api/setup/download")
@limiter.limit("10 per minute")
def setup_download(ws):
    """Keep credentials, temporary network and transfer in one authenticated session."""
    origin = request.headers.get("Origin", "")
    if (origin not in ("https://" + request.host, "http://" + request.host)
            or not _is_lan_request() or is_setup_complete()):
        restore_download.send(ws, error="Start recovery from the setup wizard on your home network.")
        return
    stage = None
    try:
        # Multiple gunicorn workers can serve the wizard. Don't let a second
        # browser start a deployment or another download while we own setup.
        with open(SETUP_STARTED_MARKER + ".lock", "a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if is_setup_started() or task_running() or is_setup_complete():
                raise restore_download.RestoreError("Setup is already running.")
            # A power cut skips finally. Reclaim only the private directory
            # recorded by our previous session before measuring free space.
            root = Path(INTERNAL_BACKUP_DIR)
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
            lock.seek(0)
            previous = lock.read()
            if re.fullmatch(r"\.restore-[a-z0-9_]+", previous):
                for scratch in (root / previous, Path(INSTALL_DIR) / previous):
                    if scratch.is_dir():
                        shutil.rmtree(scratch)
            stage = Path(tempfile.mkdtemp(prefix=".restore-", dir=root))
            lock.truncate(0)
            lock.write(stage.name)
            lock.flush()
            os.fsync(lock.fileno())
            archive, unlock = restore_download.fetch(ws, SCRIPT_UTILITIES, stage)
            restore_download.send(ws, ready=True)
            if restore_download.receive(ws, timeout=None).get("action") != "install":
                return
            request_data = {"source": "local", "archive": archive.name, "unlock": unlock}
            result = begin_setup({"restore": request_data}, staged=archive)
            response = app.make_response(result).get_json()
            if response.get("status") == "started":
                stage = None  # The background command now owns this file.
            restore_download.send(ws, **response)
    except BlockingIOError:
        restore_download.send(ws, error="Another setup is running. Close it before trying again.")
    except restore_download.RestoreError as exc:
        restore_download.send(ws, error=str(exc))
    except (OSError, ValueError, subprocess.SubprocessError, backup_crypto.BackupCryptoError):
        restore_download.send(ws, error="Could not read the backup. Check connectivity and retry.")
    finally:
        if stage:
            shutil.rmtree(stage, ignore_errors=True)


# --- Route: Trigger Initial Setup ---
@app.route("/start_setup", methods=["POST"])
@limiter.limit("3 per minute") # Strict limit on setup triggering
def start_setup():
    with open(SETUP_STARTED_MARKER + ".lock", "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return jsonify({"error": "Another setup is running."}), 409
        return begin_setup(request.get_json(silent=True) or {})


def begin_setup(data, staged=None):
    if is_setup_complete():
        return jsonify({"error": "Setup already complete"}), 400

    if task_running():
        return jsonify({"error": "Task running"}), 409

    # 1. Bootstrap .env file
    ensure_env_file()
    # The file may already exist after a storage scan. Fill missing values
    # without overriding a redeploy.
    _bootstrap = get_env_config()
    if not _bootstrap.get("NEXTCLOUD_DATA_DIR"):
        update_env_var("NEXTCLOUD_DATA_DIR", os.path.join(os.environ.get("HOMEBRAIN_HOME", "/home/homebrain"), "nextcloud-data"))
    if not _bootstrap.get("NEXTCLOUD_ADMIN_USER"):
        update_env_var("NEXTCLOUD_ADMIN_USER", "admin")


    # Every box starts on the local network. Remote access is turned on from
    # the dashboard after setup (mesh.py).
    if staged:
        update_env_var("OFFSITE_ENABLED", "false")
        if not os.path.ismount(BACKUP_DIR):
            update_env_var("BACKUP_INTERNAL", "true")
            update_env_var("BACKUP_MOUNTDIR", INTERNAL_BACKUP_DIR)
    update_env_var("DEPLOYMENT_MODE", "local")

    # --- Restoring an existing HomeBrain onto bare metal ---------------------
    # The off-site copy could be written and listed but never used to bring a
    # box back: the scenario it exists for — the machine is gone — needs a user
    # who by design never opens a shell to run rclone and gpg on new hardware.
    #
    # Deliberately NOT a separate bootstrap path. restore.sh's tail needs a
    # running stack (docker exec occ, wait_for_healthy), so this deploys
    # exactly as a fresh install does and then runs the ordinary restore. One
    # install path, one restore implementation.
    #
    # The unlock secret is not always the box password. A recovery phrase
    # decrypts a dual-wrapped archive but must not become MASTER_PASSWORD
    # (spaces, and it is the wrong secret). See docs/plans/BACKUP_UNLOCK.md §3.7.
    restore_req = data.get("restore") or {}
    restore_archive = (restore_req.get("archive") or "").strip()
    # The wizard supplies a server-owned local path for a verified download.
    # Older callers can still ask restore.sh to fetch a configured remote.
    restore_source = (restore_req.get("source") or "offsite").strip().lower()
    restore_pass_env = ""
    restore_target = restore_archive
    restore_flag = " --from-offsite"
    adopted_phrase = None
    if restore_archive:
        if "/" in restore_archive or restore_archive.startswith("."):
            return jsonify({"error": "Invalid archive name"}), 400
        if restore_source not in ("local", "offsite"):
            return jsonify({"error": "Invalid restore source"}), 400
        if restore_source == "local":
            restore_target = str(staged) if staged else find_backup(restore_archive)
            if not restore_target:
                return jsonify({"error": (
                    "That archive is not on any drive attached to this box.")}), 404
            restore_flag = ""
        supplied = (restore_req.get("master_password") or restore_req.get("unlock") or "").strip()
        if not supplied:
            return jsonify({"error": "Enter the master password or recovery phrase for this backup."}), 400
        if recovery.looks_like_recovery_phrase(supplied):
            adopted_phrase = recovery.normalize_phrase(supplied)
        elif recovery.is_valid_new_password(supplied):
            # Seed it before the generation step below, which only mints a
            # password when .env does not already carry one.
            update_env_var("MASTER_PASSWORD", supplied)
        else:
            return jsonify({"error": (
                "That does not look like a HomeBrain master password or recovery phrase."
            )}), 400
        fd, pass_path = tempfile.mkstemp(prefix="hb_restore_", suffix=".tmp")
        try:
            os.write(fd, supplied.encode("utf-8"))
        finally:
            os.close(fd)
        os.chmod(pass_path, 0o600)
        restore_pass_env = f"RESTORE_PASSPHRASE_FILE={shlex.quote(pass_path)} "
        with open(RESTORING_MARKER, "w") as f:
            f.write(restore_archive)

    # Mark setup as started once the request is known to be good. A mistyped
    # secret must leave the wizard open.
    with open(SETUP_STARTED_MARKER, "w") as f:
        f.write(str(int(time.time())))

    env_config = get_env_config()

    # 1. Get master password
    master_pass = env_config.get('MASTER_PASSWORD')

    # 2. Generation (B1: memorable hyphen-joined word passphrase). Falls back to
    #    the legacy 16-char random token if the wordlist is unavailable, so a
    #    missing asset can never block provisioning.
    if not master_pass:
        try:
            master_pass = recovery.generate_password()
        except recovery.RecoveryError as e:
            logging.warning(f"Recovery wordlist unavailable, using random password: {e}")
            alphabet = string.ascii_letters + string.digits
            master_pass = ''.join(secrets.choice(alphabet) for _ in range(16))

    # 2b. Mint an INDEPENDENT recovery phrase (B2). Stored only as a scrypt hash
    #     in .env; the plaintext is shown once on the success page (carried in
    #     install_creds.json, wiped by cleanup_credentials) and never persisted.
    #     Best-effort: a failure here must not abort setup.
    #     Wizard restore with a recovery phrase *adopts* that phrase instead of
    #     minting a second one — the owner just typed it, and it still unwraps
    #     their other archives.
    recovery_phrase = None
    try:
        if adopted_phrase:
            recovery_phrase = adopted_phrase
        else:
            recovery_phrase = recovery.generate_phrase()
        record = recovery.build_recovery_record(
            recovery_phrase, recovery.DEFAULT_PHRASE_WORDS, time.time())
        for k, v in record.items():
            update_env_var(k, v)
    except Exception as e:
        logging.warning(f"Could not mint recovery phrase during setup: {e}")
        recovery_phrase = None

    # 3. Write to install_creds.json
    creds_data = {
        "username": "admin",
        "password": master_pass,
        "recovery_phrase": recovery_phrase,
        "recovery_adopted": bool(adopted_phrase),
        # Whether THIS install was a restore. The handover screen words itself
        # from this. It cannot read .restoring for that any more: that marker
        # is now the in-flight flag and is gone by the time the screen renders.
        "restored": bool(restore_archive),
        "generated_at": time.time()
    }
    # Write to staging first. Promoted to the final path once the install is
    # genuinely finished — after restore.sh too, when there is one.
    with open(STAGING_CREDS_PATH, 'w') as f:
        json.dump(creds_data, f)

    # 4. Assign master password to all services
    for key in ["MASTER_PASSWORD", "MANAGER_PASSWORD", "NEXTCLOUD_ADMIN_PASSWORD",
                "MYSQL_ROOT_PASSWORD", "HA_ADMIN_PASSWORD"]:
        update_env_var(key, master_pass)

    # MYSQL_PASSWORD is deliberately NOT the master password. It is the
    # internal Nextcloud<->MariaDB credential, and rotate_master_password.sh
    # cannot rotate it: occ needs DB access to rewrite its own stored copy, so
    # changing it there deadlocks (see that script's header). Seeding it from
    # the master password therefore pins the box's FIRST master password into
    # .env in plaintext for the life of the machine — no rotation clears it,
    # not even the recovery-phrase reset whose whole premise is that the old
    # password is compromised. An owner who rotates after a leak reasonably
    # believes the old value is inert; it would still be a live credential.
    #
    # The user never types this one, so memorability buys nothing — a random
    # token is strictly better, and being unrelated to the master password is
    # the entire point. token_hex keeps it alphanumeric, which stays safe
    # through .env quoting, compose interpolation, MariaDB, and config.php.
    #
    # Only when empty: re-running setup on a box whose DB volume already
    # exists must not invent a password that nextcloud_user does not have, or
    # Nextcloud can no longer reach its own database. The template ships it
    # empty, so a genuinely fresh box always gets a generated one.
    if not env_config.get("MYSQL_PASSWORD"):
        update_env_var("MYSQL_PASSWORD", secrets.token_hex(16))

    # 5. Trigger deploy
    # Roll the setup log HERE, before the thread starts — not only inside
    # deploy.sh. The wizard polls /api/logs/setup every 2 s from the moment
    # this response lands and treats "Deployment Complete - Ready for Handover"
    # as done, while deploy.sh needs a second or two to reach its own roll.
    # That window is wide enough for the browser to read the PREVIOUS run's
    # marker and skip to the credentials screen for an install that has not
    # happened. Measured on the RPi4: still visible at t+2 s, gone by t+4 s.
    roll_setup_log()
    cmd = f"bash {SCRIPT_DEPLOY} >> {LOG_FILES['setup']} 2>&1"
    task_name = "Initial Setup"
    if restore_archive:
        # Chained, not parallel: restore.sh needs the stack deploy.sh brings up.
        #
        # RESTORE_LOG_FILE is what actually makes both halves stream into the
        # setup log. Redirecting the chain is not enough: restore.sh re-opens
        # its own stdout onto restore.log whenever it is not on a TTY, so the
        # wizard's log froze at deploy.sh's last line and stayed frozen for the
        # whole restore — the longest, most alarming part of the install. This
        # run's restore output lives in the setup log instead of restore.log.
        #
        # The trailing marker matters. deploy.sh emits "Deployment Complete -
        # Ready for Handover" the moment IT finishes, and the wizard treats
        # that as done — which on this path would hand the owner their
        # credentials while their data was still being written. The restore
        # flow waits for this marker instead, which only lands if restore.sh
        # also succeeded.
        # The trailing rm is not optional: pass_path holds the typed secret in
        # the clear, and restore.sh only shreds it if it gets far enough to read
        # it. A deploy that fails, or an off-site fetch that cannot reach the
        # remote, would otherwise leave the owner's recovery phrase in /tmp.
        # finish_restore then promotes the staged credentials and clears the
        # in-flight marker — on failure too, flagging it, so a dead restore
        # ends in an honest handover rather than a progress screen that never
        # moves. rc round-trips restore's status so `check=True` still sees a
        # failure.
        cleanup = (f"; rm -f {shlex.quote(str(staged))}; rmdir {shlex.quote(str(staged.parent))}"
                   if staged else "")
        cmd = (
            f"({cmd} && {restore_pass_env}RESTORE_LOG_FILE={LOG_FILES['setup']}"
            f" bash {SCRIPT_RESTORE} {shlex.quote(restore_target)}"
            f" --no-prompt{restore_flag}"
            f" && echo '=== Restore Complete - Ready for Handover ===')"
            f" >> {LOG_FILES['setup']} 2>&1"
            f"; rc=$?; rm -f {shlex.quote(pass_path)}{cleanup}"
            f"; bash {SCRIPT_UTILITIES} finish_restore $rc >> {LOG_FILES['setup']} 2>&1"
            f"; exit $rc"
        )
        task_name = ("Restore From Backup Drive" if restore_source == "local" and not staged
                     else "Restore From Off-site")
    if not start_background_task(task_name, cmd, "setup"):
        if restore_archive:
            os.unlink(pass_path)
        return jsonify({"error": "Task running"}), 409
    # Session already established by login
    return jsonify({"status": "started"})

# --- Route: Adopt Existing Drive ---
@app.route("/api/drives/mount", methods=["POST"])
@limiter.limit("5 per minute")
def mount_drive():
    if task_running():
        return jsonify({"error": "Task running"}), 409

    drive_path = request.json.get("path")
    if not drive_path or "mmcblk" in drive_path:
        return jsonify({"error": "Invalid drive"}), 400

    # 1. Determine the actual device/partition path to use
    target_path = drive_path
    
    # Check if this is a whole disk device (e.g., /dev/sda)
    # If it is a whole disk, append '1' to check the first partition (e.g., /dev/sda1)
    # This is a common convention, though 'p1' for NVMe/MMC can also occur.
    # The lsblk output in list_drives provides only whole disk paths, so we check for common partition suffixes.
    if not drive_path.endswith(('0','1','2','3','4','5','6','7','8','9')) and not drive_path.endswith('p'):
        # Try appending '1'
        target_path = drive_path + '1'
        
        # Verify if the partition actually exists
        if not os.path.exists(target_path):
             # For some systems (e.g., NVMe/MMC), the partition might be /dev/nvme0n1p1.
             # We rely on the user selecting the whole disk, so if /dev/sdX1 doesn't exist, we fallback
             # to trying the original whole-disk path, as it *might* have been formatted without partitions.
             target_path = drive_path
             
    # 2. Get UUID and FSType from the target path
    try:
        # Check UUID/FSType of the identified partition/device
        uuid = subprocess.check_output(
            ["blkid", "-o", "value", "-s", "UUID", target_path]).decode().strip()
        fstype = subprocess.check_output(
            ["blkid", "-o", "value", "-s", "TYPE", target_path]).decode().strip()

        if not uuid:
            # Fallback to the original whole-disk path if the partition check failed
            if target_path != drive_path:
                uuid = subprocess.check_output(
                    ["blkid", "-o", "value", "-s", "UUID", drive_path]).decode().strip()
                fstype = subprocess.check_output(
                    ["blkid", "-o", "value", "-s", "TYPE", drive_path]).decode().strip()
                if uuid:
                     target_path = drive_path # Use the whole disk path if it has a UUID
            
        if not uuid:
            # If still no UUID, it means the disk or its first partition is unformatted.
            return jsonify({"error": "No UUID found. Drive is likely unformatted or partitioned incorrectly."}), 400

        if fstype not in ["ext4", "ext3", "xfs"]:
            return jsonify({"error": f"Unsupported filesystem ({fstype})"}), 400
    except:
        return jsonify({"error": "Could not read drive info (blkid failed)"}), 500

    # 3. Use the discovered UUID and FSType to update fstab
    # We use target_path for unmounting but UUID for fstab entry.
    cmd = (
        f"umount {shlex.quote(target_path)} || true; "
        f"mkdir -p {BACKUP_DIR}; "
        # Remove any existing entry for the backup dir to avoid conflicts
        f"sed -i '\\|{BACKUP_DIR}|d' /etc/fstab; "
        # Add new entry using the validated UUID
        f'echo "UUID={uuid} {BACKUP_DIR} {fstype} defaults,nofail 0 2" >> /etc/fstab; '
        f"mount -a"
    )

    if not start_background_task("Mount Existing Drive", cmd, "setup"):
        return jsonify({"error": "Task running"}), 409
    return jsonify({"status": "started"})


# --- Routes: Main UI ---
@app.route("/")
def index():
    # Robustness: If credentials exist, we are in the "Handover Phase".
    # We MUST show the installing/success view so the user can claim them,
    # even if the setup is marked as complete.
    restoring = os.path.exists(RESTORING_MARKER)
    if os.path.exists(INSTALL_CREDS_PATH):
        return render_template("installing.html", handover_ready=True,
                               restore_mode=restoring, has_gpu=has_gpu())

    # A restore chained onto the first deploy outlives deploy.sh, which has
    # already touched .setup_complete by the time it hands over to restore.sh.
    # Without this branch, refreshing the wizard while the archive is still
    # unpacking drops the owner onto the dashboard of a half-restored box —
    # and, before the credentials were held back, onto the handover screen
    # while the restore was still running. The marker is
    # cleared by finish_restore, so this cannot outlive the restore itself.
    if restoring:
        return render_template("installing.html", restore_mode=True,
                               has_gpu=has_gpu())

    if not is_setup_complete():
        # If setup is running, show progress (No auth required for this specific view state)
        if is_setup_started():
            return render_template("installing.html", restore_mode=restoring,
                                   has_gpu=has_gpu())
        return render_template("welcome.html", has_gpu=has_gpu())

    env = get_env_config()

    # Deployment mode
    local = is_local_mode()
    deployment_mode = "local" if local else "remote"

    # Compute service URLs.  When the browser reached us on a LAN address
    # (IP, .local mDNS) serve local names so the links work even when
    # the private network is down — regardless of the configured deployment mode.
    # Names, not the request host: a raw IP is the dashboard only.
    lan_access = _is_lan_request()
    if local or lan_access:
        nc_url = names.HOME_URLS["nextcloud"]
        ha_url = names.HOME_URLS["homeassistant"]
    else:
        nc_url = f"https://{env.get('NEXTCLOUD_TRUSTED_DOMAINS', '')}"
        ha_url = f"https://{env.get('HA_TRUSTED_DOMAINS', '')}"
    return render_template(
        "dashboard.html",
        deployment_mode=deployment_mode,
        nc_url=nc_url,
        ha_url=ha_url,
        has_gpu=has_gpu(),
        password_rule=recovery.NEW_PASSWORD_RULE,
    )


HEALTH_FILE = "/var/lib/homebrain/health.json"

@app.route("/api/health")
def health_status():
    """Latest health-check report, written by scripts/healthcheck.py from the
    homebrain-health.timer. Drives the dashboard banner; the Telegram push
    is handled by the checker itself."""
    try:
        with open(HEALTH_FILE) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return jsonify({"overall": "unknown", "checks": [], "stale": True})
    # A stale report (timer dead > 2h) is itself a signal — surface it.
    if time.time() - data.get("ts", 0) > 2 * 3600:
        data["overall"] = "unknown"
        data["stale"] = True
    # health.json is up to 30 minutes old. Saving a schedule writes the timer
    # immediately, so this snapshot can keep warning "not set up" after it is.
    if os.path.exists(BACKUP_CRON_FILE) or os.path.exists(BACKUP_TIMER_FILE):
        data["checks"] = [
            c for c in (data.get("checks") or [])
            if not (c.get("id") == "backup" and "not set up" in c.get("summary", ""))
        ]
    return jsonify(data)


# --- Routes: API Status ---
@app.route("/api/status")
def system_status():
    services = {
        "nextcloud": "stopped",
        "db": "stopped",
        "homeassistant": "stopped",
        "vaultwarden": "stopped",
        "caddy": "stopped",
    }
    try:
        # Docker Services Check
        compose_cmd = ["docker", "compose", "-f", COMPOSE_FILE, "--env-file", ENV_FILE]
        if os.path.exists(OVERRIDE_FILE):
            compose_cmd += ["-f", OVERRIDE_FILE]
        compose_cmd += ["ps", "--format", "{{.Service}}:{{.State}}:{{.Health}}"]

        out = subprocess.check_output(compose_cmd).decode()

        for line in out.splitlines():
            parts = line.split(":")
            if len(parts) >= 2:
                svc = parts[0]
                state = parts[1]
                health = parts[2] if len(parts) > 2 else ""

                status = "running" if "running" in state else "stopped"
                if "unhealthy" in health:
                    status = "unhealthy"
                elif "starting" in health:
                    status = "starting"

                if svc in services:
                    services[svc] = status

        # Maintenance Mode Check
        try:
            m_check = subprocess.check_output(
                ["docker", "compose", "-f", COMPOSE_FILE, "exec", "-u", "www-data",
                 "nextcloud", "php", "occ", "maintenance:mode"],
            ).decode()
            services["maintenance_mode"] = (
                "enabled" if "enabled" in m_check else "disabled"
            )
        except:
            services["maintenance_mode"] = "unknown"

        # System Resources Stats (CPU/RAM/Root Disk)
        try:
            # CPU load
            def get_cpu_times():
                with open('/proc/stat') as f:
                    line = f.readline().strip()
                    fields = line.split()[1:]  # user nice system idle ...
                    return [int(x) for x in fields[:4]]  # user, nice, system, idle

            times1 = get_cpu_times()
            time.sleep(0.5)
            times2 = get_cpu_times()

            deltas = [t2 - t1 for t1, t2 in zip(times1, times2)]
            total_delta = sum(deltas)
            if total_delta == 0:
                cpu_load = 0.0
            else:
                idle_delta = deltas[3]
                used = total_delta - idle_delta
                cpu_load = round(100.0 * used / total_delta, 1)
            services["cpu_load"] = cpu_load
            cpu_temp = get_cpu_temp()
            if cpu_temp is not None:
                services["cpu_temp"] = cpu_temp

            # RAM
            # Because we used quoted EOF, $2 and $3 are preserved literally for awk here:
            mem_line = next(
                line for line in subprocess.check_output(["free", "-m"]).decode().splitlines()
                if line.startswith("Mem:")
            ).split()
            mem_info = mem_line[1:3]  # total, used
            if len(mem_info) == 2:
                total_mem = int(mem_info[0])
                used_mem = int(mem_info[1])
                services["ram_percent"] = round((used_mem / total_mem) * 100, 1)
                services["ram_text"] = f"{used_mem}MB / {total_mem}MB"

            # Root Disk
            total, used, free = shutil.disk_usage("/")
            services["root_total_gb"] = round(total / (1024**3), 1)
            services["root_free_gb"] = round(free / (1024**3), 1)
            services["root_percent"] = round((used / total) * 100, 1)

        except Exception as e:
            services["sys_error"] = str(e)

    except Exception as e:
        return jsonify({"error": str(e)}), 500

    if has_gpu():
        services["gpu"] = get_gpu_stats()

    return jsonify(services)

@app.route("/api/logs/<log_target>")
def get_logs(log_target):
    # The agent's own activity, merged across the five MCP audit logs.
    if log_target == "agent-audit":
        return read_agent_audit()

    # If target is a systemd service, read from journal
    if log_target in JOURNAL_SERVICES:
        try:
            cmd = [
                "journalctl", *journal_match(log_target),
                "-n", "200", "--no-pager", "--output=short-iso"
            ]
            output = subprocess.check_output(cmd, stderr=subprocess.STDOUT, timeout=10).decode("utf-8", errors="replace")
        except subprocess.CalledProcessError as e:
            output = e.output.decode("utf-8", errors="replace")
        except Exception as e:
            output = f"[Error reading journal for {log_target}: {e}]"
        return output

    # If target is in our known file list, read the file
    if log_target in LOG_FILES:
        filepath = LOG_FILES[log_target]
        if os.path.exists(filepath):
            return subprocess.check_output(["tail", "-n", "100", filepath]).decode()
        return "Log file empty or not found."

    # Otherwise, assume it is a docker service name
    try:
        # Security: Allow only alphanumeric service names
        if not log_target.isalnum():
            return "Invalid service name."

        # Use docker compose logs
        cmd_list = ["docker", "compose", "-f", COMPOSE_FILE, "logs", "--tail=100", log_target]
        output = subprocess.check_output(
            cmd_list, stderr=subprocess.STDOUT
        ).decode()
        return output
    except subprocess.CalledProcessError:
        return "Failed to fetch docker logs. Service might not be running."
    except Exception as e:
        return f"Error: {str(e)}"
    
@app.route("/api/logs/client", methods=["POST"])
@limiter.limit("20 per minute") # Prevent client loops from DDOSing logs
def client_log():
    """Receives logs/errors from the frontend dashboard."""
    data = request.json
    level = data.get("level", "INFO").upper()
    message = data.get("message", "No message")
    
    # Sanitize inputs
    if level not in ["INFO", "WARNING", "ERROR", "DEBUG"]:
        level = "INFO"
    
    # Log to the main manager log
    logging.log(getattr(logging, level), f"[Frontend] {message}")
    return jsonify({"status": "ok"})

# --- Routes: Drives & Storage ---
@app.route("/api/drives")
def list_drives():
    try:
        root_dev = (
            subprocess.check_output(["findmnt", "-n", "-o", "SOURCE", "/"])
            .decode()
            .strip()
        )
        # Layer 1: Robustly strip partition suffix to get the whole-disk name.
        # re.sub handles NVMe (nvme0n1p7→nvme0n1), SATA (sda3→sda), eMMC (mmcblk0p1→mmcblk0).
        root_disk = re.sub(r'p?\d+$', '', root_dev)

        # Include children (partitions) so we can inspect their mount points.
        # TRAN exposes the bus transport — "usb", "sata", "nvme", etc. The
        # `rm` (removable) bit alone is unreliable: many USB SSD enclosures
        # (P3-1TB, Samsung T5/T7, etc.) report rm=0 because the underlying
        # SATA controller doesn't advertise removable media. TRAN=usb is
        # the truthful signal for an externally-attached drive.
        output = subprocess.check_output(
            ["lsblk", "-J", "-o", "NAME,SIZE,TYPE,MODEL,RM,MOUNTPOINT,TRAN"]
        ).decode()
        data = json.loads(output)

        # Check explicit mount points for backup and for the Nextcloud data
        # drive, so neither is offered up for reformatting.
        def mount_source(path):
            try:
                # Returns e.g. /dev/sda1
                return (
                    subprocess.check_output(["findmnt", "-n", "-o", "SOURCE", path])
                    .decode()
                    .strip()
                )
            except Exception:
                return ""  # not mounted

        backup_mount_source = mount_source(BACKUP_DIR)
        nc_data_source = mount_source(
            get_env_config().get("NEXTCLOUD_DATA_DIR") or "/home/homebrain/nextcloud-data"
        )

        system_mounts = {'/', '/boot', '/boot/efi', '/opt/homebrain'}

        candidates = []
        for dev in data["blockdevices"]:
            dev_name = f"/dev/{dev['name']}"

            # Filter out system pseudo-devices (zram, loop, ram)
            if dev["type"] != "disk":
                continue
            if dev_name.startswith("/dev/zram") or dev_name.startswith("/dev/loop") or dev_name.startswith("/dev/ram"):
                continue

            # Layer 2: Accept a drive if EITHER it advertises removable
            # (rm bit set) OR it is attached via USB transport. The rm
            # bit is unreliable on USB SSD enclosures that wrap SATA —
            # they report rm=0 because the underlying SATA controller
            # doesn't advertise removable media. The transport type is
            # set by the kernel based on the bus and is reliable.
            # Older util-linux (<2.37) emits `rm` as a string ("0"/"1");
            # newer versions emit a JSON bool. Accept both.
            rm = dev.get("rm")
            tran = dev.get("tran") or ""
            is_removable = rm in (True, 1, "1")
            is_usb = tran.lower() == "usb"
            if not (is_removable or is_usb):
                continue

            # Layer 1 (continued): Skip the disk that contains the root filesystem.
            if dev_name == root_disk or root_disk.startswith(dev_name):
                continue

            # Layer 3: Skip any disk whose partitions host critical system mount points.
            # Belt-and-suspenders safety net in case RM or name matching ever misses.
            child_mounts = {c.get("mountpoint") for c in dev.get("children", []) if c.get("mountpoint")}
            if child_mounts & system_mounts:
                continue

            # Robust check: Is this drive (or a partition on it) mounted at /mnt/backup?
            is_backup = False
            if backup_mount_source and dev_name in backup_mount_source:
                is_backup = True

            candidates.append(
                {
                    "path": dev_name,
                    "size": dev["size"],
                    "model": dev.get("model", "Unknown"),
                    "is_backup": is_backup,
                    "is_nextcloud_data": bool(
                        nc_data_source and dev_name in nc_data_source
                    ),
                }
            )

        return jsonify(candidates)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/drives/format", methods=["POST"])
@limiter.limit("3 per minute")
def format_drive():
    if task_running():
        return jsonify({"error": "Task running"}), 409

    drive_path = request.json.get("path")
    if not drive_path or "mmcblk" in drive_path:
        return jsonify({"error": "Invalid drive"}), 400

    # Quote drive path to prevent command injection
    safe_path = shlex.quote(drive_path)
    # Use && so any failed step aborts the chain (mkfs, blkid, mount). udevadm settle
    # ensures the kernel has published the new UUID before we read it.
    cmd = (
        f"set -e; "
        f"umount {safe_path}* 2>/dev/null || true; "
        f"wipefs -a {safe_path} && "
        f"mkfs.ext4 -F -L 'NextcloudBackup' {safe_path} && "
        f"udevadm settle && "
        f"mkdir -p {BACKUP_DIR} && "
        f"UUID=$(blkid -o value -s UUID {safe_path}) && "
        f'[ -n "$UUID" ] && '
        f"sed -i '\\|{BACKUP_DIR}|d' /etc/fstab && "
        f'echo "UUID=$UUID {BACKUP_DIR} ext4 defaults,nofail 0 2" >> /etc/fstab && '
        f"mount -a"
    )

    if not start_background_task("Format Drive", cmd, "setup"):
        return jsonify({"error": "Task running"}), 409
    return jsonify({"status": "started"})


NC_DATA_DEFAULT = "/home/homebrain/nextcloud-data"
MODELS_DIR = os.path.join(os.environ.get("HOMEBRAIN_HOME", "/home/homebrain"), "models")


def models_on_disk():
    """Every model file actually downloaded, largest first.

    A directory listing, not a catalog lookup. Switching models keeps the old
    one on purpose (utilities.sh: "kept on disk for faster switching"), and the
    catalog has shrunk since — so the files taking the space are exactly the
    ones the catalog can no longer name. Asking the catalog would hide them,
    which is how a box ends up 307 GB deep with nothing to show for it.
    """
    out = []
    try:
        with os.scandir(MODELS_DIR) as entries:
            for e in entries:
                if e.is_file() and e.name.endswith(".gguf"):
                    out.append({"filename": e.name,
                                "size_gb": round(e.stat().st_size / (1024**3), 1)})
    except OSError:
        return []
    return sorted(out, key=lambda m: -m["size_gb"])


def model_files_in_use():
    """The loaded model's file and its sidecars on this platform.

    A vision projector or per-layer table is passed to llama-server by path
    (--mmproj, --ple). Deleting one while its model is selected leaves a unit
    that fails at the next restart, so the dashboard treats them as in use.
    Same profile lookup as setup_llama_server: tag-driver key, then the tag.
    """
    active = get_env_config().get("AI_MODEL_FILENAME", "")
    names = {active} if active else set()
    try:
        with open(os.path.join(INSTALL_DIR, "config", "platform_models.json")) as f:
            models = json.load(f).get("models", [])
    except (OSError, ValueError):
        return names
    model = next((m for m in models if m.get("filename") == active), None)
    if model:
        plat = get_platform()
        tag = plat.get("platform_tag") or ""
        profiles = model.get("profiles") or {}
        prof = profiles.get(f"{tag}-{plat.get('gpu_driver') or 'none'}") or profiles.get(tag) or {}
        for key in ("mmproj_filename", "ple_filename"):
            if prof.get(key) or model.get(key):
                names.add(prof.get(key) or model.get(key))
    return names


@app.route("/api/system/storage")
def system_storage():
    """The disk everything lands on when it has nowhere else to go.

    Deliberately does not measure the Nextcloud data directory: that is tens
    of thousands of files and `du` on it would block the request. The models
    directory is flat and a stat per file, so it is free.
    """
    try:
        total, used, _ = shutil.disk_usage("/")
    except OSError as e:
        return jsonify({"error": str(e)}), 500

    models = models_on_disk()
    return jsonify({
        "used_gb": round(used / (1024**3), 1),
        "total_gb": round(total / (1024**3), 1),
        "percent": round((used / total) * 100, 1),
        "models_gb": round(sum(m["size_gb"] for m in models), 1),
        "models_count": len(models),
    })


@app.route("/api/nextcloud/storage")
def nextcloud_storage():
    """Where the user's files live, and how much room is left there."""
    path = get_env_config().get("NEXTCLOUD_DATA_DIR") or NC_DATA_DEFAULT
    external = os.path.ismount(path)
    info = {"path": path, "external": external}

    # A data directory that was moved to a drive and is no longer a mount point
    # means the drive is gone. Reporting disk usage here would measure the
    # empty mountpoint's parent — the root disk — and tell the owner their
    # files are fine and on the internal disk while Nextcloud 503s behind it.
    if not external and path != NC_DATA_DEFAULT:
        info["missing"] = True
        return jsonify(info)

    try:
        total, used, _ = shutil.disk_usage(path)
        info["used_gb"] = round(used / (1024**3), 1)
        info["total_gb"] = round(total / (1024**3), 1)
        info["percent"] = round((used / total) * 100, 1)
    except OSError as e:
        info["error"] = str(e)
    return jsonify(info)


@app.route("/api/drives/nextcloud-data", methods=["POST"])
@limiter.limit("3 per minute")
def move_nextcloud_data():
    if task_running():
        return jsonify({"error": "Task running"}), 409

    body = request.json or {}
    if body.get("internal"):
        arg = "--internal"
    else:
        drive_path = body.get("path")
        if not drive_path or "mmcblk" in drive_path:
            return jsonify({"error": "Invalid drive"}), 400
        arg = drive_path

    # Every other pre-flight (root disk, backup drive, capacity, a drive that
    # already holds someone else's library) lives in the script, which is also
    # reachable from a shell and must refuse there too.
    cmd = (f"bash {shlex.quote(SCRIPT_MOVE_NC_DATA)} {shlex.quote(arg)} "
           f">> {LOG_FILES['storage']} 2>&1")
    if not start_background_task("Move Nextcloud Data", cmd, "storage"):
        return jsonify({"error": "Task running"}), 409
    return jsonify({"status": "started"})


# --- Routes: Backup Config & Stats ---
@app.route("/api/backup/stats")
def backup_stats():
    target = backup_storage_dir()
    internal = backup_storage_internal()
    if not internal and not os.path.ismount(target):
        return jsonify({"mounted": False, "internal": False,
                        "free_gb": 0, "total_gb": 0, "percent": 0})
    try:
        os.makedirs(target, exist_ok=True)
        total, used, free = shutil.disk_usage(target)
        return jsonify(
            {
                "mounted": True,
                "internal": internal,
                "free_gb": round(free / (1024**3), 2),
                "total_gb": round(total / (1024**3), 2),
                "used_gb": round(used / (1024**3), 2),
                "percent": round((used / total) * 100, 1),
            }
        )
    except:
        return jsonify({"mounted": False, "internal": internal, "error": "Disk check failed"})


@app.route("/api/backup/internal", methods=["POST"])
@limiter.limit("5 per minute")
def backup_internal():
    enabled = bool(request.json.get("enabled"))
    if enabled and os.path.ismount(BACKUP_DIR):
        return jsonify({"error": "A backup drive is connected — use that instead"}), 400
    if enabled:
        update_env_var("BACKUP_INTERNAL", "true")
        update_env_var("BACKUP_MOUNTDIR", INTERNAL_BACKUP_DIR)
    else:
        update_env_var("BACKUP_INTERNAL", "false")
        update_env_var("BACKUP_MOUNTDIR", "/mnt/backup")
    return jsonify({"status": "success"})


def apply_backup_schedule(retention, hour, minute, day_week, day_month):
    """Write schedule env keys and enable the systemd timer. Returns (dict, status)."""
    try:
        if not (0 <= int(minute) <= 59) or not (0 <= int(hour) <= 23):
            raise ValueError("Invalid time format")
        if day_month != "*" and not (1 <= int(day_month) <= 31):
            raise ValueError("Invalid day of month")
        if day_week != "*" and not (0 <= int(day_week) <= 6):
            raise ValueError("Invalid day of week")
    except ValueError as e:
        return {"error": str(e)}, 400

    update_env_var("BACKUP_RETENTION", str(retention))
    update_env_var("BACKUP_HOUR", str(hour))
    update_env_var("BACKUP_MINUTE", str(minute))
    update_env_var("BACKUP_DAY_WEEK", str(day_week))
    update_env_var("BACKUP_DAY_MONTH", str(day_month))

    try:
        subprocess.run(
            ["bash", SCRIPT_UTILITIES, "backup_timer"],
            check=True, capture_output=True, text=True, timeout=30,
        )
        return {"status": "success"}, 200
    except subprocess.CalledProcessError as e:
        logging.error(f"backup_timer failed: {e.stderr}")
        return {"error": "Failed to apply backup schedule"}, 500
    except Exception as e:
        return {"error": str(e)}, 500


@app.route("/api/backup/config", methods=["GET", "POST"])
@limiter.limit("10 per minute")
def backup_config():
    if request.method == "GET":
        env = get_env_config()
        return jsonify(
            {
                "retention": env.get("BACKUP_RETENTION", "8"),
                "hour": env.get("BACKUP_HOUR", "3"),
                "minute": env.get("BACKUP_MINUTE", "0"),
                "day_week": env.get("BACKUP_DAY_WEEK", "*"),
                "day_month": env.get("BACKUP_DAY_MONTH", "*"),
            }
        )

    data = request.json or {}
    body, code = apply_backup_schedule(
        data.get("retention", "8"),
        data.get("hour", "3"),
        data.get("minute", "0"),
        data.get("day_week", "*"),
        data.get("day_month", "*"),
    )
    return jsonify(body), code


@app.route("/api/backup/offsite", methods=["GET", "POST"])
@limiter.limit("10 per minute")
def backup_offsite():
    if request.method == "GET":
        env = get_env_config()
        try:
            keep = int(env.get("OFFSITE_KEEP", "3"))
            if not 1 <= keep <= 8:
                keep = 3
        except (TypeError, ValueError):
            keep = 3
        return jsonify(
            {
                "enabled": env.get("OFFSITE_ENABLED", "false") == "true",
                "type": env.get("OFFSITE_TYPE", ""),
                "host": env.get("OFFSITE_HOST", ""),
                "user": env.get("OFFSITE_USER", ""),
                "has_pass": bool(env.get("OFFSITE_PASS", "")),
                "path": env.get("OFFSITE_PATH", ""),
                "keep": keep,
            }
        )

    data = request.json or {}
    enabled = bool(data.get("enabled"))
    remote_type = data.get("type", "")
    host = data.get("host", "").strip()
    user = data.get("user", "").strip()
    password = data.get("pass", "")
    path = data.get("path", "").strip()

    if enabled:
        if remote_type not in ["sftp", "webdav", "s3"]:
            return jsonify({"error": "Invalid remote type"}), 400
        if not host:
            return jsonify({"error": "Host is required"}), 400

    # Omitted on the wizard's credential save — only rewrite when the
    # dashboard actually sent a value, or listing archives would reset it.
    if "keep" in data:
        try:
            keep_n = int(data.get("keep"))
            if not 1 <= keep_n <= 8:
                raise ValueError("keep")
        except (TypeError, ValueError):
            return jsonify({"error": "Off-site copies to keep must be between 1 and 8"}), 400
        update_env_var("OFFSITE_KEEP", str(keep_n))

    update_env_var("OFFSITE_ENABLED", "true" if enabled else "false")
    update_env_var("OFFSITE_TYPE", remote_type)
    update_env_var("OFFSITE_HOST", host)
    update_env_var("OFFSITE_USER", user)
    if password:  # an empty field means "keep the saved password"
        update_env_var("OFFSITE_PASS", password)
    update_env_var("OFFSITE_PATH", path)

    if enabled:
        # Not apt: Ubuntu ships rclone 1.60 (2022), which cannot chunk uploads
        # to Nextcloud and so fails every multi-GB archive with a 413 from the
        # receiving Apache — leaving an off-site copy that holds the small
        # system snapshots and none of the user's files. ensure_rclone installs
        # the pinned build whenever another version is present.
        try:
            r = subprocess.run(
                ["bash", SCRIPT_UTILITIES, "ensure_rclone"],
                capture_output=True, text=True, timeout=300,
            )
            if r.returncode != 0 and not shutil.which("rclone"):
                return jsonify({"error": "Could not install rclone"}), 500
        except Exception:
            return jsonify({"error": "Could not install rclone"}), 500
    return jsonify({"status": "success"})


@app.route("/api/backup/offsite/test", methods=["POST"])
@limiter.limit("5 per minute")
def backup_offsite_test():
    try:
        result = subprocess.run(
            ["bash", SCRIPT_UTILITIES, "offsite_test"],
            capture_output=True, text=True, timeout=60,
        )
    except subprocess.TimeoutExpired:
        return jsonify({"error": "Connection test timed out"}), 500
    if result.returncode != 0:
        lines = (result.stderr or result.stdout or "").strip().splitlines()
        msg = lines[-1].removeprefix("[ERROR] ") if lines else "Connection test failed"
        return jsonify({"error": msg}), 400
    return jsonify({"status": "success"})


def offsite_is_syncing():
    """True if a mirror (scheduled, resumed, or just-triggered) is running.

    Reads the PID file common.sh:offsite_mirror publishes. Deliberately does
    NOT probe the mirror's lock file: testing that with a real flock means
    briefly holding it, and a mirror starting inside that window would find it
    taken, log "already running" and return success — the act of displaying
    status would silently skip an off-site copy. Read-only here, so a status
    poll can never influence a backup.

    The PID is checked for liveness because a killed mirror cannot clean up
    after itself. Its /var/run home is tmpfs, so a reboot mid-mirror clears
    the file rather than leaving a permanent phantom "syncing".
    """
    try:
        with open("/var/run/homebrain-offsite.running") as f:
            pid = int(f.read().strip())
    except (OSError, ValueError):
        return False
    return os.path.isdir(f"/proc/{pid}")


# rclone --stats-one-line, as common.sh:offsite_sync configures it:
#   2026/08/12 20:28:10 NOTICE:  54.686 GiB / 97.608 GiB, 56%, 4.047 MiB/s, ETA 3h1m1s
# Sizes and speed are kept as rclone formatted them — re-deriving human units
# from bytes here would be a second implementation of something already on the
# line. ETA is \S+ because rclone writes "-" when it cannot estimate one.
_OFFSITE_STATS_RE = re.compile(
    r"^(\d{4}/\d{2}/\d{2} \d{2}:\d{2}:\d{2}) NOTICE:\s+"
    r"([\d.]+ \S+) / ([\d.]+ \S+), (\d+)%, ([\d.]+ \S+/s), ETA (\S+)"
)


def offsite_progress(started_at):
    """How far the running mirror has got, from rclone's own stats lines.

    There is no cheaper source: rclone reports progress only to its log, and
    giving it an --rc port to query would mean a listening socket and
    credentials for one number on one page.

    `started_at` is when the current mirror began. Stats lines from previous
    runs stay in the log forever (nothing rotates it), so without that fence a
    mirror in its first minute — before rclone has written any line of its own
    — would show last week's percentage as if it were live. Returns None until
    this run has actually reported something.
    """
    try:
        with open(f"{LOG_DIR}/backup.log", "rb") as f:
            f.seek(0, os.SEEK_END)
            start = max(0, f.tell() - 65536)
            f.seek(start)
            lines = f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return None
    if start and lines:
        lines.pop(0)  # first line of a mid-file read is a fragment
    for line in reversed(lines):
        m = _OFFSITE_STATS_RE.match(line.strip())
        if not m:
            continue
        try:
            when = datetime.strptime(m.group(1), "%Y/%m/%d %H:%M:%S").timestamp()
        except ValueError:
            return None
        if when < started_at:
            return None
        return {
            "done": m.group(2), "total": m.group(3),
            "percent": int(m.group(4)),
            "speed": m.group(5),
            "eta": None if m.group(6) == "-" else m.group(6),
        }
    return None


@app.route("/api/backup/offsite/status")
@limiter.limit("30 per minute")
def backup_offsite_status():
    """Last-mirror outcome, live progress, and what is on the remote, for the
    dashboard's Off-site Copy status line. Cheap: a PID probe plus two small
    local file reads — no rclone invocation, so this is safe to poll. The
    inventory is whatever the last mirror recorded (common.sh:offsite_inventory)
    for that reason.
    """
    env = get_env_config()
    if env.get("OFFSITE_ENABLED", "false") != "true":
        return jsonify({"configured": False})
    state = {}
    try:
        with open("/var/lib/homebrain/offsite.json") as f:
            state = json.load(f)
    except (OSError, ValueError):
        pass
    syncing = offsite_is_syncing()
    progress = None
    if syncing:
        try:
            progress = offsite_progress(os.path.getmtime("/var/run/homebrain-offsite.running"))
        except OSError:
            pass  # mirror finished between the probe and here
    return jsonify({
        "configured": True,
        "syncing": syncing,
        "progress": progress,
        "inventory": state.get("inventory"),
        "last_sync_ts": state.get("ts"),
        "last_sync_ok": state.get("ok"),
    })


@app.route("/api/backup/replica", methods=["GET", "POST"])
@limiter.limit("10 per minute")
def backup_replica():
    nc_domain = get_env_config().get("NEXTCLOUD_TRUSTED_DOMAINS", "")
    url = f"https://{nc_domain}/remote.php/dav/files/replica" if nc_domain else ""

    if request.method == "GET":
        result = subprocess.run(
            ["bash", SCRIPT_UTILITIES, "replica_status"],
            capture_output=True, text=True, timeout=30,
        )
        out = result.stdout.strip().splitlines()[-1] if result.stdout.strip() else ""
        if result.returncode != 0:
            return jsonify({"error": "Could not read replica status"}), 500
        if out.startswith("enabled"):
            used = out.split("used=", 1)[1] if "used=" in out else "?"
            return jsonify({"enabled": True, "url": url, "user": "replica", "used": used})
        return jsonify({"enabled": False})

    action = request.json.get("action", "")
    if action == "enable":
        result = subprocess.run(
            ["bash", SCRIPT_UTILITIES, "replica_enable"],
            capture_output=True, text=True, timeout=60,
        )
        # The password is shown once to be copied into the sending box's
        # Off-site form — it is never stored on this box.
        for line in result.stdout.splitlines():
            if line.startswith("REPLICA_PASS="):
                return jsonify({"status": "success", "url": url, "user": "replica",
                                "pass": line.split("=", 1)[1]})
        return jsonify({"error": "Could not enable the replica account"}), 500
    if action == "disable":
        result = subprocess.run(
            ["bash", SCRIPT_UTILITIES, "replica_disable"],
            capture_output=True, text=True, timeout=60,
        )
        if result.returncode != 0:
            return jsonify({"error": "Could not remove the replica account"}), 500
        return jsonify({"status": "success"})
    return jsonify({"error": "Invalid action"}), 400


# --- Routes: Backup & Restore Execution ---
@app.route("/api/backup/now", methods=["POST"])
@limiter.limit("3 per minute")
def trigger_backup():
    # Checked before the shared slot. A timer-started backup holds the lock
    # without ever claiming that slot, so "Task running" never fired and the
    # script died an instant later with a generic "check logs".
    if backup_is_running():
        return jsonify({"error": "A backup is already running."}), 409
    if task_running():
        return jsonify({"error": "Task running"}), 409

    # 'full' = Database + NC Data + NC Config + HA Config
    # 'data_only' = NC Data + HA Config (No Database, No NC Config)
    strategy = request.json.get("strategy", "full")

    # Validate strategy
    if strategy not in ["full", "data_only"]:
        return jsonify({"error": "Invalid strategy"}), 400

    # We delegate strictly to the bash script to ensure locking and consistent logic
    # Quote the strategy argument
    cmd = f"bash {SCRIPT_BACKUP} --strategy {shlex.quote(strategy)} >> {LOG_FILES['backup']} 2>&1"

    label = "Full System Backup" if strategy == "full" else "Data-Only Backup"
    
    if not start_background_task(label, cmd, "backup"):
        return jsonify({"error": "Task running"}), 409
    return jsonify({"status": "started"})


def backup_epoch():
    """Epoch of the last master-password rotation, or 0.

    Legacy (pre-HBK1) archives older than this need the previous master
    password. Dual-wrapped HBK1 archives also open with the recovery phrase.
    Written by rotate_master_password.sh.
    """
    try:
        with open("/var/lib/homebrain/backup_epoch.json") as f:
            return float(json.load(f).get("ts", 0))
    except Exception:
        return 0


def archive_unlock(path, encrypted, live_recovery_salt=""):
    """How this file can be opened: plain | legacy | master | master_or_phrase.

    A recovery wrap only counts if it belongs to the phrase the owner actually
    holds. Regenerating rewraps local archives, but any archive whose master
    wrap could not be opened at that moment (one sealed under a since-rotated
    master password) keeps a wrap for the retired phrase. Its salt no longer
    matches .env, so report it master-only and let the rotation-epoch rule flag
    it — otherwise the dashboard promises a phrase unlock that cannot work.
    """
    if not encrypted:
        return "plain"
    try:
        import backup_crypto
        info = backup_crypto.inspect_archive(path)
        unlock = info.get("unlock") or "legacy"
        if (unlock == "master_or_phrase" and live_recovery_salt
                and info.get("recovery_salt") != live_recovery_salt):
            return "master"
        return unlock
    except Exception:
        return "legacy"


def _rewrap_local_archives(master_password, recovery_key, recovery_salt):
    """Rewrite HBK1 recovery wraps after a phrase regenerate. Best-effort.

    Each rewrap runs as a SUBPROCESS, not an in-process call. gunicorn serves
    this app on gevent workers, where threading.Thread is a greenlet and plain
    file I/O is not a yield point — rewrapping even four 64 MB archives
    in-process pins the worker until gunicorn SIGKILLs it (measured on the RPi4
    test box: WORKER TIMEOUT, request never answered). Waiting on a child does
    yield, so the request that started this has long since returned.

    Secrets cross the boundary in 0600 files, the same way
    _launch_master_rotation hands over a password — never on argv.
    """
    if not (master_password and recovery_key and recovery_salt):
        return
    try:
        import sys
        import backup_crypto
    except Exception as e:
        logging.warning("backup_crypto unavailable; skip archive rewrap: %s", e)
        return
    # Header reads are a few hundred bytes each, so the legacy filter is safe
    # to do here; only the whole-file rewrite goes out of process.
    targets = []
    for directory in backup_search_dirs():
        try:
            names = os.listdir(directory)
        except OSError:
            continue
        for name in sorted(names):
            if not name.endswith(".tar.gz.gpg"):
                continue
            path = os.path.join(directory, name)
            try:
                if backup_crypto.inspect_archive(path).get("format") == "hbk1":
                    targets.append(path)
            except Exception as e:
                logging.warning("Could not inspect %s: %s", path, e)
    if not targets:
        return
    tmpdir = tempfile.mkdtemp(prefix="hb_rewrap_")
    try:
        handoff = {}
        for key, value in (("master", master_password),
                           ("rk", recovery_key), ("rs", recovery_salt)):
            handoff[key] = os.path.join(tmpdir, key)
            fd = os.open(handoff[key], os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                os.write(fd, value.encode("utf-8"))
            finally:
                os.close(fd)
        for path in targets:
            r = subprocess.run(
                [sys.executable, backup_crypto.__file__, "rewrap", "--archive", path,
                 "--master-file", handoff["master"],
                 "--recovery-key-file", handoff["rk"],
                 "--recovery-salt-file", handoff["rs"]],
                capture_output=True, text=True)
            if r.returncode != 0:
                logging.warning("Could not rewrap %s: %s", path, (r.stderr or "").strip())
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


@app.route("/api/backups/list")
def list_backups():
    backups = []
    epoch = backup_epoch()
    live_salt = get_env_config().get("RECOVERY_BACKUP_SALT", "")
    seen = set()
    for storage in backup_search_dirs():
        for f in os.listdir(storage):
            if f in seen:
                continue
            if f.endswith(".tar.gz") or f.endswith(".tar.gz.gpg"):
                path = os.path.join(storage, f)
                seen.add(f)
                try:
                    size = os.path.getsize(path) / (1024 * 1024)
                    # Infer type from filename injected by backup.sh
                    if "data_only" in f:
                        btype = "Data Only"
                    elif "_system_" in f:
                        btype = "System snapshot"
                    else:
                        btype = "Full System"
                    encrypted = f.endswith(".gpg")
                    unlock = archive_unlock(path, encrypted, live_salt)
                    stale = bool(
                        encrypted and epoch
                        and os.path.getmtime(path) < epoch
                        and unlock in ("legacy", "master"))
                    backups.append({"name": f, "size": f"{size:.2f} MB",
                                    "type": btype,
                                    "encrypted": encrypted,
                                    "unlock": unlock,
                                    "needs_old_passphrase": stale})
                except:
                    pass
    backups.sort(key=lambda x: x["name"], reverse=True)
    return jsonify(backups)


def _backup_drive_mounted():
    """True only if something is really mounted at BACKUP_DIR.

    `mount` exits 0 with the device absent when the fstab entry carries
    `nofail` — which both drive-setup paths write — so the exit code proves
    nothing and the question has to be asked separately.
    """
    return subprocess.run(["mountpoint", "-q", BACKUP_DIR]).returncode == 0


def _candidate_backup_partitions():
    """Attached data partitions that could be somebody's backup drive."""
    try:
        root_dev = subprocess.check_output(
            ["findmnt", "-n", "-o", "SOURCE", "/"]).decode().strip()
        root_disk = re.sub(r"p?\d+$", "", root_dev)
        out = subprocess.check_output(
            ["lsblk", "-J", "-o", "PATH,TYPE,FSTYPE,MOUNTPOINT,UUID"]).decode()
    except Exception as e:
        logging.warning("Could not enumerate drives: %s", e)
        return []
    found = []

    def walk(nodes):
        for n in nodes:
            walk(n.get("children") or [])
            path = n.get("path") or ""
            if not path or path.startswith(root_disk) or "mmcblk" in path:
                continue
            if n.get("fstype") not in ("ext4", "ext3", "xfs"):
                continue
            if n.get("mountpoint"):        # already in use somewhere
                continue
            if not n.get("uuid"):
                continue
            found.append({"path": path, "fstype": n["fstype"], "uuid": n["uuid"]})

    walk(json.loads(out).get("blockdevices") or [])
    return found


def _probe_for_archives(part):
    """Mount `part` read-only for a moment; True if it holds HomeBrain archives."""
    probe = tempfile.mkdtemp(prefix="hb_probe_")
    try:
        if subprocess.run(["mount", "-o", "ro", part["path"], probe]).returncode != 0:
            return False
        try:
            return any(n.startswith("homebrain_backup") and ".tar.gz" in n
                       for n in os.listdir(probe))
        finally:
            subprocess.run(["umount", probe])
    except Exception as e:
        logging.warning("Probe of %s failed: %s", part.get("path"), e)
        return False
    finally:
        shutil.rmtree(probe, ignore_errors=True)


@app.route("/api/backups/local/scan", methods=["POST"])
@limiter.limit("10 per minute")
def scan_local_backups():
    """Find archives on a drive attached to THIS box, mounting it if needed.

    The dead-box story is "the machine is gone, I still have the drive". A
    replacement box has a fresh fstab, so nothing is mounted at BACKUP_DIR and
    backup_search_dirs() sees an empty world — which is why the setup wizard
    could previously only restore from off-site. Probe each attached data
    partition read-only, adopt the first one that actually carries archives,
    then hand back the ordinary backup list.
    """
    if not _backup_drive_mounted():
        for part in _candidate_backup_partitions():
            if not _probe_for_archives(part):
                continue
            os.makedirs(BACKUP_DIR, exist_ok=True)
            subprocess.run(["sed", "-i", f"\\|{BACKUP_DIR}|d", "/etc/fstab"])
            with open("/etc/fstab", "a") as f:
                f.write(f"UUID={part['uuid']} {BACKUP_DIR} {part['fstype']} "
                        "defaults,nofail 0 2\n")
            subprocess.run(["mount", "-a"])
            if not _backup_drive_mounted():
                logging.warning("fstab entry written for %s but it did not mount",
                                part["path"])
                continue
            logging.info("Adopted %s as the backup drive", part["path"])
            break
    return list_backups()


@app.route("/api/backups/offsite/list")
@limiter.limit("10 per minute")
def list_offsite_backups():
    """Archives sitting on the off-site remote.

    Without this the off-site copy is write-only from the dashboard's point of
    view: rclone pushed, nothing listed it, and the one scenario it exists for
    (local drive dead) needed a shell to recover from.
    """
    env = get_env_config()
    if env.get("OFFSITE_ENABLED", "false") != "true":
        return jsonify([])
    try:
        result = subprocess.run(
            ["bash", SCRIPT_UTILITIES, "offsite_list"],
            capture_output=True, text=True, timeout=60,
        )
    except subprocess.TimeoutExpired:
        return jsonify({"error": "The off-site remote did not respond."}), 504
    if result.returncode != 0:
        return jsonify({"error": "Could not list the off-site remote."}), 502

    epoch = backup_epoch()
    out = []
    try:
        for entry in json.loads(result.stdout or "[]"):
            name = entry.get("Name", "")
            if not name.endswith((".tar.gz", ".tar.gz.gpg")):
                continue
            size = entry.get("Size", 0) / (1024 * 1024)
            if "data_only" in name:
                btype = "Data Only"
            elif "_system_" in name:
                btype = "System snapshot"
            else:
                btype = "Full System"
            encrypted = name.endswith(".gpg")
            # Reading the HBK1 header would need a ranged fetch, so off-site
            # rows carry the conservative prompt (BACKUP_UNLOCK.md §3.8). The
            # rotation epoch is still free to check, and dropping it would lose
            # the only warning a pre-rotation legacy archive ever gets.
            stale = False
            if encrypted and epoch:
                try:
                    mod = datetime.fromisoformat(
                        entry.get("ModTime", "").replace("Z", "+00:00"))
                    stale = mod.timestamp() < epoch
                except Exception:
                    stale = False
            out.append({"name": name, "size": f"{size:.2f} MB", "type": btype,
                        "encrypted": encrypted,
                        "unlock": "master_or_phrase" if encrypted else "plain",
                        "needs_old_passphrase": stale,
                        "remote": True})
    except Exception as e:
        logging.warning(f"Could not parse off-site listing: {e}")
        return jsonify({"error": "Could not read the off-site listing."}), 502
    out.sort(key=lambda x: x["name"], reverse=True)
    return jsonify(out)


@app.route("/api/restore", methods=["POST"])
@limiter.limit("3 per minute")
def trigger_restore():
    if task_running():
        return jsonify({"error": "Task running"}), 409

    filename = request.json.get("filename")
    if not filename or "/" in filename:
        return jsonify({"error": "Invalid filename"}), 400

    source = (request.json.get("source") or "local").lower()
    if source not in ("local", "offsite"):
        return jsonify({"error": "Invalid source"}), 400

    # For an off-site restore restore.sh fetches the archive itself and then
    # runs the ordinary path, so the only difference here is what we hand it.
    if source == "offsite":
        target = filename
        offsite_flag = " --from-offsite"
    else:
        target = find_backup(filename)
        if not target:
            return jsonify({"error": "That archive is no longer on this box"}), 404
        offsite_flag = ""

    # Optional passphrase for encrypted archives made under a DIFFERENT master
    # password (pre-rotation or from another box). Passed via a root-only temp
    # file so the secret never appears in argv; restore.sh deletes it after
    # reading. Without it, restore.sh uses the current MASTER_PASSWORD.
    pass_env = ""
    passphrase = request.json.get("passphrase") or ""
    if passphrase:
        fd, pass_path = tempfile.mkstemp(dir=tempfile.gettempdir())
        with os.fdopen(fd, "w") as f:
            f.write(passphrase)
        os.chmod(pass_path, 0o600)
        pass_env = f"RESTORE_PASSPHRASE_FILE={shlex.quote(pass_path)} "

    # restore.sh handles auto-detection of content (HA vs NC vs DB)
    # Quote full path
    cmd = f"{pass_env}bash {SCRIPT_RESTORE} {shlex.quote(target)} --no-prompt{offsite_flag} >> {LOG_FILES['restore']} 2>&1"
    task_name = "Off-site Restore" if source == "offsite" else "System Restore"

    if not start_background_task(task_name, cmd, "restore"):
        return jsonify({"error": "Task running"}), 409
    return jsonify({"status": "started"})


@app.route('/api/openclaw/backup-status')
def openclaw_backup_status():
    """Return OpenClaw backup configuration and workspace stats."""
    openclaw_dir = os.path.join(os.environ.get("HOMEBRAIN_HOME", "/home/homebrain"), ".openclaw")
    config_path = os.path.join(openclaw_dir, "openclaw.json")
    workspace_path = os.path.join(openclaw_dir, "workspace")

    config_present = os.path.isfile(config_path)

    workspace_size_mb = None
    if os.path.isdir(workspace_path):
        try:
            result = subprocess.check_output(
                ["du", "-sm", workspace_path], stderr=subprocess.DEVNULL
            )
            workspace_size_mb = int(result.decode().split()[0])
        except Exception:
            pass

    warn_threshold = int(os.environ.get("BACKUP_OPENCLAW_SIZE_WARN_MB", "500"))

    return jsonify({
        "config_present": config_present,
        "workspace_size_mb": workspace_size_mb,
        "workspace_size_warning": (
            workspace_size_mb is not None and workspace_size_mb > warn_threshold
        ),
        "warn_threshold_mb": warn_threshold,
        "backup_workspace": os.environ.get("BACKUP_OPENCLAW_WORKSPACE", "true").lower() == "true",
        "exclude_caches": os.environ.get("BACKUP_OPENCLAW_EXCLUDE_CACHES", "false").lower() == "true",
    })


@app.route('/api/backup/openclaw-settings', methods=['POST'])
def update_openclaw_backup_settings():
    """Update OpenClaw backup settings."""
    data = request.get_json(silent=True) or {}
    if "include_workspace" in data:
        val = "true" if data["include_workspace"] else "false"
        update_env_var("BACKUP_OPENCLAW_WORKSPACE", val)
        os.environ["BACKUP_OPENCLAW_WORKSPACE"] = val
    if "exclude_caches" in data:
        val = "true" if data["exclude_caches"] else "false"
        update_env_var("BACKUP_OPENCLAW_EXCLUDE_CACHES", val)
        os.environ["BACKUP_OPENCLAW_EXCLUDE_CACHES"] = val
    return jsonify({"success": True})


# --- Routes: Remote access over the owner's private network (mesh.py) ---
def point_mesh_at(dns_name):
    """Make the box's private-network name its away-from-home address, or
    return it to local when dns_name is empty.

    One set of facts says where the apps live away from home, and everything
    downstream (Nextcloud trusted domains, Vaultwarden's DOMAIN, pairing QR
    codes, the replica URL) reads them.
    """
    dns_name = sanitize_domain(dns_name)
    on = bool(dns_name)
    update_env_var("DEPLOYMENT_MODE", "remote" if on else "local")
    update_env_var("MESH_DOMAIN", dns_name)
    update_env_var("MANAGER_DOMAIN", f"{dns_name}:{mesh.DASHBOARD[0]}" if on else "")
    update_env_var("NEXTCLOUD_TRUSTED_DOMAINS", mesh.host_port(dns_name, "nextcloud") if on else "")
    update_env_var("HA_TRUSTED_DOMAINS", mesh.host_port(dns_name, "homeassistant") if on else "")
    update_env_var("VAULT_TRUSTED_DOMAINS", dns_name)
    update_env_var("VAULT_DOMAIN", mesh.urls(dns_name)["vault"] if on else names.HOME_URLS["vault"])


def _redeploy_for_mesh(task_name):
    subprocess.run(["chmod", "+x", SCRIPT_REDEPLOY])
    cmd = f"bash {SCRIPT_REDEPLOY} >> {LOG_FILES['setup']} 2>&1"
    return start_background_task(task_name, cmd, "setup")


@app.route("/go/", defaults={"word": ""})
@app.route("/go/<word>")
def go(word):
    """http://homebrain/nc/ as Caddy hands it over: on to the app's address.

    An unknown word is the dashboard. The bare name arrives from the private
    network, and from home when the router hands out device names. The page
    opens whichever address the visitor's browser can reach.
    """
    where = names.SHORT.get(word.lower(), "dashboard")
    home = names.HOME_URLS[where]
    if is_local_mode():
        return redirect(home)
    return render_template("go.html", home=home, away=mesh.urls(get_env_config()["MESH_DOMAIN"])[where])


@app.route("/api/mesh/status")
def mesh_status():
    st = mesh.status()
    st["configured_name"] = get_env_config().get("MESH_DOMAIN", "")
    return jsonify(st)


@app.route("/api/mesh/household")
def mesh_household():
    res = mesh.household()
    return jsonify(res), (409 if res.get("error") else 200)


def _install_mesh_client():
    """Install the pinned client if needed. False when that fails."""
    try:
        return subprocess.run(["bash", SCRIPT_UTILITIES, "ensure_tailscale"],
                              capture_output=True, timeout=300).returncode == 0
    except Exception:
        return False


@app.route("/api/mesh/setup", methods=["POST"])
@limiter.limit("6 per minute")
def mesh_setup():
    """Join, publish and prepare the household with the owner's one-day key."""
    if task_running():
        return jsonify({"error": "Task running"}), 409
    if not _install_mesh_client():
        return jsonify({"error": "Could not install the private network software."}), 500
    res = mesh.setup(((request.get_json(silent=True) or {}).get("token") or "").strip())
    if res.get("error"):
        return jsonify(res), 409
    return _mesh_apply(mesh.status(), "Turn on remote access")


@app.route("/api/mesh/invite", methods=["POST"])
def mesh_invite():
    """A share link for one person, once the rules keep people to the apps."""
    if mesh.household().get("limited") is not True:
        return jsonify({"error": "The access rule is not confirmed. See Connectivity, Remote access."}), 409
    return jsonify({"link": mesh.take_invite()})


@app.route("/api/mesh/connect", methods=["POST"])
@limiter.limit("6 per minute")
def mesh_connect():
    """Install the pinned client if needed and hand back a sign-in link.

    Joins nothing by itself: the owner finishes in their own browser, with
    their own account. HomeBrain never sees a credential.
    """
    if task_running():
        return jsonify({"error": "Task running"}), 409
    if not _install_mesh_client():
        return jsonify({"error": "Could not install the private network software."}), 500
    res = mesh.connect()
    return jsonify(res), (502 if res.get("error") else 200)


@app.route("/api/mesh/publish", methods=["POST"])
@limiter.limit("6 per minute")
def mesh_publish():
    """Publish the apps on the box's private-network name.

    Publish first, write .env second: if the owner's network refuses (HTTPS
    is switched off there) the box must stay exactly as
    it was, not half-moved to an address nothing answers on.
    """
    if task_running():
        return jsonify({"error": "Task running"}), 409
    st = mesh.status()
    if st.get("state") != "running" or not st.get("dns_name"):
        return jsonify({"error": "Connect this box to your private network first."}), 409
    res = mesh.publish()
    if res.get("error"):
        return jsonify(res), 409
    return _mesh_apply(st, "Turn on remote access")


def _mesh_apply(st, task):
    """Point .env at the box's name and redeploy, unless it already is."""
    # Published under this identity: one a restored backup carried is now
    # in use or abandoned, and it is a device key lying on disk.
    try:
        os.remove(mesh.IDENTITY_FILE)
    except OSError:
        pass
    env = get_env_config()
    if (env.get("MESH_DOMAIN") == st["dns_name"] and env.get("NEXTCLOUD_TRUSTED_DOMAINS")
            == mesh.host_port(st["dns_name"], "nextcloud")):
        return jsonify({"status": "ok"})
    point_mesh_at(st["dns_name"])
    if not _redeploy_for_mesh(task):
        return jsonify({"error": "Task running"}), 409
    return jsonify({"status": "started"})


@app.route("/api/mesh/resume", methods=["POST"])
@limiter.limit("3 per minute")
def mesh_resume():
    """Resume as the device a restored backup came from.

    The owner's call, never automatic: the same key on two live boxes knocks
    both off the network.
    """
    if task_running():
        return jsonify({"error": "Task running"}), 409
    if not os.path.exists(mesh.IDENTITY_FILE):
        return jsonify({"error": "No backup identity is waiting on this box."}), 409
    if not _install_mesh_client():
        return jsonify({"error": "Could not install the private network software."}), 500
    try:
        r = subprocess.run(["bash", SCRIPT_UTILITIES, "resume_mesh_identity"],
                           capture_output=True, text=True, timeout=60)
    except Exception:
        return jsonify({"error": "Could not resume the private network."}), 500
    if r.returncode != 0:
        return jsonify({"error": "Could not resume the private network."}), 500
    st = {}
    for _ in range(15):
        st = mesh.status()
        if st.get("state") in ("running", "needs_login", "needs_approval"):
            break
        time.sleep(2)
    if st.get("state") != "running" or not st.get("dns_name"):
        # Signed out since the backup (key expired, or removed from the
        # network). The card now offers the sign-in link; nothing is published.
        return jsonify({"status": "needs_login"})
    res = mesh.publish()
    if res.get("error"):
        return jsonify(res), 409
    return _mesh_apply(st, "Resume remote access")


@app.route("/api/mesh/lock", methods=["POST"])
@limiter.limit("3 per minute")
def mesh_lock():
    res = mesh.lock_init()
    return jsonify(res), (409 if res.get("error") else 200)


@app.route("/api/mesh/sign", methods=["POST"])
@limiter.limit("20 per minute")
def mesh_sign():
    res = mesh.lock_sign((request.get_json(silent=True) or {}).get("nodekey", ""))
    return jsonify(res), (400 if res.get("error") else 200)


@app.route("/api/mesh/deny", methods=["POST"])
@limiter.limit("20 per minute")
def mesh_deny():
    res = mesh.lock_deny((request.get_json(silent=True) or {}).get("nodekey", ""))
    return jsonify(res), (400 if res.get("error") else 200)


@app.route("/api/mesh/disconnect", methods=["POST"])
@limiter.limit("3 per minute")
def mesh_disconnect():
    if task_running():
        return jsonify({"error": "Task running"}), 409
    res = mesh.disconnect()
    if res.get("error"):
        return jsonify(res), 502
    if not get_env_config().get("MESH_DOMAIN"):
        return jsonify({"status": "ok"})
    point_mesh_at("")
    if not _redeploy_for_mesh("Turn off remote access"):
        return jsonify({"error": "Task running"}), 409
    return jsonify({"status": "started"})


# --- Routes: Maintenance & Updates ---
@app.route("/api/maintenance/mode", methods=["POST"])
@limiter.limit("10 per minute")
def set_maintenance():
    mode = request.json.get("mode")
    flag = "--on" if mode == "on" else "--off"
    try:
        subprocess.check_call(
            ["docker", "compose", "-f", COMPOSE_FILE, "exec", "-u", "www-data",
             "nextcloud", "php", "occ", "maintenance:mode", flag],
        )
        return jsonify({"status": "success"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# --- Routes: Hardware / Zigbee ---
@app.route("/api/hardware/serial")
def list_serial_devices():
    try:
        # Find USB and ACM devices
        devices = []
        for dev in os.listdir("/dev"):
            if dev.startswith("ttyUSB") or dev.startswith("ttyACM"):
                devices.append(f"/dev/{dev}")
        return jsonify(devices)
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/manager/zigbee", methods=["GET", "POST"])
@limiter.limit("10 per minute")
def manage_zigbee():
    """
    GET: Returns the currently configured Zigbee device from the override file.
    POST: Updates the override file and restarts Home Assistant in the background.
    """

    # --- GET: Persistence Check ---
    if request.method == "GET":
        current_device = "none"
        if os.path.exists(OVERRIDE_FILE):
            try:
                with open(OVERRIDE_FILE, "r") as f:
                    content = f.read()
                    # Look for common serial device patterns in the mapped volume
                    if "/dev/ttyUSB0" in content: current_device = "/dev/ttyUSB0"
                    elif "/dev/ttyACM0" in content: current_device = "/dev/ttyACM0"
                    elif "/dev/ttyAMA0" in content: current_device = "/dev/ttyAMA0"
            except Exception as e:
                logging.error(f"Failed to read override file: {e}")
        return jsonify({"current": current_device})

    # --- POST: Configuration Update ---
    data = request.json
    device = data.get("device")
    valid_devices = ["/dev/ttyUSB0", "/dev/ttyACM0", "/dev/ttyAMA0", "none"]

    if device not in valid_devices:
        return jsonify({"error": "Invalid device path"}), 400

    try:
        if device == "none":
            if os.path.exists(OVERRIDE_FILE):
                os.remove(OVERRIDE_FILE)
            message = "Zigbee device removed."
        else:
            subprocess.run(["bash", SCRIPT_UTILITIES, "ha_stick", device], check=True)
            message = f"Zigbee device set to {device}."

        # Robust Restart Logic:
        # We must tell Docker to use both files if the override exists, 
        # otherwise it won't see the new mapping during the restart.
        def restart_ha():
            compose_cmd = ["docker", "compose", "-f", COMPOSE_FILE]
            if os.path.exists(OVERRIDE_FILE):
                compose_cmd.extend(["-f", OVERRIDE_FILE])
            
            # Use 'up -d' instead of 'restart' because 'up' recreates 
            # the container if the hardware mapping (config) changed.
            compose_cmd.extend(["up", "-d", "homeassistant"])
            
            logging.info(f"Executing: {' '.join(compose_cmd)}")
            subprocess.run(compose_cmd, check=False)

        # Fire and forget to keep the UI responsive
        threading.Thread(target=restart_ha, daemon=True).start()

        return jsonify({
            "status": "success",
            "message": f"{message} Home Assistant is restarting..."
        })

    except Exception as e:
        logging.error(f"Zigbee update error: {str(e)}")
        return jsonify({"error": str(e)}), 500

def os_upgrade_command(log_path):
    """Manual trigger of the same path unattended-upgrades runs nightly.

    Security origin only (distro unattended-upgrade policy), new kernel
    packages allowed, no docker compose, no apt-get upgrade of every
    installed package. `&&` so a failed apt-get cannot still report success.
    """
    safe_log = shlex.quote(log_path)
    confold = (
        "-o Dpkg::Options::=--force-confdef "
        "-o Dpkg::Options::=--force-confold"
    )
    return (
        f"echo '=== Starting OS upgrade ===' > {safe_log} && "
        "export DEBIAN_FRONTEND=noninteractive && "
        "export APT_LISTCHANGES_FRONTEND=none && "
        f"echo '[1/2] Fetching package lists...' >> {safe_log} && "
        f"apt-get update >> {safe_log} 2>&1 && "
        f"echo '[2/2] Applying security updates...' >> {safe_log} && "
        f"apt-get install -y -qq {confold} unattended-upgrades >> {safe_log} 2>&1 && "
        f"unattended-upgrade -v >> {safe_log} 2>&1 && "
        f"if [ -f /var/run/reboot-required ]; then "
        f"echo 'Restart this box to finish kernel/libc updates.' >> {safe_log}; "
        f"fi && "
        f"echo '=== Upgrade complete ===' >> {safe_log}"
    )


@app.route("/api/upgrade", methods=["POST"])
@limiter.limit("2 per minute") # Very expensive operation
def trigger_upgrade():
    if task_running():
        return jsonify({"error": "Task running"}), 409

    cmd = os_upgrade_command(LOG_FILES["setup"])
    if not start_background_task("OS Upgrade", cmd, "setup"):
        return jsonify({"error": "Task running"}), 409
    return jsonify({"status": "started"})


@app.route("/api/system/nighttime", methods=["GET", "POST"])
@limiter.limit("30 per minute")
def nighttime_config():
    return nighttime_response("status" if request.method == "GET" else "configure")


def nighttime_response(action):
    try:
        if action != "status" and not request.is_json:
            return jsonify({"error": "Send application/json."}), 415
        if action in ("configure", "confirm_test"):
            body = request.get_json(silent=True)
            if not isinstance(body, dict):
                return jsonify({"error": "A JSON object is required."}), 400
            result = getattr(nighttime, action)(body)
        else:
            result = getattr(nighttime, action)()
        return jsonify(result)
    except nighttime.NighttimeError as e:
        return jsonify({"error": str(e)}), 409
    except (OSError, ValueError, subprocess.SubprocessError):
        logging.exception("Nighttime operation failed")
        return jsonify({"error": "Nighttime could not be applied; the box will stay awake."}), 503


@app.route("/api/system/nighttime/skip", methods=["POST"])
def nighttime_skip():
    return nighttime_response("skip")


@app.route("/api/system/nighttime/test", methods=["POST"])
@limiter.limit("2 per minute")
def nighttime_test():
    return nighttime_response("test")


@app.route("/api/system/nighttime/confirm-test", methods=["POST"])
def nighttime_confirm_test():
    return nighttime_response("confirm_test")


@app.route("/api/system/reboot", methods=["POST"])
@limiter.limit("1 per 5 minutes")
def trigger_reboot():
    """Finish kernel/libc updates. Health nags; this is the button for it."""
    if task_running():
        return jsonify({"error": "Task running"}), 409
    if not claim_task({
        "status": "running",
        "message": "Restarting this box...",
        "log_type": "setup",
    }):
        return jsonify({"error": "Task running"}), 409

    def _reboot():
        time.sleep(2)
        try:
            result = subprocess.run(["systemctl", "reboot"], check=False)
            if result.returncode == 0:
                return
            write_status({
                "status": "error",
                "message": "Restart failed. The box is still up.",
                "log_type": "setup",
            })
        except Exception as e:
            write_status({
                "status": "error",
                "message": str(e),
                "log_type": "setup",
            })

    threading.Thread(target=_reboot, daemon=True).start()
    return jsonify({
        "status": "started",
        "message": "Restarting. This page will drop; wait a minute and refresh.",
    })

@app.route("/api/system/poweroff", methods=["POST"])
@limiter.limit("1 per 5 minutes")
def trigger_poweroff():
    """Clean shutdown, so the owner can cut the power without losing data."""
    if not claim_task({
        "status": "running",
        "message": "Shutting down this box...",
        "log_type": "setup",
    }):
        return jsonify({"error": "Task running"}), 409

    def _poweroff():
        time.sleep(2)
        if subprocess.run(["systemctl", "poweroff"], check=False).returncode:
            write_status({
                "status": "error",
                "message": "Shutdown failed. The box is still up.",
                "log_type": "setup",
            })

    threading.Thread(target=_poweroff, daemon=True).start()
    return jsonify({
        "status": "started",
        "message": "Shutting down. Wait until the fans stop before you cut the power.",
    })

@app.route("/api/manager/check_update", methods=["GET"])
def check_manager_update():
    channel = request.args.get("channel", "stable") # 'stable' or 'beta'
    local_ver = get_local_version()
    
    try:
        remote_ref = ""
        message = ""
        update_available = False

        if channel == "stable":
            resp = requests.get(f"{REPO_API_URL}/releases/latest", timeout=5)
            if resp.status_code == 200:
                remote_ref = resp.json().get("tag_name", "")
            update_available, message = stable_update_offer(
                local_ver.get("ref"), remote_ref)

        else: # Beta / Dev
            resp = requests.get(f"{REPO_API_URL}/commits/main", timeout=5)
            if resp.status_code == 200:
                remote_ref = (resp.json().get("sha") or "")[:7]
                # A beta ref is usually "main"; the commit says what is installed.
                if beta_ahead(local_ver.get("commit") or local_ver.get("ref"), remote_ref):
                    update_available = True
                    message = f"New Beta Commit: {remote_ref}"
                else:
                    message = f"Beta up to date ({remote_ref})"
            else:
                message = "Failed to fetch beta info."

        return jsonify({
            "available": update_available,
            "message": message,
            "current_ref": local_ver.get("ref"),
            "target_ref": remote_ref,
            "channel": channel
        })

    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/manager/update", methods=["POST"])
@limiter.limit("3 per minute")
def do_manager_update():
    if task_running():
        return jsonify({"error": "Task running"}), 409

    data = request.json
    channel = data.get("channel", "stable")
    target_ref = data.get("target_ref", "")
    if not target_ref and channel == "stable":
        # A bare {"channel":"stable"} means "latest release". Resolve the tag
        # here — defaulting to "main" hands the downgrade guard a tag→branch
        # comparison it rightly refuses (the dashboard UI always passes the
        # tag from check_update; only direct API calls hit this).
        try:
            resp = requests.get(f"{REPO_API_URL}/releases/latest", timeout=10)
            target_ref = resp.json().get("tag_name", "") if resp.status_code == 200 else ""
        except requests.RequestException:
            target_ref = ""
        if not target_ref:
            return jsonify({"error": "Could not resolve the latest release; pass target_ref explicitly."}), 502
    target_ref = target_ref or "main"

    # Ensure update script is executable
    if not os.path.exists(SCRIPT_UPDATE):
         # Fallback: Try to chmod if it exists, or error out
         # In a broken state, one might curl the script here first
         return jsonify({"error": "Update script missing. Re-install required."}), 500

    subprocess.run(["chmod", "+x", SCRIPT_UPDATE])

    # Snapshot current pinned dep versions before update.sh runs the file sync.
    # The actual bump detection and install happens inside update.sh after rsync.
    old_versions = {}
    try:
        with open(VERSIONS_FILE) as f:
            old_versions = json.load(f)
    except Exception:
        pass

    if not claim_task({
        "status": "running",
        "message": f"Updating to {channel} {target_ref}...",
        "log_type": "update",
    }):
        return jsonify({"error": "Task running"}), 409

    def _run_update():
        try:
            os.makedirs(LOG_DIR, exist_ok=True)
            with open(LOG_FILES["update"], "w") as log:
                log.write(f"Starting Manager Update ({channel} {target_ref})...\n")
                log.flush()
                result = subprocess.run(
                    ["bash", SCRIPT_UPDATE, channel, target_ref],
                    stdout=log, stderr=subprocess.STDOUT,
                )
            if result.returncode != 0:
                write_status({
                    "status": "error",
                    "message": "Update failed. Check the update log.",
                    "log_type": "update",
                })
            else:
                write_status({
                    "status": "success",
                    "message": f"Updated to {channel} {target_ref}.",
                    "log_type": "update",
                })
        except Exception as e:
            write_status({
                "status": "error",
                "message": str(e),
                "log_type": "update",
            })
        time.sleep(10)
        current = read_status()
        if current.get("status") != "running":
            current["status"] = "idle"
            write_status(current)

    threading.Thread(target=_run_update).start()

    return jsonify({
        "status": "started",
        "message": f"Updating to {channel} {target_ref}. Interface will restart.",
        "current_versions": old_versions,
    })

# --- Auto-Update Logic ---
def perform_first_boot_update():
    """Checks connectivity and updates the manager before allowing setup."""
    if is_setup_complete() or is_setup_started():
        return

    marker = f"{INSTALL_DIR}/.first_boot_update_done"
    if os.path.exists(marker):
        return

    logging.info("First Boot: Checking for Critical Updates...")
    try:
        # Simple connectivity check
        requests.get("https://github.com", timeout=5)
        
        # Run Update Script
        logging.info("Network up. Running update.sh...")
        # We run this synchronously to block startup until updated
        subprocess.run([SCRIPT_UPDATE, "stable", "main"], check=True)
        
        # Mark done
        with open(marker, "w") as f:
            f.write(str(time.time()))
            
        logging.info("First Boot Update Complete. Restarting service...")
        # Self-restart
        os._exit(0) 
    except Exception as e:
        logging.error(f"First boot update skipped (No Network?): {e}")

@app.route("/api/ai/models", methods=["GET"])
@limiter.limit("30 per minute")
def get_ai_models():
    """Returns available AI models (GPU-gated)."""
    if not has_gpu():
        return jsonify({"error": "no_gpu", "message": "AI features require a GPU"}), 503
    try:
        models_file = os.path.join(INSTALL_DIR, "config", "platform_models.json")
        with open(models_file, "r") as f:
            data = json.load(f)
        in_use = model_files_in_use()
        on_disk = models_on_disk()
        for m in on_disk:
            m["active"] = m["filename"] in in_use
        plat = get_platform()
        tag = plat.get("platform_tag") or ""
        dtag = f"{tag}-{plat.get('gpu_driver') or 'none'}"
        defaults = data.get("platform_defaults") or {}
        platform_default = defaults.get(dtag) or defaults.get(tag) or data.get("default") or ""
        return jsonify({
            "models": [m for m in data.get("models", []) if model_offered_here(m, plat)],
            "default": data.get("default", ""),
            "platform_default": platform_default,
            "llama_server": data.get("llama_server", {}),
            "whisper_models": data.get("whisper", {}).get("models", []),
            "on_disk": on_disk,
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/ai/models/<path:filename>", methods=["DELETE"])
# 30, not 10: clearing out a box that has accumulated a model per switch is the
# case this endpoint exists for, and 10 stopped a real 15-model cleanup halfway
# with a 429. The limit is here to blunt abuse, not to pace a legitimate tidy-up.
@limiter.limit("30 per minute")
def delete_ai_model(filename):
    """Delete a downloaded model file to reclaim its disk.

    Deliberately not GPU-gated, unlike the rest of /api/ai: the files sit on
    the disk whether or not the GPU still works, and a box that has lost its
    GPU is exactly where reclaiming 30 GB should not be blocked.
    """
    if task_running():
        return jsonify({"error": "Task running"}), 409

    # basename() strips any traversal; comparing the resolved parent to the
    # resolved models directory is what proves it, and also refuses a symlink
    # inside the directory that points somewhere else.
    name = os.path.basename(filename)
    target = os.path.realpath(os.path.join(MODELS_DIR, name))
    if not name.endswith(".gguf") or os.path.dirname(target) != os.path.realpath(MODELS_DIR):
        return jsonify({"error": "Not a model file"}), 400

    if name in model_files_in_use():
        return jsonify({"error": "That file belongs to the model currently loaded"}), 409

    try:
        freed_gb = round(os.path.getsize(target) / (1024**3), 1)
        os.remove(target)
    except FileNotFoundError:
        return jsonify({"error": "That model is already gone"}), 404
    except OSError as e:
        return jsonify({"error": str(e)}), 500

    app.logger.info(f"[model deleted] {name} ({freed_gb} GB reclaimed)")
    return jsonify({"status": "deleted", "freed_gb": freed_gb})

@app.route("/api/ai/model", methods=["POST"])
@limiter.limit("5 per minute")
def set_ai_model():
    """Persist the user's model selection to .env for the AI setup scripts (GPU-gated)."""
    if not has_gpu():
        return jsonify({"error": "no_gpu", "message": "AI features require a GPU"}), 503

    data = request.json
    model_id = data.get("model_id")
    if not model_id:
        return jsonify({"error": "model_id required"}), 400

    # Look up model in registry
    models_file = os.path.join(INSTALL_DIR, "config", "platform_models.json")
    try:
        with open(models_file, "r") as f:
            all_models = json.load(f)
        models = all_models.get("models", [])
        model = next((m for m in models if m["id"] == model_id), None)
        if not model:
            return jsonify({"error": f"Unknown model: {model_id}"}), 400
        if not model_offered_here(model):
            return jsonify({"error": f"{model_id} is not available on this platform"}), 400

        update_env_var("AI_MODEL_ID", model["id"])
        update_env_var("AI_MODEL_FILENAME", model["filename"])
        update_env_var("AI_MODEL_URL", model["url"])
        update_env_var("AI_MODEL_MIN_SIZE", str(model["min_size_bytes"]))
        return jsonify({"status": "ok", "model": model["id"]})
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/ai/model/switch", methods=["POST"])
@limiter.limit("3 per minute")
def switch_ai_model():
    """Switch to a different AI model (updates .env, restarts services) (GPU-gated)."""
    if not has_gpu():
        return jsonify({"error": "no_gpu", "message": "AI features require a GPU"}), 503
    if task_running():
        return jsonify({"error": "A task is already running"}), 409

    data = request.json
    model_id = data.get("model_id")
    if not model_id:
        return jsonify({"error": "model_id required"}), 400

    models_file = os.path.join(INSTALL_DIR, "config", "platform_models.json")
    try:
        with open(models_file, "r") as f:
            all_models = json.load(f)
        models = all_models.get("models", [])
        model = next((m for m in models if m["id"] == model_id), None)
        if not model:
            return jsonify({"error": f"Unknown model: {model_id}"}), 400
        if not model_offered_here(model):
            return jsonify({"error": f"{model_id} is not available on this platform"}), 400

        update_env_var("AI_MODEL_ID", model["id"])
        update_env_var("AI_MODEL_FILENAME", model["filename"])
        update_env_var("AI_MODEL_URL", model["url"])
        update_env_var("AI_MODEL_MIN_SIZE", str(model["min_size_bytes"]))

        cmd = f"bash {shlex.quote(SCRIPT_UTILITIES)} switch_model >> {LOG_FILES['setup']} 2>&1"
        if not start_background_task(f"Switch AI model to {model_id}", cmd, "setup"):
            return jsonify({"error": "A task is already running"}), 409

        return jsonify({"status": "started", "model": model_id})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


def picture_ready():
    """Discrete Arc, patched ComfyUI, and the Krea 2 weights."""
    return picture.runtime_ready(get_platform())


def video_ready():
    return picture.runtime_ready(get_platform(), kind="video")


def start_picture_task(payload):
    return _start_media_task(payload, "picture")


def start_video_task(payload):
    return _start_media_task(payload, "video")


def _start_media_task(payload, kind):
    """Reserve against dashboard tasks under their existing cross-process lock."""
    with open(STATUS_FILE + ".lock", "a+") as lock:
        locks.wait_for_lock(lock)
        try:
            return media_jobs.accept(dict(payload, kind=kind), busy=task_running)
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def media_capabilities():
    platform_info = get_platform()
    return {
        "models": [dict(id=model, **spec, available=picture.runtime_ready(
            platform_info, kind=spec["kind"], model=model))
            for model, spec in picture.MODELS.items()],
        "default_image_model": "krea2", "default_video_model": "minimax-h3",
        "chat_pauses": True, "delivery_configured": bool(media_jobs.delivery_target()),
    }


def submit_media(body, kind, source="dashboard", person=None):
    error = picture.prompt_error(body)
    if error:
        return {"error": error}, 400
    model = body.get("model", picture.default_model(kind))
    if not isinstance(model, str):
        return {"error": "Choose a supported model."}, 400
    error = picture.model_error(kind, model)
    if error:
        return {"error": error}, 400
    request_id = body.get("request_id")
    if request_id is None and source == "dashboard":
        request_id = secrets.token_hex(16)
    if not isinstance(request_id, str) or not media_jobs.REQUEST_ID.fullmatch(request_id):
        return {"error": "request_id must be 8–100 letters, digits, underscores or hyphens."}, 400
    target = ""
    if person:
        target = media_jobs.member_targets().get(person)
        if not target:
            return {"error": f"{person} has no assistant. person is a sign-in name, or left out for the owner."}, 400
    elif source == "mcp":
        target = media_jobs.delivery_target()
    if source == "mcp" and not target:
        return {"error": "Connect your Telegram in the dashboard's AI tab first."}, 409
    ready = (video_ready() if kind == "video" else picture_ready()) if model == picture.default_model(kind) else picture.runtime_ready(get_platform(), kind=kind, model=model)
    if not ready:
        return {"error": f"{picture.MODELS[model]['name']} is not available on this box."}, 404
    image_id = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + "-" + secrets.token_hex(4)
    payload = {"id": image_id, "prompt": body["prompt"].strip(),
               "seed": secrets.randbelow(2**31 - 1) + 1, "model": model,
               "source": source, "request_id": request_id, "target": target}
    try:
        start = start_video_task if kind == "video" else start_picture_task
        job = start(payload)
    except media_jobs.Busy:
        return {"error": "A task is already running"}, 409
    except ValueError as exc:
        return {"error": str(exc)}, 409
    return {"status": job["state"], "id": job["id"], "model": job["model"],
            "automatic_delivery": bool(job["target"]),
            "hint": "End this turn briefly. HomeBrain waits for chat to be idle, then generates and delivers automatically. Do not poll, schedule a reminder, or send the attachment yourself."}, 202


@app.route("/api/picture", methods=["GET"], defaults={"kind": "picture"})
@app.route("/api/video", methods=["GET"], defaults={"kind": "video"})
@limiter.limit("120 per minute")
def picture_state(kind="picture"):
    models = [m for m in media_capabilities()["models"] if m["kind"] == kind]
    ready = any(m["available"] for m in models)
    status = picture.read_status(kind=kind)
    active = media_jobs.active()
    if active and active["kind"] == kind and active["state"] == "accepted":
        status = {"id": active["id"], "message": "Preparing generation. Chat will pause."}
    # The oneshot is still in its cleanup while chat restarts. Keep showing
    # the pause until the unit has actually exited.
    if picture_unit_active(kind) or (active and active["kind"] == kind):
        status = {
            "state": "running",
            "message": status.get("message") or f"Chat is paused while the {kind} is made.",
            "id": status.get("id") or "",
        }
    elif status.get("state") == "running":
        status = {
            "state": "error",
            "message": f"The {kind} was interrupted.",
            "id": status.get("id") or "",
        }
    return jsonify({
        "available": ready,
        "state": status.get("state") or "idle",
        "message": status.get("message") or "",
        "id": status.get("id") or "",
        "images": picture.list_images(kind=kind) if ready else [],
        "models": models,
        "chat_ready": status.get("chat_ready"),
    })


@app.route("/api/picture", methods=["POST"], defaults={"kind": "picture"})
@app.route("/api/video", methods=["POST"], defaults={"kind": "video"})
@limiter.limit("5 per minute")
def picture_start(kind="picture"):
    result, code = submit_media(request.get_json(silent=True), kind)
    return jsonify(result), code


@app.route("/api/media/delivery", methods=["GET", "POST"])
def media_delivery_config():
    if request.method == "POST":
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or set(body) != {"target"}:
            return jsonify({"error": "Send a Telegram target."}), 400
        try:
            media_jobs.set_delivery_target(body["target"])
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
    return jsonify({"target": media_jobs.delivery_target(), "targets": media_jobs.telegram_targets(),
                    "jobs": [media_jobs.public(j) for j in media_jobs.recent()]})


@app.route("/api/media/jobs/<job_id>/retry-delivery", methods=["POST"])
def media_retry_delivery(job_id):
    if not picture.ID_RE.fullmatch(job_id):
        abort(404)
    return jsonify({"retried": media_jobs.retry_delivery(job_id)})


@app.route("/api/picture/images/<image_id>", methods=["GET"], defaults={"kind": "picture"})
@app.route("/api/video/clips/<image_id>", methods=["GET"], defaults={"kind": "video"})
@limiter.limit("120 per minute")
def picture_image(image_id, kind="picture"):
    path = picture.image_file(image_id, kind=kind)
    if path is None:
        abort(404)
    return send_file(path, mimetype="video/mp4" if kind == "video" else "image/png")


@app.route("/api/picture/<image_id>", methods=["DELETE"], defaults={"kind": "picture"})
@app.route("/api/video/<image_id>", methods=["DELETE"], defaults={"kind": "video"})
@limiter.limit("30 per minute")
def picture_delete(image_id, kind="picture"):
    job = media_jobs.get(image_id)
    if job and (job["state"] in media_jobs.ACTIVE or
                (job["delivery"] and job["delivery"]["state"] in ("pending", "sending"))):
        return jsonify({"error": "This media still has an active job or delivery."}), 409
    if not picture.delete_image(image_id, kind=kind):
        return jsonify({"error": f"That {kind} is already gone"}), 404
    return jsonify({"status": "deleted"})


@app.route("/api/system/capabilities", methods=["GET"])
@limiter.limit("30 per minute")
def system_capabilities():
    """Returns system capabilities (GPU availability, AI features, etc.)."""
    return jsonify({"has_gpu": has_gpu(), "ai_enabled": has_gpu()})

@app.route("/api/system/config", methods=["GET"])
@limiter.limit("30 per minute")
def get_system_config():
    """Returns status of Watchdog, PCI, and Cron."""
    try:
        # Call utilities.sh system_status
        result = subprocess.check_output(
            ["bash", SCRIPT_UTILITIES, "system_status"]
        ).decode().strip()
        # Parse the JSON returned by bash
        return Response(result, mimetype='application/json')
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/system/config", methods=["POST"])
@limiter.limit("5 per minute")
def update_system_config():
    """Generic endpoint to toggle system settings."""
    if task_running():
        return jsonify({"error": "Task running"}), 409

    data = request.json
    feature = data.get("feature") # watchdog, cron, pci, openclaw
    action = data.get("action")   # enable/disable or gen3/gen2

    # Whitelist features and actions
    if feature not in ["watchdog", "cron", "pci", "openclaw", "remote_ssh"]:
        return jsonify({"error": "Invalid feature"}), 400

    # Pi-only features (check by boot config path existence)
    if feature in ["watchdog", "pci"] and not os.path.isdir("/boot/firmware"):
        return jsonify({"error": f"{feature} is only available on Raspberry Pi"}), 400

    safe_action = shlex.quote(action) if action else ""

    cmd = ""
    label = ""
    
    if feature == "watchdog":
        # Validate action for watchdog
        if action not in ["enable", "disable"]: return jsonify({"error": "Invalid action"}), 400
        cmd = f"bash {SCRIPT_UTILITIES} watchdog {safe_action}"
        label = f"Configure Watchdog ({action})"
    elif feature == "cron":
        cmd = f"bash {SCRIPT_UTILITIES} cron"
        label = "Configure Nextcloud Cron"
    elif feature == "pci":
        # Validate action for pci
        target = "gen3" if action == "enable" else "gen2" 
        cmd = f"bash {SCRIPT_UTILITIES} pci {target}"
        label = f"Configure PCIe ({target})"
    elif feature == "remote_ssh":
        # Developer option: SSH over the private network (scripts/tailnet_firewall.sh).
        if action not in ["enable", "disable"]: return jsonify({"error": "Invalid action"}), 400
        cmd = f"bash {shlex.quote(SCRIPT_UTILITIES)} remote_ssh {safe_action}"
        label = f"SSH over remote access ({'on' if action == 'enable' else 'off'})"
    elif feature == "openclaw":
        update_env_var("ENABLE_OPENCLAW", "true" if action == "enable" else "false")
        if action == "enable":
            cmd = f"bash {shlex.quote(SCRIPT_UTILITIES)} setup_ai"
            label = "Install & Start AI Stack"
        else:
            cmd = f"bash {shlex.quote(SCRIPT_UTILITIES)} stop_ai"
            label = "Disable AI Stack"

    # Execute
    cmd += f" >> {LOG_FILES['setup']} 2>&1"
    if not start_background_task(label, cmd, "setup"):
        return jsonify({"error": "Task running"}), 409
    
    return jsonify({"status": "started"})

# --- Reverse-proxy: OpenClaw Control UI ---
# Goal: single authenticated origin for the user. The master-password session
# (security_middleware) gates access; we then forward the request to the local
# OpenClaw gateway as a trusted proxy: it runs in gateway.auth.mode
# "trusted-proxy" and takes our x-homebrain-user header as the identity, so no
# gateway credential ever lands in the browser. OpenClaw is configured with
# gateway.controlUi.basePath = "/openclaw" so its own routing matches the
# proxy mount point — no body rewriting, no fragile path translation.
_OPENCLAW_PROXY_HOST = "127.0.0.1"
_OPENCLAW_PROXY_PORT = int(os.environ.get("OPENCLAW_PORT", "18789"))
_OPENCLAW_PROXY_PREFIX = "/openclaw"
_OPENCLAW_CONFIG_PATH = os.path.join(
    os.environ.get("HOMEBRAIN_HOME", "/home/homebrain"), ".openclaw/openclaw.json"
)
# Hop-by-hop headers must not be forwarded (RFC 7230 §6.1). Adding `host`
# because the upstream needs its own Host header, not the manager's external
# one, or the gateway's Origin check rejects the connection.
_HOP_BY_HOP_HEADERS = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade", "host",
}
# patch_openclaw_config sets gateway.auth.trustedProxy.userHeader and
# allowUsers to these; the gateway admits nobody else.
_OPENCLAW_IDENTITY_HEADER = "x-homebrain-user"
_OPENCLAW_IDENTITY = "owner"
# Headers a client could use to claim an identity or an address. The gateway
# trusts whatever we forward, so drop the client's copies before adding ours.
_OPENCLAW_SPOOFABLE_HEADERS = {
    _OPENCLAW_IDENTITY_HEADER, "forwarded", "x-forwarded-for",
    "x-forwarded-proto", "x-forwarded-host", "x-real-ip", "x-openclaw-scopes",
}


def _openclaw_proxy_headers(identity=True):
    """Identity and forwarding headers for one proxied gateway request.

    The gateway admits a trusted-proxy request only when X-Forwarded-For names
    a non-loopback client, so pass the browser's address on. Caddy reaches us
    over the Docker bridge and overwrites X-Forwarded-For with the client it
    saw; take its last hop, or our own peer when nothing sits in front.
    """
    forwarded = request.headers.get("X-Forwarded-For", "")
    client = forwarded.split(",")[-1].strip() or request.remote_addr or ""
    headers = {
        "X-Forwarded-For": client,
        "X-Forwarded-Proto": request.headers.get("X-Forwarded-Proto", request.scheme),
        "X-Forwarded-Host": request.host,
    }
    if identity:
        headers[_OPENCLAW_IDENTITY_HEADER] = _OPENCLAW_IDENTITY
    return headers


def _openclaw_upstream_path(subpath):
    """Build the upstream path matching OpenClaw's basePath mount."""
    target = f"{_OPENCLAW_PROXY_PREFIX}/{subpath}" if subpath else f"{_OPENCLAW_PROXY_PREFIX}/"
    # Avoid stripping the trailing slash on the root path — OpenClaw's SPA
    # serves index.html only when asked for "/openclaw/", not "/openclaw".
    return target


# The Control UI's URL for a user's picture; see openclaw_proxy.
_OPENCLAW_USER_AVATAR_RE = re.compile(r"api/users/[^/]+/avatar")
# The owner's initial, as the Control UI draws it when it has no picture.
_OPENCLAW_OWNER_AVATAR_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
    '<rect width="64" height="64" rx="32" fill="#6b7280"/>'
    '<text x="32" y="42" font-family="sans-serif" font-size="28" '
    'text-anchor="middle" fill="#fff">' + _OPENCLAW_IDENTITY[:1].upper() + '</text>'
    '</svg>'
).encode("utf-8")


def _openclaw_forward(target_path, identity=True):
    """Stream one HTTP request to the gateway and its response back."""
    url = f"http://{_OPENCLAW_PROXY_HOST}:{_OPENCLAW_PROXY_PORT}{target_path}"
    if request.query_string:
        url += "?" + request.query_string.decode("latin-1")

    headers = {k: v for k, v in request.headers.items()
               if k.lower() not in _HOP_BY_HOP_HEADERS
               and k.lower() not in _OPENCLAW_SPOOFABLE_HEADERS}
    # Forward the browser's Origin to the gateway. patch_openclaw_config
    # writes every origin the dashboard can be reached at (loopback, LAN IP,
    # mDNS, private-network name) into gateway.controlUi.allowedOrigins; the
    # gateway accepts or rejects based on this header. Overriding Origin to
    # the proxy's own loopback URL — as we did before — leaves a port-mismatch
    # against the allowlist entries and gets us rejected.
    headers.update(_openclaw_proxy_headers(identity))
    # requests decodes the body as it streams, and Content-Encoding is dropped
    # below. It decodes gzip and deflate only; 2026.8 answers a browser's
    # `br, zstd` with Brotli, which reached the browser as raw bytes labelled
    # text/html.
    headers["Accept-Encoding"] = "gzip, deflate"

    try:
        upstream = requests.request(
            method=request.method,
            url=url,
            headers=headers,
            data=request.get_data(),
            cookies=request.cookies,
            allow_redirects=False,
            stream=True,
            timeout=(10, 300),  # connect, read — generous read for SSE/agent calls
        )
    except requests.RequestException as e:
        return jsonify({"error": "openclaw_unreachable", "detail": str(e)[:200]}), 502

    # Strip hop-by-hop and content-encoding (already decoded by requests).
    excluded = _HOP_BY_HOP_HEADERS | {"content-encoding", "content-length"}
    resp_headers = [(k, v) for k, v in upstream.raw.headers.items() if k.lower() not in excluded]

    def generate():
        try:
            for chunk in upstream.iter_content(chunk_size=16384):
                if chunk:
                    yield chunk
        finally:
            upstream.close()

    return Response(stream_with_context(generate()), status=upstream.status_code, headers=resp_headers)


@app.route("/openclaw", methods=["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"])
@app.route("/openclaw/", methods=["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"])
@app.route("/openclaw/<path:subpath>", methods=["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"])
@limiter.exempt
def openclaw_proxy(subpath=""):
    """HTTP reverse-proxy to the OpenClaw gateway control UI.

    The before_request middleware has already verified the session, so any
    request reaching this view is authenticated. We forward verbatim, stream
    the response body (important for SSE / long-running calls), and name the
    owner to the gateway as its trusted proxy. The gateway applies
    controlUi.basePath to the SPA itself, so nothing is rewritten.
    """
    # Never forwarded. On 2026.8 every trusted-proxy HTTP request re-ensures
    # the owner's user profile, and that write announces sessions.changed
    # even when nothing changed. The Control UI answers the event by listing
    # sessions and re-rendering, which fetches the owner's avatar again: a
    # loop at ~85 requests a second for as long as a tab is open, measured
    # on .69. Answer with the initial the UI would draw. An avatar uploaded
    # in OpenClaw's own profile page does not show; 2026.7 had none at all.
    if _OPENCLAW_USER_AVATAR_RE.fullmatch(subpath):
        return Response(_OPENCLAW_OWNER_AVATAR_SVG, mimetype="image/svg+xml",
                        headers={"Cache-Control": "private, max-age=86400"})

    return _openclaw_forward(_openclaw_upstream_path(subpath))


@app.route("/__openclaw__/<path:subpath>", methods=["GET", "HEAD"])
def openclaw_capability_proxy(subpath):
    """Widgets the agent draws with show_widget, at the gateway's root.

    2026.8 serves a Canvas widget from /__openclaw__/cap/<capability>/...,
    outside controlUi.basePath, and the Control UI frames that root path on
    our origin, where nothing answered. The capability in the path is the
    gateway's credential, valid while the dashboard that minted it stays
    connected. No owner identity: every identified request re-announces
    the owner's profile (see openclaw_proxy), and this one needs none.
    """
    return _openclaw_forward(f"/__openclaw__/{subpath}", identity=False)


# The Control UI's `new WebSocket(gatewayUrl)` call targets the basePath
# root, not a subpath — without an exact-match route flask-sock never matches
# and the bare `/openclaw` upgrade falls through to the HTTP proxy view → 400.
# Register the handler under all three rules. NB: sock.route decorators do not
# return the wrapped function, so they can't be stacked syntactically; call
# them as plain functions to bind the same handler under each rule.
def openclaw_ws_proxy_root(ws):
    return _openclaw_ws_handle(ws, "")


def openclaw_ws_proxy(ws, subpath):
    return _openclaw_ws_handle(ws, subpath)


sock.route("/openclaw", endpoint="openclaw_ws_root")(openclaw_ws_proxy_root)
sock.route("/openclaw/", endpoint="openclaw_ws_root_slash")(openclaw_ws_proxy_root)
sock.route("/openclaw/<path:subpath>", endpoint="openclaw_ws_sub")(openclaw_ws_proxy)


def _openclaw_ws_handle(ws, subpath):
    """WebSocket reverse-proxy to the OpenClaw gateway.

    OpenClaw's control UI uses WS for live agent streaming. We bridge the
    browser <-> gateway sockets in a single greenlet-per-direction so the
    flow is fully bidirectional.
    """
    if not session.get("authenticated"):
        ws.close(reason="unauthenticated")
        return

    import websocket as ws_client  # websocket-client; lazy import keeps cold-start cheap

    target_path = _openclaw_upstream_path(subpath)
    if request.query_string:
        target_path += "?" + request.query_string.decode("latin-1")
    upstream_url = f"ws://{_OPENCLAW_PROXY_HOST}:{_OPENCLAW_PROXY_PORT}{target_path}"

    headers = [f"{k}: {v}" for k, v in _openclaw_proxy_headers().items()]
    forwarded_proto = ("Sec-WebSocket-Protocol", request.headers.get("Sec-WebSocket-Protocol"))
    if forwarded_proto[1]:
        headers.append(f"{forwarded_proto[0]}: {forwarded_proto[1]}")

    # Forward the browser's Origin verbatim. The gateway's
    # controlUi.allowedOrigins is populated by patch_openclaw_config with
    # every dashboard origin (loopback, LAN IP, mDNS, private-network name);
    # the gateway only accepts the connection when this header matches.
    # Pass via the explicit `origin=` kwarg — including it in header= as
    # well makes websocket-client send TWO Origin headers which get merged
    # into a comma-separated value that matches nothing in the allowlist.
    browser_origin = request.headers.get("Origin") or f"http://{_OPENCLAW_PROXY_HOST}"

    try:
        upstream = ws_client.create_connection(
            upstream_url, header=headers, origin=browser_origin,
            timeout=30, enable_multithread=True,
        )
    except Exception as e:
        logging.warning("OpenClaw WS upstream connect failed: %s", e)
        try:
            ws.close(reason="upstream_unreachable")
        except Exception:
            pass
        return

    stop = threading.Event()

    def client_to_upstream():
        # The gateway authenticates this socket from the trusted-proxy headers
        # on the upgrade. The Control UI still puts its own auth into the
        # first `connect` request: a device identity, and whatever token its
        # storage kept from before. Strip both from that one frame. A session
        # with no device identity is the one a trusted proxy may admit
        # without pairing each browser, and a stale token is a second
        # credential the gateway would try to check. The manager session is
        # the real defense layer. Subsequent traffic is forwarded verbatim.
        connect_rewritten = False
        try:
            while not stop.is_set():
                msg = ws.receive()
                if msg is None:
                    break
                if isinstance(msg, (bytes, bytearray)):
                    upstream.send_binary(bytes(msg))
                    continue
                if not connect_rewritten and isinstance(msg, str):
                    try:
                        parsed = json.loads(msg)
                        if (
                            isinstance(parsed, dict)
                            and parsed.get("type") == "req"
                            and parsed.get("method") == "connect"
                        ):
                            params = parsed.setdefault("params", {})
                            params.pop("device", None)
                            params.pop("auth", None)
                            msg = json.dumps(parsed)
                            connect_rewritten = True
                    except (ValueError, TypeError):
                        pass
                upstream.send(msg)
        except Exception:
            pass
        finally:
            stop.set()
            try: upstream.close()
            except Exception: pass

    def upstream_to_client():
        try:
            while not stop.is_set():
                opcode, data = upstream.recv_data(control_frame=False)
                if opcode == ws_client.ABNF.OPCODE_BINARY:
                    ws.send(bytes(data))
                elif opcode == ws_client.ABNF.OPCODE_TEXT:
                    ws.send(data.decode("utf-8", errors="replace") if isinstance(data, (bytes, bytearray)) else data)
                elif opcode == ws_client.ABNF.OPCODE_CLOSE:
                    break
        except ws_client.WebSocketConnectionClosedException:
            pass
        except Exception:
            pass
        finally:
            stop.set()
            try: ws.close()
            except Exception: pass

    t1 = threading.Thread(target=client_to_upstream, daemon=True)
    t2 = threading.Thread(target=upstream_to_client, daemon=True)
    t1.start(); t2.start()
    # Block this handler until both directions are done so flask-sock keeps
    # the underlying WSGI connection open.
    t1.join(); t2.join()


# --- Routes: HomeBrain Vault (Vaultwarden) ---
def _vault_admin_token_plain():
    """Recompute the plaintext admin token (sha256(MASTER:NONCE)) — never stored on disk.
    Mirrors scripts/provision_vault.sh derivation. Returns empty string if either
    component is missing.
    """
    env = get_env_config()
    mp = env.get("MASTER_PASSWORD", "")
    nonce = env.get("VAULT_ADMIN_NONCE", "")
    if not mp or not nonce:
        return ""
    return hashlib.sha256(f"{mp}:{nonce}".encode()).hexdigest()


def _vault_base_url():
    """Internal URL the dashboard uses to talk to vaultwarden. Always 127.0.0.1."""
    env = get_env_config()
    port = env.get("VAULT_PORT", "8082")
    return f"http://127.0.0.1:{port}"


def _vault_public_url():
    """The user-facing vault URL.

    On the LAN this is always https://vault-homebrain.local — names, not
    ports, not the request IP (a raw IP on 443 is the dashboard). Away from
    home it is the private-network URL.
    """
    env = get_env_config()
    if not is_local_mode() and not _is_lan_request():
        return env.get("VAULT_DOMAIN", "")
    return names.HOME_URLS["vault"]


def _ha_public_url():
    env = get_env_config()
    if is_local_mode() or _is_lan_request():
        return names.HOME_URLS["homeassistant"]
    domain = env.get("HA_TRUSTED_DOMAINS", "")
    return f"https://{domain}" if domain else ""


@app.route("/api/vault/status")
def vault_status():
    """Surface vault state for the dashboard tile."""
    env = get_env_config()
    enabled = env.get("VAULT_ENABLED", "true").lower() != "false"
    info = {
        "enabled": enabled,
        "public_url": _vault_public_url(),
        "signups_allowed": env.get("VAULT_SIGNUPS_ALLOWED", "true").lower() == "true",
        "configured": bool(env.get("VAULT_ADMIN_TOKEN")),
        "container": "stopped",
        "users": None,
        "items": None,
    }
    # Container running?
    try:
        cid = compose_ps_q("vaultwarden")
        if cid:
            state = subprocess.check_output(
                ["docker", "inspect", "-f", "{{.State.Health.Status}}", cid],
                stderr=subprocess.DEVNULL,
            ).decode().strip()
            info["container"] = state or "running"
    except Exception:
        pass

    # User count: query the DB directly (avoids the admin-cookie JWT dance).
    if info["container"] in ("running", "healthy"):
        try:
            db_cid = compose_ps_q("db")
            db_name = env.get("VAULT_DB_NAME", "vaultwarden")
            db_user = env.get("VAULT_DB_USER", "vaultwarden_user")
            db_pass = env.get("VAULT_DB_PASSWORD", "")
            if db_cid and db_pass:
                out = subprocess.check_output(
                    ["docker", "exec", "-e", f"MYSQL_PWD={db_pass}", db_cid,
                     "mariadb", "-u", db_user, "-N", "-s", "-e",
                     f"SELECT COUNT(*) FROM `{db_name}`.users;"],
                    stderr=subprocess.DEVNULL, timeout=4,
                ).decode().strip()
                info["users"] = int(out) if out.isdigit() else None
        except Exception:
            pass
    return jsonify(info)


# --- Vault admin reverse proxy ---
# Why this exists: opening Vaultwarden's /admin in a new tab cross-origin
# was fragile in browsers — the user's TLS-cert-warning click-through could
# break the auto-submitted token POST and dump them on Vaultwarden's login
# form (the very prompt we're trying to avoid). Proxying through the
# manager keeps the user same-origin (the dashboard's HTTP origin), keeps
# the admin token server-side, and removes any cross-site cookie issues.
def _vault_admin_client():
    return vault_admin.VaultAdmin(_vault_base_url(), _vault_admin_token_plain())


def _vault_admin_jwt():
    return _vault_admin_client().jwt()


@app.errorhandler(vault_admin.VaultAdminError)
def vault_admin_error(error):
    response = jsonify({"error": str(error)})
    if error.retry_after:
        response.headers["Retry-After"] = str(error.retry_after)
    return response, error.status


_VAULT_PROXY_HOP_HEADERS = {
    "host", "cookie", "content-length", "content-encoding",
    "transfer-encoding", "connection", "keep-alive", "proxy-authenticate",
    "proxy-authorization", "te", "trailer", "upgrade",
}


def _vault_proxy(upstream_path: str):
    """Proxy the current request to the internal vault container with the
    cached admin JWT attached. Streams the response body."""
    if not session.get("authenticated"):
        abort(401)
    headers = {k: v for k, v in request.headers.items()
               if k.lower() not in _VAULT_PROXY_HOP_HEADERS}
    try:
        upstream_resp = _vault_admin_client().request(
            request.method, upstream_path,
            params=request.args,
            data=request.get_data() if request.method != "GET" else None,
            headers=headers,
            allow_redirects=False,
            stream=True,
            timeout=30,
        )
    except vault_admin.VaultAdminError:
        raise
    except Exception as e:
        logging.error(f"vault admin proxy upstream error: {e}")
        return Response(f"Vault unreachable: {e}", status=502)

    excluded = _VAULT_PROXY_HOP_HEADERS | {"set-cookie"}
    out_headers = [(k, v) for k, v in upstream_resp.raw.headers.items()
                   if k.lower() not in excluded]
    return Response(
        upstream_resp.iter_content(chunk_size=8192),
        status=upstream_resp.status_code,
        headers=out_headers,
    )


@app.route("/admin", methods=["GET", "POST"])
@app.route("/admin/", methods=["GET", "POST"])
@app.route("/admin/<path:p>", methods=["GET", "POST", "PUT", "DELETE", "PATCH"])
@limiter.limit("120 per minute")
def vault_admin_proxy(p: str = ""):
    """Reverse-proxy for Vaultwarden's /admin panel. The user lands here
    same-origin under the manager; the admin token never leaves the server."""
    suffix = f"/{p}" if p else ""
    return _vault_proxy(f"/admin{suffix}")


@app.route("/vw_static/<path:p>", methods=["GET"])
@limiter.limit("240 per minute")
def vault_static_proxy(p: str):
    """Static assets used by the proxied admin panel (CSS/JS/icons)."""
    if not session.get("authenticated"):
        abort(401)
    upstream = f"{_vault_base_url()}/vw_static/{p}"
    try:
        r = requests.get(upstream, stream=True, timeout=30)
    except Exception as e:
        return Response(f"Vault unreachable: {e}", status=502)
    excluded = _VAULT_PROXY_HOP_HEADERS | {"set-cookie"}
    out_headers = [(k, v) for k, v in r.raw.headers.items()
                   if k.lower() not in excluded]
    return Response(r.iter_content(chunk_size=8192),
                    status=r.status_code, headers=out_headers)


# --- Vault MCP unlock (P6) ---
# The MCP server (scripts/mcp-vault.py) refuses to handle secrets unless a
# valid `bw` session token sits at $VAULT_SESSION_FILE. The dashboard is the
# only component that ever sees the user's vault master password — it runs
# `bw unlock` here and writes the token (mode 0600). The LLM never sees it.
VAULT_MCP_SESSION_FILE = os.path.join(
    os.environ.get("HOMEBRAIN_HOME", "/home/homebrain"),
    ".openclaw", "vault.session",
)


def _vault_bw_url():
    """The URL the bw CLI on this box uses to reach the local vault.

    Always loopback-name to the Caddy TLS edge. Vaultwarden insists on HTTPS,
    and /etc/hosts points vault-homebrain.local at 127.0.0.1 so this never
    leaves the box. Talking to the away-from-home VAULT_DOMAIN would leave
    the box and present the wrong cert.
    """
    return names.HOME_URLS["vault"]


_VAULT_BW_PATH = "/usr/local/bin:/usr/bin:/bin:/home/homebrain/.npm-global/bin:/home/homebrain/.local/bin"


def _vault_bw_executable():
    path = shutil.which("bw", path=_VAULT_BW_PATH)
    if not path:
        raise household.HouseholdError("Bitwarden CLI is not installed for the homebrain service user")
    return path


def _vault_bw(*args, timeout=10, **env):
    """Run the Bitwarden CLI as the homebrain user, whose login the agent's
    vault tools share. Secrets go in `env`, and sudo stays out of it:
    it writes whole command lines to the system log."""
    return subprocess.run(
        [_vault_bw_executable(), *args], capture_output=True, text=True, timeout=timeout,
        user="homebrain", group="homebrain", extra_groups=[], cwd="/home/homebrain",
        env={"HOME": "/home/homebrain", "PATH": _VAULT_BW_PATH, "NODE_TLS_REJECT_UNAUTHORIZED": "0", **env})


def _vault_first_user_email():
    """Return the email of the (typically single) vault user, or "".
    Used so the unlock form does not need to ask for the email."""
    env = get_env_config()
    db_pass = env.get("VAULT_DB_PASSWORD", "")
    db_name = env.get("VAULT_DB_NAME", "vaultwarden")
    db_user = env.get("VAULT_DB_USER", "vaultwarden_user")
    if not db_pass:
        return ""
    try:
        db_cid = compose_ps_q("db")
        if not db_cid:
            return ""
        out = subprocess.check_output(
            ["docker", "exec", "-e", f"MYSQL_PWD={db_pass}", db_cid,
             "mariadb", "-u", db_user, "-N", "-s", "-e",
             f"SELECT email FROM `{db_name}`.users ORDER BY created_at LIMIT 1;"],
            stderr=subprocess.DEVNULL, timeout=4,
        ).decode().strip()
        return out
    except Exception:
        return ""


def _vault_bw_status(**env):
    """`bw status` as a dict, or {} on failure."""
    try:
        r = _vault_bw("status", **env)
        if r.returncode == 0:
            try:
                return json.loads(r.stdout)
            except json.JSONDecodeError:
                pass
    except Exception:
        pass
    return {}


@app.route("/api/vault/mcp/status")
def vault_mcp_status():
    if not session.get("authenticated"):
        return jsonify({"error": "unauthenticated"}), 401
    info = {
        "session_file": VAULT_MCP_SESSION_FILE,
        "unlocked": False,
        "bw_status": "unknown",
        "bw_installed": False,
        "openclaw_wired": False,
        "openclaw_available": shutil.which("openclaw") is not None,
        "needs_login": False,
        "known_email": "",
        "managed": get_env_config().get("VAULT_OWNER_PASSWORD_MANAGED") == "true",
    }
    try:
        _vault_bw_executable()
        info["bw_installed"] = True
    except (household.HouseholdError, OSError, subprocess.SubprocessError) as e:
        info["cli_error"] = str(e)
    if info["openclaw_available"]:
        # A file read, like the Connections card: the CLI is a multi-second
        # Node start, so a 5 s timeout made this read as "not wired".
        info["openclaw_wired"] = "homebrain-vault" in integrations._openclaw_wired_names()
    if info["bw_installed"]:
        bw_state = _vault_bw_status()
        info["bw_status"] = bw_state.get("status", "unknown")
        info["needs_login"] = info["bw_status"] == "unauthenticated"
        if os.path.exists(VAULT_MCP_SESSION_FILE):
            try:
                tok = open(VAULT_MCP_SESSION_FILE).read().strip()
                info["unlocked"] = _vault_bw_status(BW_SESSION=tok).get("status") == "unlocked"
            except Exception:
                pass
    info["known_email"] = get_env_config().get("VAULT_OWNER_EMAIL") or _vault_first_user_email()
    return jsonify(info)


@app.route("/api/vault/mcp/unlock", methods=["POST"])
@limiter.limit("5 per minute")
def vault_mcp_unlock():
    """Open the owner's vault for their agent."""
    if not session.get("authenticated"):
        return jsonify({"error": "unauthenticated"}), 401
    data = request.get_json(silent=True) or {}
    body, status = _open_vault(password=data.get("master_password", ""), email=data.get("email") or "")
    return jsonify(body), status


@app.route("/api/integrations/self/vault/unlock", methods=["POST"])
def self_vault_unlock():
    """Open a member's vault for their agent (scripts/mcp-vault.py)."""
    if not integrations._check_bearer():
        return jsonify({"error": "unauthorised"}), 401
    person = str((request.get_json(silent=True) or {}).get("person") or "")
    if person not in household_agents.people(integrations._read_openclaw_config()):
        return jsonify({"error": f"{person} has no assistant."}), 404
    body, status = _open_vault(person)
    return jsonify(body), status


def _open_vault(person="", password="", email=""):
    """Log the Bitwarden CLI in and store its session token where the agent's
    vault tools read it: the owner's, or those of the member `person`.

    Flow:
      * no password given → HomeBrain's own copy, if it has one
      * logged in already → `bw unlock --raw`
      * otherwise, or when that fails (the password changed since) →
        `bw logout`, `bw config server` → loopback Caddy URL,
        `bw login --raw <email>`

    A password from the request is never logged or persisted.
    Returns (json_body, http_status)."""
    try:
        _vault_bw_executable()
    except (household.HouseholdError, OSError, subprocess.SubprocessError):
        return {"error": "Bitwarden CLI is not installed for the homebrain service user"}, 503
    env_cfg = get_env_config()
    if env_cfg.get("VAULT_ENABLED", "true").lower() == "false":
        return {"error": "vault not provisioned"}, 503

    session_file, where = VAULT_MCP_SESSION_FILE, {}
    key = env_cfg.get("RECOVERY_BACKUP_KEY", "")
    try:
        if person:
            session_file = integrations.vault_session_file(person)
            where = {"BITWARDENCLI_APPDATA_DIR": os.path.dirname(session_file)}
            email = vault_account.vault_email(person)
            with contextlib.suppress(*SERVICE_ERRORS):  # then the login decides
                if email not in {(v.get("email") or "").strip().lower() for v in _list_vault_users()}:
                    return {"error": f"{person} has no vault. The admin can add one in Household."}, 404
            password = member_escrow.open_password(person, key)
        elif not password and env_cfg.get("VAULT_OWNER_PASSWORD_MANAGED") == "true":
            password = member_escrow.open_password(env_cfg.get("NEXTCLOUD_ADMIN_USER") or "admin", key)
            email = env_cfg["VAULT_OWNER_EMAIL"]
    except (member_escrow.EscrowError, KeyError) as e:
        return {"error": f"HomeBrain could not read the vault password: {e}"}, 409
    if not password:
        return {"error": "HomeBrain does not know this vault's password. "
                         "The owner unlocks it in the dashboard: Settings, Vault."}, 400
    email = (email or env_cfg.get("VAULT_OWNER_EMAIL") or _vault_first_user_email()).strip().lower()
    if not email:
        return {"error": "email required"}, 400

    secret = {"timeout": 60, "BW_PASSWORD": password, **where}
    try:
        proc = None
        if (_vault_bw_status(**where).get("userEmail") or "").lower() == email:
            proc = _vault_bw("unlock", "--raw", "--passwordenv", "BW_PASSWORD", **secret)
        if proc is None or proc.returncode:
            _vault_bw("logout", timeout=60, **where)  # fails when nobody is logged in
            proc = _vault_bw("config", "server", _vault_bw_url(), timeout=60, **where)
            if not proc.returncode:
                proc = _vault_bw("login", "--raw", email, "--passwordenv", "BW_PASSWORD", **secret)
    except subprocess.TimeoutExpired:
        return {"error": "bw operation timed out"}, 504

    if proc.returncode != 0:
        if person:
            return {"error": f"HomeBrain does not know the password of {person}'s vault: they changed it in the "
                             "Bitwarden app. It opens again with the password HomeBrain gave them."}, 409
        # `bw` prints a hard error line we can surface — usually
        # "Username or password is incorrect" or a server-reachability hint.
        detail = (proc.stderr or proc.stdout or "").strip()
        # Drop Node deprecation noise from the surfaced message.
        detail = "\n".join(
            ln for ln in detail.splitlines()
            if "DeprecationWarning" not in ln
            and "NODE_TLS_REJECT_UNAUTHORIZED" not in ln
            and "trace-deprecation" not in ln
        ).strip()
        return {"error": "unlock failed", "detail": detail[:300]}, 401

    token = proc.stdout.strip()
    if not token:
        return {"error": "no session token returned"}, 502

    os.makedirs(os.path.dirname(session_file), exist_ok=True)
    fd = os.open(session_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, token.encode())
    finally:
        os.close(fd)
    try:
        import pwd
        hb_uid = pwd.getpwnam("homebrain").pw_uid
        os.chown(session_file, hb_uid, hb_uid)
    except Exception:
        pass
    return {"status": "unlocked"}, 200


@app.route("/api/vault/mcp/wire-up", methods=["POST"])
@limiter.limit("5 per minute")
def vault_mcp_wire_up():
    """Register the Vault MCP server with the local OpenClaw daemon via
    integrations._openclaw_mcp_set. Idempotent — re-running just overwrites the entry.
    Restarts the OpenClaw daemon so it picks up the new MCP server."""
    if not session.get("authenticated"):
        return jsonify({"error": "unauthenticated"}), 401
    if shutil.which("openclaw") is None:
        return jsonify({"error": "openclaw CLI not found"}), 503

    spec = {
        "command": "/usr/bin/python3",
        "args": [f"{INSTALL_DIR}/scripts/mcp-vault.py"],
        "env": {
            "VAULT_URL": _vault_bw_url(),
            "VAULT_SESSION_FILE": VAULT_MCP_SESSION_FILE,
            "VAULT_AUDIT_LOG": "/var/log/homebrain/mcp-vault-audit.log",
            # bw on this box talks to Caddy's `tls internal` cert for
            # vault-homebrain.local; Node's hostname check rejects the
            # untrusted CA. Loopback only — MITM impossible without root.
            "NODE_TLS_REJECT_UNAUTHORIZED": "0",
        },
    }
    ok, msg = integrations._openclaw_mcp_set("homebrain-vault", spec)
    if not ok:
        return jsonify({"error": msg}), 500
    # The gateway hot-reloads MCP servers; no restart.
    return jsonify({"status": "registered", "name": "homebrain-vault"})


@app.route("/api/vault/mcp/unwire", methods=["POST"])
@limiter.limit("5 per minute")
def vault_mcp_unwire():
    if not session.get("authenticated"):
        return jsonify({"error": "unauthenticated"}), 401
    if shutil.which("openclaw") is None:
        return jsonify({"error": "openclaw CLI not found"}), 503
    if not integrations._openclaw_mcp_unset("homebrain-vault"):
        return jsonify({"error": "openclaw config unset failed; see the manager log"}), 500
    return jsonify({"status": "removed"})


@app.route("/api/vault/mcp/lock", methods=["POST"])
@limiter.limit("10 per minute")
def vault_mcp_lock():
    if not session.get("authenticated"):
        return jsonify({"error": "unauthenticated"}), 401
    try:
        if os.path.exists(VAULT_MCP_SESSION_FILE):
            os.remove(VAULT_MCP_SESSION_FILE)
        result = _vault_bw("lock")
        if result.returncode:
            return jsonify({"error": "Saved session removed, but Bitwarden CLI lock failed",
                            "session_removed": True, "cli_exit_code": result.returncode}), 502
    except Exception:
        return jsonify({"error": "Saved session removed, but Bitwarden CLI could not run",
                        "session_removed": not os.path.exists(VAULT_MCP_SESSION_FILE)}), 503
    return jsonify({"status": "locked", "session_removed": True})


@app.route("/api/vault/docs/status")
def vault_docs_status():
    """Report whether the Nextcloud end-to-end-encryption app is enabled and
    whether the canonical encrypted folder exists for the admin user."""
    if not session.get("authenticated"):
        return jsonify({"error": "unauthenticated"}), 401
    info = {"e2ee_enabled": False, "folder_exists": False, "folder_url": ""}
    try:
        nc_cid = compose_ps_q("nextcloud")
        if not nc_cid:
            return jsonify(info)
        out = subprocess.check_output(
            ["docker", "exec", "-u", "www-data", nc_cid,
             "php", "occ", "app:list", "--output=json"],
            stderr=subprocess.DEVNULL, timeout=10,
        ).decode()
        try:
            apps = json.loads(out)
            enabled = apps.get("enabled", {})
            info["e2ee_enabled"] = "end_to_end_encryption" in enabled
        except Exception:
            pass
        # Folder existence: probe the admin user's data dir directly
        env = get_env_config()
        nc_user = env.get("NEXTCLOUD_ADMIN_USER", "admin")
        data_dir = env.get("NEXTCLOUD_DATA_DIR", "/home/homebrain/nextcloud-data")
        folder_path = os.path.join(data_dir, nc_user, "files", "Documents (Encrypted)")
        info["folder_exists"] = os.path.isdir(folder_path)
        if info["e2ee_enabled"] and info["folder_exists"]:
            base = ""
            if is_local_mode():
                base = names.HOME_URLS["nextcloud"]
            else:
                base = f"https://{env.get('NEXTCLOUD_TRUSTED_DOMAINS', '')}"
            info["folder_url"] = f"{base}/apps/files/?dir=/Documents%20(Encrypted)"
    except Exception:
        pass
    return jsonify(info)


@app.route("/api/vault/docs/setup", methods=["POST"])
@limiter.limit("5 per minute")
def vault_docs_setup():
    """Provision the canonical 'Documents (Encrypted)' folder for the admin
    user, and best-effort install + enable Nextcloud's end_to_end_encryption
    app. The folder always gets created (so the user has a known landing
    spot); the E2E app install can fail offline or on a Nextcloud install
    without app-store access, in which case we surface that and let the user
    enable it manually. The folder still works as a private folder; users
    can mark it for E2EE in the Nextcloud desktop client once the app is
    enabled. Idempotent."""
    if not session.get("authenticated"):
        return jsonify({"error": "unauthenticated"}), 401
    try:
        nc_cid = compose_ps_q("nextcloud")
        if not nc_cid:
            return jsonify({"error": "Nextcloud container not running"}), 503

        # 1. Best-effort enable end_to_end_encryption. Don't fail the whole
        # request if the app store isn't reachable.
        e2ee_enabled = False
        e2ee_error = ""
        try:
            inst = subprocess.run(
                ["docker", "exec", "-u", "www-data", nc_cid,
                 "php", "occ", "app:install", "end_to_end_encryption"],
                capture_output=True, text=True, timeout=60,
            )
            en = subprocess.run(
                ["docker", "exec", "-u", "www-data", nc_cid,
                 "php", "occ", "app:enable", "end_to_end_encryption"],
                capture_output=True, text=True, timeout=30,
            )
            if en.returncode == 0:
                e2ee_enabled = True
            else:
                # Concatenate the most useful diagnostic from both calls.
                e2ee_error = (inst.stdout + inst.stderr + en.stdout + en.stderr).strip()[:300]
        except subprocess.TimeoutExpired:
            e2ee_error = "occ command timed out"

        # 2. Always create the folder via host filesystem + files:scan.
        env = get_env_config()
        nc_user = env.get("NEXTCLOUD_ADMIN_USER", "admin")
        data_dir = env.get("NEXTCLOUD_DATA_DIR", "/home/homebrain/nextcloud-data")
        folder_path = os.path.join(data_dir, nc_user, "files", "Documents (Encrypted)")
        os.makedirs(folder_path, exist_ok=True)
        try:
            subprocess.check_call(
                ["chown", "-R", "33:33", folder_path], stderr=subprocess.DEVNULL,
            )
        except Exception:
            pass
        subprocess.run(
            ["docker", "exec", "-u", "www-data", nc_cid,
             "php", "occ", "files:scan", f"--path={nc_user}/files/Documents (Encrypted)"],
            stderr=subprocess.DEVNULL, stdout=subprocess.DEVNULL, timeout=120,
        )

        return jsonify({
            "status": "ready",
            "folder": "Documents (Encrypted)",
            "e2ee_app_enabled": e2ee_enabled,
            "e2ee_hint": (
                "" if e2ee_enabled else
                "End-to-end encryption app could not be installed automatically "
                "(usually because the app store is unreachable). Folder created "
                "regardless — install end_to_end_encryption from your Nextcloud "
                "Apps page, then mark the folder as encrypted in the desktop "
                "client. Detail: " + (e2ee_error or "no further detail")
            ),
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500


def caddy_ca_pem():
    """Caddy internal CA root. Returns (pem_bytes, error, http_status)."""
    try:
        cid = compose_ps_q("caddy")
        if not cid:
            return b"", "Caddy container not running.", 503
        pem = subprocess.check_output(
            ["docker", "exec", cid, "cat",
             "/data/caddy/pki/authorities/local/root.crt"],
            stderr=subprocess.DEVNULL, timeout=5,
        )
        if not pem.strip().startswith(b"-----BEGIN"):
            return b"", "CA not yet generated — try again in 30 s.", 503
        return pem, "", 200
    except subprocess.CalledProcessError:
        return b"", "CA not available yet.", 503
    except Exception as e:
        return b"", f"Error: {e}", 500


@app.route("/api/vault/local-ca")
@limiter.limit("20 per minute")
def vault_local_ca():
    """Serve the Caddy-issued internal CA root so phones can trust this
    box's HTTPS names. Master-password gated. Available in both modes —
    a remote-mode box still serves homebrain.local on the LAN. Returns 503
    if Caddy hasn't minted the CA yet (first boot)."""
    if not session.get("authenticated"):
        abort(401)
    pem, err, status = caddy_ca_pem()
    if status != 200:
        return err, status
    return Response(
        pem,
        mimetype="application/x-pem-file",
        headers={
            "Content-Disposition": 'attachment; filename="homebrain-ca.pem"',
        },
    )


@app.route("/api/vault/bootstrap", methods=["POST"])
@limiter.limit("5 per minute")
def vault_bootstrap():
    """Create the first vault user via the admin API, then disable signups.
    Idempotent: returns {already_bootstrapped: true} if any user already exists.
    """
    if not session.get("authenticated"):
        return jsonify({"error": "unauthenticated"}), 401

    data = request.get_json(silent=True) or {}
    email = (data.get("email") or "").strip().lower()
    if not email or "@" not in email:
        return jsonify({"error": "valid email required"}), 400

    try:
        existing = _list_vault_users()
        if existing:
            return jsonify({"already_bootstrapped": True, "users": len(existing)})
        r = _vault_admin_client().request("POST", "/admin/invite", json={"email": email})
        if r.status_code not in (200, 201, 302):
            return jsonify({"error": f"Vault invite failed (HTTP {r.status_code})"}), 502
        update_env_var("VAULT_SIGNUPS_ALLOWED", "false")
        return jsonify({"status": "invited", "email": email,
                        "next": "Open the vault to finish registration, then link it in Household."})
    except household.HouseholdError as e:
        return jsonify({"error": str(e)}), 503


@app.route("/api/redis/status")
def redis_status():
    try:
        status = subprocess.check_output(["bash", SCRIPT_UTILITIES, "redis_status"]).decode().strip()
        return jsonify({"status": status})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)})

@app.route("/api/redis/configure", methods=["POST"])
@limiter.limit("5 per minute")
def redis_configure():
    if task_running():
        return jsonify({"error": "Task running"}), 409

    cmd = f"bash {SCRIPT_UTILITIES} redis_configure >> {LOG_FILES['setup']} 2>&1"
    if not start_background_task("Configure Redis", cmd, "setup"):
        return jsonify({"error": "Task running"}), 409
    return jsonify({"status": "started"})


# --- Routes: Nuclear Reset (Factory Wipe) ---
# EXTREMELY DANGEROUS — only after full multi-factor confirmation in the UI.
@app.route("/api/system/nuclear-reset", methods=["POST"])
@limiter.limit("1 per 10 minutes")
def nuclear_reset():
    if not session.get("authenticated"):
        return jsonify({"error": "unauthenticated"}), 401

    if task_running():
        return jsonify({"error": "Another task is already running"}), 409

    data = request.get_json(silent=True) or {}

    # 1. Verify current master password (constant-time comparison)
    env = get_env_config()
    current_pw = data.get("current_password", "")
    expected_pw = env.get("MANAGER_PASSWORD", "")
    if not current_pw or not expected_pw or not hmac.compare_digest(current_pw, expected_pw):
        time.sleep(2)
        return jsonify({"error": "Invalid current password"}), 401

    # 2. Verify exact confirmation phrase (case-sensitive, no trimming)
    if data.get("confirmation_phrase") != "DESTROY ALL DATA":
        return jsonify({"error": "Confirmation phrase did not match exactly"}), 400

    # 3. Read wipe flags (defaults per plan)
    wipe_models  = bool(data.get("wipe_ai_models", True))
    wipe_runtime = bool(data.get("wipe_ai_runtime", False))

    # 4. Ensure script is executable
    subprocess.run(["chmod", "+x", SCRIPT_NUCLEAR], check=False)

    # 5. Launch the nuclear script in background
    # We pass the two booleans as arguments (the script treats any non-"true" as false)
    # Log primarily to dedicated nuclear log (also visible in setup log via the UI if needed)
    nuclear_log = LOG_FILES.get("nuclear", LOG_FILES["setup"])
    cmd = (
        f"bash {shlex.quote(SCRIPT_NUCLEAR)} "
        f"{shlex.quote('true' if wipe_models else 'false')} "
        f"{shlex.quote('true' if wipe_runtime else 'false')} "
        f">> {shlex.quote(nuclear_log)} 2>&1"
    )

    if not start_background_task("Nuclear Reset (Factory Wipe)", cmd, "setup"):
        return jsonify({"error": "Another task is already running"}), 409

    # Immediately invalidate this session (device will reboot anyway)
    session.clear()

    return jsonify({
        "status": "started",
        "message": "Nuclear reset initiated. Device will reboot when complete."
    })


# What a household call into Vaultwarden or Home Assistant can raise. Caught per
# service so a failure there is reported beside what already succeeded.
SERVICE_ERRORS = (household.HouseholdError, vault_admin.VaultAdminError, requests.RequestException)


def account_mutation(function):
    @wraps(function)
    def guarded(*args, **kwargs):
        with owner_vault.account_lock():
            return function(*args, **kwargs)
    return guarded


# --- Master password rotation ---
# One engine, two entry points: the authenticated change-password route below
# and the recovery-phrase reset further down. Both hand the new password to
# rotate_master_password.sh, which re-credentials every live service that
# derives from the master password.

def _launch_master_rotation(new_password):
    """Run rotate_master_password.sh as a tracked background task.

    The password crosses the process boundary in a 0600 temp file whose path is
    argv $1 — never on the command line or in the environment, so it cannot
    leak through `ps` or journald. The script shreds the file on exit.
    """
    fd, secrets_path = tempfile.mkstemp(prefix="hb_rotate_", suffix=".tmp")
    try:
        os.write(fd, new_password.encode("utf-8"))
    finally:
        os.close(fd)
    os.chmod(secrets_path, 0o600)

    subprocess.run(["chmod", "+x", SCRIPT_ROTATE], check=False)
    cmd = (
        f"bash {shlex.quote(SCRIPT_ROTATE)} {shlex.quote(secrets_path)} "
        f">> {shlex.quote(LOG_FILES['setup'])} 2>&1"
    )
    if start_background_task("Master Password Rotation", cmd, "setup"):
        return True
    try:
        os.remove(secrets_path)
    except OSError:
        pass
    return False


@app.route("/api/system/master-password", methods=["POST"])
# Same bucket as /login: this is a current-password check by someone who
# already holds the session, so the tight recovery bucket would only punish
# typos. Repeat *successful* rotations are bounded by the task-running 409
# below, not by the limiter.
@limiter.limit("5 per minute")
def change_master_password():
    """Deliberate master-password change by a logged-in user who knows the
    current one. Session-gated by security_middleware — deliberately NOT in its
    whitelist; the break-glass path for a *forgotten* password is
    /api/recovery/reset.

    Unlike that path this does NOT pre-write MANAGER_PASSWORD and does NOT
    clear the session:

    * No pre-write — the caller still knows the old password, so there is no
      lockout to pre-empt. Leaving MANAGER_PASSWORD to the script's own step
      preserves its guarantee that a MariaDB failure aborts *before* any .env
      write, leaving the box exactly as it was.
    * No session clear — the script rewrites MANAGER_PASSWORD partway through,
      so for a few seconds neither password would work; logging the user out
      into that window strands them. There is one session and it belongs to the
      person doing the change.
    """
    if not session.get("authenticated"):
        return jsonify({"error": "unauthenticated"}), 401

    if task_running():
        return jsonify({"error": "Another task is already running"}), 409

    data = request.get_json(silent=True) or {}
    current_pw = data.get("current_password", "")
    new_password = data.get("new_password", "")

    # Compare as bytes like the login handler does — compare_digest raises
    # TypeError on a non-ASCII str, which a typo in the form could otherwise
    # turn into a 500.
    expected_pw = get_env_config().get("MANAGER_PASSWORD", "")
    if not current_pw or not expected_pw or not hmac.compare_digest(
            current_pw.encode(), expected_pw.encode()):
        time.sleep(2)  # match the login-handler timing penalty
        return jsonify({"error": "Invalid current password"}), 401

    if not recovery.is_valid_new_password(new_password):
        return jsonify({"error": f"Invalid new password. {recovery.NEW_PASSWORD_RULE}"}), 400

    # A no-op rotation would still restart containers and kick off a full
    # backup, so refuse it rather than doing all that work for nothing.
    if (hmac.compare_digest(new_password.encode(), current_pw.encode())
            and not (owner_vault.STATE_DIR / "master_rotation_pending").exists()):
        return jsonify({"error": "That is already your current password."}), 400

    if not _launch_master_rotation(new_password):
        return jsonify({"error": "Another task is already running"}), 409

    logging.warning("SECURITY: master password changed by an authenticated user from %s",
                    request.remote_addr)

    return jsonify({
        "status": "started",
        "message": ("Rotation started. Watch the status banner — until it finishes, "
                    "your old password is still the live one.")
    })


@app.route("/api/ha/password/adopt", methods=["POST"])
@limiter.limit("3 per minute")
def ha_password_adopt():
    """Set Home Assistant's login to the master password and take ownership.

    The repair behind the self-test's Home Assistant row. Scoped on purpose:
    the alternative the row used to offer was "set a new master password",
    which changes the password on every service in the house to correct the
    one that drifted.

    Restarts Home Assistant — the credential is cached in memory, so the
    change is not live until it comes back, and utilities.sh proves it with a
    real login before reporting success.
    """
    try:
        r = subprocess.run(
            ["bash", SCRIPT_UTILITIES, "ha_adopt_password"],
            capture_output=True, text=True, timeout=300,
        )
    except subprocess.TimeoutExpired:
        return jsonify({"error": "Home Assistant did not come back in time."}), 500
    try:
        # utilities.sh logs to stderr and puts only the verdict on stdout.
        out = json.loads((r.stdout or "").strip().splitlines()[-1])
    except (ValueError, IndexError):
        return jsonify({"error": "Could not change the Home Assistant password."}), 500
    if not out.get("ok"):
        return jsonify({"error": out.get("message", "The change was refused.")}), 400
    return jsonify({"status": "success", "message": out.get("message", "")})


@app.route("/api/system/selftest", methods=["POST"])
@limiter.limit("6 per minute")
def system_selftest():
    """Check the claims the box makes, through the real interfaces.

    Slow on purpose — it logs in to three services and may talk to the off-site
    remote — so it is a button, not a poll. The rate limit is what keeps it
    from being used as one.
    """
    installed = get_local_version()
    channel = installed.get("channel", "")
    latest = ""
    if channel == "beta":
        # update.sh records the installed commit; files from before it don't
        # have one, which check_version reports as unknown.
        local = installed.get("commit") or "unknown"
    else:
        local = installed.get("ref", "")
    try:
        if channel == "beta":
            r = requests.get(f"{REPO_API_URL}/commits/main", timeout=5)
            if r.status_code == 200:
                latest = r.json().get("sha", "")
        else:
            r = requests.get(f"{REPO_API_URL}/releases/latest", timeout=5)
            if r.status_code == 200:
                latest = r.json().get("tag_name", "")
    except Exception:
        pass  # check_version reports this as "could not tell", not as a pass
    return jsonify(selftest.run_all(
        get_env_config(),
        storage_dir=backup_storage_dir(),
        local_version=local,
        latest_version=latest,
        channel=channel,
    ))


@app.route("/api/system/suggest-password", methods=["GET"])
@limiter.limit("30 per hour")
def suggest_master_password():
    """A memorable candidate password (B1 word passphrase). Generated ones
    always satisfy NEW_PASSWORD_RE, which hand-typed ones often do not.

    Deliberately not under /api/recovery/* — that prefix is the break-glass
    family with its own pre-auth whitelist and LAN-origin rule; this is an
    ordinary session-gated helper."""
    if not session.get("authenticated"):
        return jsonify({"error": "unauthenticated"}), 401
    try:
        return jsonify({"password": recovery.generate_password()})
    except recovery.RecoveryError as e:
        return jsonify({"error": str(e)}), 500


# --- Routes: Recovery Phrase ---
# Break-glass recovery for a forgotten master password. See
# docs/plans/RECOVERY_PHRASE.md. The verify/reset pair is reachable pre-auth
# (whitelisted in security_middleware) but LAN-origin-only by default and
# strictly rate-limited; status/regenerate are management actions for a
# logged-in user. The phrase is an INDEPENDENT secret stored only as a scrypt
# hash — recovery rotates the master password across the stack; it does NOT
# decrypt per-user Vaultwarden vaults (those are end-to-end encrypted).

RECOVERY_REMOTE_ENV = "RECOVERY_ALLOW_REMOTE"


def _recovery_configured():
    env = get_env_config()
    return bool(env.get("RECOVERY_SCRYPT_HASH") and env.get("RECOVERY_SCRYPT_SALT")
                and env.get("RECOVERY_PARAMS"))


def _activation_phone_counts():
    """Household members and how many have a Nextcloud device.

    Nextcloud down → unknown, so the phone row stays rather than lying as done.
    """
    env = get_env_config()
    admin = env.get("NEXTCLOUD_ADMIN_USER", "")
    try:
        accounts = nc_occ_json("user:list", "--info") or {}
    except NextcloudError:
        return 0, 0, True
    members = [uid for uid in accounts
               if uid != admin and uid not in RESERVED_MEMBERS]
    with_device = 0
    for uid in members:
        try:
            tokens = nc_occ_json("user:auth-tokens:list", uid) or []
            if tokens:
                with_device += 1
        except NextcloudError:
            pass
    return len(members), with_device, False


def activation_household_list():
    """Names and device counts — not issued passwords. Returns (dict, status)."""
    env = get_env_config()
    admin = env.get("NEXTCLOUD_ADMIN_USER", "")
    try:
        accounts = nc_occ_json("user:list", "--info") or {}
    except NextcloudError as e:
        return {"ok": False, "unavailable": True, "hint": str(e)}, 503
    members = []
    for uid, acct in accounts.items():
        if uid == admin or uid in RESERVED_MEMBERS:
            continue
        devices = 0
        try:
            tokens = nc_occ_json("user:auth-tokens:list", uid) or []
            devices = len(tokens)
        except NextcloudError:
            pass
        members.append({
            "user": uid,
            "name": (acct or {}).get("display_name") or uid,
            "devices": devices,
        })
    return {"ok": True, "members": members}, 200


def activation_status():
    env = get_env_config()
    members, with_device, unknown = _activation_phone_counts()
    return activation.payload(
        has_gpu=has_gpu(),
        recovery_configured=_recovery_configured(),
        wordlist_ok=recovery.wordlist_ok(),
        telegram_paired=activation.telegram_is_paired(),
        backup_scheduled=activation.backup_is_scheduled(),
        offsite_enabled=activation.offsite_is_enabled(env),
        skips=activation.load_skips(),
        remote_on=bool(env.get("MESH_DOMAIN")),
        phone_members=members,
        phone_with_device=with_device,
        phone_unknown=unknown,
    )


@app.route("/api/activation")
def api_activation():
    return jsonify(activation_status())


@app.route("/api/activation/skip", methods=["POST"])
@limiter.limit("20 per minute")
def api_activation_skip():
    step = ((request.get_json(silent=True) or {}).get("step") or "").strip()
    ok, err = activation.set_skip(step)
    if not ok:
        return jsonify({"error": err}), 400
    return jsonify({"status": "ok", **activation_status()})


def _recovery_origin_allowed():
    """Recovery is LAN-only unless RECOVERY_ALLOW_REMOTE=true in .env."""
    if _is_lan_request():
        return True
    return get_env_config().get(RECOVERY_REMOTE_ENV, "false").lower() == "true"


def _verify_recovery_phrase(phrase):
    env = get_env_config()
    return recovery.verify_phrase(
        phrase,
        env.get("RECOVERY_SCRYPT_SALT", ""),
        env.get("RECOVERY_SCRYPT_HASH", ""),
        env.get("RECOVERY_PARAMS", ""),
    )


@app.route("/api/recovery/verify", methods=["POST"])
@limiter.limit("5 per hour")
def recovery_verify():
    """Non-committal check of a recovery phrase (drives the reset-form UX)."""
    if not _recovery_origin_allowed():
        return jsonify({"error": "Recovery is restricted to local network access."}), 403
    if not _recovery_configured():
        return jsonify({"error": "No recovery phrase is configured on this device."}), 404
    data = request.get_json(silent=True) or {}
    if _verify_recovery_phrase(data.get("phrase", "")):
        return jsonify({"valid": True})
    time.sleep(2)  # match the login-handler timing penalty
    return jsonify({"valid": False, "error": "Recovery phrase did not match."}), 401


@app.route("/api/recovery/reset", methods=["POST"])
@limiter.limit("5 per hour")
def recovery_reset():
    """Verify the phrase, restore dashboard login immediately, then rotate the
    whole stack in the background."""
    if not _recovery_origin_allowed():
        return jsonify({"error": "Recovery is restricted to local network access."}), 403
    if not _recovery_configured():
        return jsonify({"error": "No recovery phrase is configured on this device."}), 404
    if task_running():
        return jsonify({"error": "Another task is already running"}), 409

    data = request.get_json(silent=True) or {}
    phrase = data.get("phrase", "")
    new_password = data.get("new_password", "")

    # Re-verify here — never trust a prior /verify call (stateless across workers).
    if not _verify_recovery_phrase(phrase):
        time.sleep(2)
        return jsonify({"error": "Recovery phrase did not match."}), 401

    if not recovery.is_valid_new_password(new_password):
        return jsonify({"error": f"Invalid new password. {recovery.NEW_PASSWORD_RULE}"}), 400

    # 0. Adopt the phrase as a backup key if this box never had one.
    #
    #    A box provisioned before BACKUP_UNLOCK shipped stores the phrase only
    #    as a scrypt hash, and a wrap key cannot be derived from a hash — so
    #    enablement normally needs the owner to type the phrase in Settings.
    #    This handler is the one place that already HAS the plaintext, and it is
    #    also the exact moment BACKUP_UNLOCK.md §1 was written about: the owner
    #    has just proved they forgot their password, and the rotation below
    #    starts a full backup. Without this, that backup is sealed under the new
    #    master password alone, so the phrase they just used still would not
    #    open it — the nightmare window the whole feature exists to close.
    #
    #    Before _launch_master_rotation on purpose: backup.sh reads .env at
    #    start, so the keys must be on disk before the rotation fires it.
    #    Only when absent — re-minting would move the salt and orphan the
    #    recovery wrap on archives the current phrase can already open.
    #    Best-effort: a failure here must never block a password reset.
    _env = get_env_config()
    if not (_env.get("RECOVERY_BACKUP_KEY") and _env.get("RECOVERY_BACKUP_SALT")):
        try:
            for k, v in recovery.backup_unlock_record(phrase).items():
                update_env_var(k, v)
            logging.info("Recovery reset also enabled backup unlock for this box.")
        except Exception as e:
            logging.warning("Could not enable backup unlock during recovery reset: %s", e)

    # 1. Restore dashboard access immediately and independently. MANAGER_PASSWORD
    #    is login-only (no container consumes it), so this cannot desync anything
    #    and guarantees the user is back in even if the stack rotation below
    #    partially fails. Then drop the (now stale) session.
    update_env_var("MANAGER_PASSWORD", new_password)
    session.clear()

    # 2. Rotate the rest of the stack in the background.
    if not _launch_master_rotation(new_password):
        logging.error("Recovery accepted but rotation could not start: another task is running")

    # Out-of-band security event: the root credential was reset via recovery.
    logging.warning("SECURITY: master password reset via recovery phrase from %s",
                    request.remote_addr)

    return jsonify({
        "status": "started",
        "message": ("Recovery accepted. Log in with your new password — "
                    "the full stack rotation is finishing in the background.")
    })


@app.route("/api/recovery/status", methods=["GET"])
def recovery_status():
    env = get_env_config()
    return jsonify({
        "configured": _recovery_configured(),
        "backup_unlock": bool(env.get("RECOVERY_BACKUP_KEY") and env.get("RECOVERY_BACKUP_SALT")),
        "created_at": env.get("RECOVERY_CREATED_AT"),
        "word_count": env.get("RECOVERY_WORD_COUNT"),
        "wordlist_ok": recovery.wordlist_ok(),
        "remote_allowed": env.get(RECOVERY_REMOTE_ENV, "false").lower() == "true",
    })


@app.route("/api/recovery/enable-backup-unlock", methods=["POST"])
@limiter.limit("5 per hour")
def recovery_enable_backup_unlock():
    """Store a wrap key for an already-minted phrase. Session-gated.

    Existing boxes only have the verifier hash; they cannot grow a wrap key
    from it. The owner types the phrase once. Does not rotate the phrase.
    """
    if not session.get("authenticated"):
        return jsonify({"error": "unauthenticated"}), 401
    if not _recovery_configured():
        return jsonify({"error": "No recovery phrase is configured on this device."}), 404
    env = get_env_config()
    if env.get("RECOVERY_BACKUP_KEY") and env.get("RECOVERY_BACKUP_SALT"):
        return jsonify({
            "status": "ok",
            "backup_unlock": True,
            "backup_started": False,
            "message": "Backup unlock is already enabled.",
        })
    phrase = (request.get_json(silent=True) or {}).get("phrase", "")
    if not _verify_recovery_phrase(phrase):
        time.sleep(2)
        return jsonify({"error": "Recovery phrase did not match."}), 401
    rec = recovery.backup_unlock_record(phrase)
    for k, v in rec.items():
        update_env_var(k, v)
    cmd = f"bash {SCRIPT_BACKUP} --strategy full >> {LOG_FILES['backup']} 2>&1"
    backup_started = start_background_task("Full System Backup", cmd, "backup")
    return jsonify({
        "status": "ok",
        "backup_unlock": True,
        "backup_started": backup_started,
        "message": ("The next backup will open with this phrase. Archives already "
                    "on the drive still need the master password that encrypted them."),
    })


@app.route("/api/recovery/regenerate", methods=["POST"])
@limiter.limit("5 per hour")
@account_mutation
def recovery_regenerate():
    """Mint a NEW phrase, return it once, replace the stored hash. The old
    phrase can never be revealed (only its hash is stored) — only regenerated."""
    try:
        old_key = get_env_config().get("RECOVERY_BACKUP_KEY", "")
        phrase = recovery.generate_phrase()
        record = recovery.build_recovery_record(
            phrase, recovery.DEFAULT_PHRASE_WORDS, time.time())
        # Escrow is tiny: re-wrap before .env commit. Archives stay after
        # the point of no return (BACKUP_UNLOCK.md §8.4).
        if old_key and member_escrow.sealed_uids():
            member_escrow.rewrap(old_key, record["RECOVERY_BACKUP_KEY"])
        for k, v in record.items():
            update_env_var(k, v)
    except member_escrow.EscrowError as e:
        return jsonify({"error": f"Could not re-wrap member vault recovery: {e}"}), 500
    except Exception as e:
        return jsonify({"error": f"Could not generate recovery phrase: {e}"}), 500
    # Detached, and deliberately AFTER the point of no return: the rewrap
    # rewrites every local archive, which is far too slow for a request, and a
    # failure here must never cost the user the phrase we just minted — .env
    # already holds its hash, so a 500 would leave them with a phrase nobody
    # has ever seen. The next backup is the backstop (BACKUP_UNLOCK.md §8.4).
    threading.Thread(target=_rewrap_local_archives, args=(
        get_env_config().get("MASTER_PASSWORD", ""),
        record["RECOVERY_BACKUP_KEY"],
        record["RECOVERY_BACKUP_SALT"],
    ), daemon=True).start()
    return jsonify({"status": "ok", "recovery_phrase": phrase})


# --- Routes: Phone photo backup & household members ---
class NextcloudError(Exception):
    """An occ command said no. The message is meant for the dashboard."""


def nc_occ(*args, env_extra=None, timeout=60):
    """Run an occ command in the Nextcloud container."""
    nc_cid = compose_ps_q("nextcloud")
    if not nc_cid:
        raise NextcloudError("Nextcloud is not running")
    cmd = ["docker", "exec", "-i", "-u", "www-data"]
    for k, v in (env_extra or {}).items():
        cmd += ["-e", f"{k}={v}"]
    return subprocess.run(cmd + [nc_cid, "php", "occ", *args],
                          capture_output=True, text=True, timeout=timeout)


def member_app_urls(env):
    # A phone may leave the LAN even if the owner opens Household at home.
    if env.get("MESH_DOMAIN") and env.get("DEPLOYMENT_MODE") != "local":
        urls = mesh.urls(env["MESH_DOMAIN"])
        return {"vault_url": urls["vault"], "home_url": urls["homeassistant"]}
    return {"vault_url": _vault_public_url(), "home_url": _ha_public_url()}


def nc_client_url(env):
    """The address to hand a phone, and whether it works away from home.

    Prefer the away address: a phone that only syncs inside the house is not a photo
    backup. The LAN fallback is https://nc-homebrain.local; the phone will ask
    about this box's certificate unless its CA has been installed."""
    if env.get("MESH_DOMAIN"):
        if env.get("DEPLOYMENT_MODE") == "local":
            return names.HOME_URLS["nextcloud"], False
        return mesh.urls(env["MESH_DOMAIN"])["nextcloud"], True
    domains = env.get("NEXTCLOUD_TRUSTED_DOMAINS", "").split()
    if domains:
        return f"https://{domains[0]}", True
    return names.HOME_URLS["nextcloud"], False


# Nextcloud's built-in preview list, plus HEIC. Kept whole because setting the
# config key replaces the built-in list instead of extending it.
PREVIEW_PROVIDERS = [
    "OC\\Preview\\MarkDown", "OC\\Preview\\TXT", "OC\\Preview\\OpenDocument",
    "OC\\Preview\\PNG", "OC\\Preview\\JPEG", "OC\\Preview\\GIF",
    "OC\\Preview\\BMP", "OC\\Preview\\XBitmap", "OC\\Preview\\Krita",
    "OC\\Preview\\WebP", "OC\\Preview\\HEIC",
]


def ensure_photo_settings():
    """Box-level settings the photo grid needs, asserted where a phone is about
    to start filling it. Idempotent, so a box that predates them heals itself.

    Not per-pairing facts — they are settings that happen to have a natural
    moment to be checked."""
    # Photos ships enabled, but say so out loud rather than assume it.
    nc_occ("app:enable", "photos")
    # A phone camera roll is the heaviest thing this box will ever preview.
    # Nextcloud's 4096px default renders 16MP thumbnails nobody looks at; the
    # Photos grid never asks for a fraction of that.
    for key in ("preview_max_x", "preview_max_y"):
        nc_occ("config:system:set", key, "--value", "2048")
    # HEIC is what every current iPhone shoots, and Nextcloud's built-in
    # provider list does not include it — those photos upload fine and then sit
    # in the grid as generic file icons. imagick already carries the delegate,
    # so this costs nothing but saying so.
    #
    # Setting the key REPLACES the built-in list rather than adding to it, so
    # the whole set has to be written or every other format loses its previews.
    # Movie is deliberately absent: it needs ffmpeg, which is not in the
    # Nextcloud image, and adding a runtime dependency is a bigger decision
    # than a config line.
    # Cleared first so a shorter list later cannot leave stale entries behind.
    nc_occ("config:system:delete", "enabledPreviewProviders")
    for i, provider in enumerate(PREVIEW_PROVIDERS):
        nc_occ("config:system:set", "enabledPreviewProviders", str(i),
               "--value", provider)


def qr_code(text):
    try:
        qr = subprocess.run(
            ["qrencode", "-t", "SVG", "-m", "1", "-o", "-"],
            input=text, capture_output=True, text=True, timeout=10, check=True,
        ).stdout
    except FileNotFoundError:
        raise NextcloudError("qrencode is not installed — run a system update")
    except subprocess.CalledProcessError as e:
        raise NextcloudError(f"Could not draw the QR code: {e.stderr[:200]}")
    return "data:image/svg+xml;base64," + base64.b64encode(qr.encode()).decode()


def pairing_payload(user, password, env):
    """Mint a single-phone app password and draw it as a login QR code.

    The token is returned once and never written to disk. It goes to qrencode
    on stdin, not argv, so it does not sit in the process table either.

    A Nextcloud app password carries its account's full rights — it is not
    scoped to files — so minting one for the admin account would put the Vault
    and every other account behind a QR code held up to a phone camera. The
    admin account runs `occ` and holds the Vault; it is never a phone's login.
    Every pairing route funnels through here so the rule cannot be forgotten."""
    if user and user.lower() == env.get("NEXTCLOUD_ADMIN_USER", "").lower():
        raise NextcloudError(
            "The owner's account cannot be paired to a phone — add yourself as "
            "a person and pair that account instead")
    # Named so the revoke list reads as devices instead of a row of identical
    # "cli" entries — occ's default name. Losing a phone is the moment this
    # matters, and that is the worst moment to be guessing which token is which.
    proc = nc_occ("user:add-app-password", user, "--password-from-env",
                  "--name", f"Phone paired {datetime.now():%-d %b %Y}",
                  env_extra={"OC_PASS": password})
    out = proc.stdout.strip().splitlines()
    if proc.returncode != 0 or not out:
        raise NextcloudError(f"Could not create an app password: {proc.stderr.strip()[:200]}")
    token = out[-1].split()[-1]
    if len(token) < 20:
        raise NextcloudError("Nextcloud returned an unexpected app password")

    url, remote = nc_client_url(env)
    return {"qr": qr_code(f"nc://login/server:{url}&user:{user}&password:{token}"),
            "url": url, "user": user, "remote": remote,
            "needs_mesh_app": remote and bool(env.get("MESH_DOMAIN"))}


# HomeBrain is deliberately single-admin: one master password opens the
# dashboard. A household member gets files always, and vault / Home Assistant
# only when the owner ticks them. They never get the dashboard.
MEMBER_ID = re.compile(r"^[a-z0-9][a-z0-9._-]{1,31}$")
# Nextcloud's own uid charset: case, '@', 1–64 chars. MEMBER_ID is what
# HomeBrain will mint; hand-made accounts were never asked to satisfy it.
# Leading alphanumeric so `occ` cannot read the uid as a flag.
NC_UID = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._@-]{0,63}$")
RESERVED_MEMBERS = {"replica"}   # the off-site receiver account, not a person


def member_password():
    """A memorable password, or a random one if the wordlist is missing — a
    missing asset must not stop someone adding their partner to the box."""
    try:
        return recovery.generate_password()
    except recovery.RecoveryError:
        return "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(16))


def _services_from_body(body, default=("files",)):
    raw = body.get("services")
    if raw is None:
        return list(default)
    if not isinstance(raw, list):
        return []
    out = []
    for s in raw:
        s = str(s).strip().lower()
        if s in ("files", "vault", "home") and s not in out:
            out.append(s)
    return out


def _list_vault_users():
    jwt = _vault_admin_jwt()
    if not jwt:
        raise household.HouseholdError("Vault admin is not available")
    r = _vault_admin_client().request("GET", "/admin/users", timeout=10)
    if r.status_code == 429:
        # Vaultwarden rate-limits the admin endpoint (a handful of logins per
        # five minutes, keyed by IP). Reporting that as "no vault accounts"
        # tells the owner their members have no vault.
        raise household.HouseholdError(
            "Vault admin is rate-limited — try again in a few minutes")
    if r.status_code != 200:
        raise household.HouseholdError("Could not list vault accounts")
    data = r.json()
    if isinstance(data, dict):
        data = data.get("users", data.get("data"))
    if not isinstance(data, list):
        raise household.HouseholdError("Vault returned an invalid account list")
    return data


def _ha_token_cached(env):
    if env.get("HA_PASSWORD_MANAGED") != "true":
        return None
    now = int(time.time())
    cached = session.get("ha_admin_token")
    exp = session.get("ha_admin_token_exp", 0)
    if cached and exp > now + 30:
        return cached
    token = household.ha_mint_token(
        env.get("HA_ADMIN_USER") or "admin",
        env.get("HA_ADMIN_PASSWORD") or env.get("MASTER_PASSWORD") or "")
    session["ha_admin_token"] = token
    session["ha_admin_token_exp"] = now + 1700
    return token


def _list_ha_users(env):
    token = _ha_token_cached(env)
    if not token:
        return []
    return household.ha_list_users(token)


def _vault_connect_token(email, password, kdf_iter=None):
    if kdf_iter is None:
        kdf_iter = vault_account.KDF_ITERATIONS
    mp_hash, _ = vault_account.master_password_hash(password, email, kdf_iter)
    r = requests.post(
        f"{_vault_base_url()}/identity/connect/token",
        data={
            "grant_type": "password",
            "username": email,
            "password": mp_hash,
            "scope": "api offline_access",
            "client_id": "web",
            "deviceType": "9",
            "deviceIdentifier": "homebrain-household",
            "deviceName": "HomeBrain",
        },
        headers={"Bitwarden-Client-Version": "2024.6.0"},
        timeout=30)
    body = {}
    try:
        body = r.json()
    except Exception:
        pass
    return r.status_code, body, mp_hash


def _vault_prelogin(email):
    r = requests.post(f"{_vault_base_url()}/identity/accounts/prelogin",
                      json={"email": email}, timeout=10)
    if r.status_code != 200:
        return vault_account.KDF_PBKDF2, vault_account.KDF_ITERATIONS
    data = r.json()
    return data.get("kdf", 0), data.get("kdfIterations") or vault_account.KDF_ITERATIONS


def _create_vault_account(uid, name, password):
    jwt = _vault_admin_jwt()
    if not jwt:
        raise household.HouseholdError("Vault admin is not available")
    email = vault_account.vault_email(uid)
    inv = _vault_admin_client().request("POST", "/admin/invite",
                                      json={"email": email}, timeout=15)
    if inv.status_code not in (200, 201):
        raise household.HouseholdError(
            (inv.text or "Vault invite failed")[:200])
    payload, _ = vault_account.register_payload(uid, name, password)
    # Vaultwarden 1.37.4 removed /identity/accounts/register. With mail off and
    # the invite above on file, send-verification-email returns the token
    # register/finish needs; the name travels in that token, not the payload.
    tok = requests.post(
        f"{_vault_base_url()}/identity/accounts/register/send-verification-email",
        json={"email": email, "name": payload["name"]},
        headers={"Accept": "application/json"}, timeout=15)
    if tok.status_code != 200:
        raise household.HouseholdError(
            (tok.text or "Vault register failed")[:200])
    payload["emailVerificationToken"] = tok.json()
    reg = requests.post(f"{_vault_base_url()}/identity/accounts/register/finish",
                        json=payload, timeout=60)
    if reg.status_code not in (200, 201):
        raise household.HouseholdError(
            (reg.text or "Vault register failed")[:200])
    status, body, _ = _vault_connect_token(email, password)
    if status != 200 or not body.get("access_token"):
        raise household.HouseholdError("Vault account was created but could not log in")
    return email


def _reset_vault_password(uid, old_password, new_password):
    email = vault_account.vault_email(uid)
    kdf, iters = _vault_prelogin(email)
    if kdf != vault_account.KDF_PBKDF2:
        raise household.HouseholdError(
            "this vault uses key settings we did not issue")
    status, body, old_hash = _vault_connect_token(email, old_password, iters)
    verdict = vault_account.probe_verdict(status)
    if verdict != "recoverable":
        return verdict
    enc_key = body.get("Key") or body.get("key")
    if not enc_key:
        raise household.HouseholdError("Vault login did not return the protected key")
    change = vault_account.password_change_payload(
        old_password, new_password, email, enc_key, kdf=kdf, kdf_iterations=iters)
    token = body.get("access_token")
    headers = {"Authorization": f"Bearer {token}",
               "Bitwarden-Client-Version": "2024.6.0"}
    r = requests.post(
        f"{_vault_base_url()}/api/accounts/password",
        json=change, headers=headers, timeout=30)
    if r.status_code not in (200, 201):
        r = requests.post(
            f"{_vault_base_url()}/accounts/password",
            json=change, headers=headers, timeout=30)
    if r.status_code not in (200, 201):
        raise household.HouseholdError("Vault refused the password change")
    status, body, _ = _vault_connect_token(email, new_password)
    if status != 200 or not body.get("access_token"):
        raise household.HouseholdError("Vault password changed but the new one does not log in")
    return "recoverable"


def _probe_vault(uid, env):
    """recoverable / not_recoverable / unknown. Never report "unknown" as a
    definitive no — a rate-limited or unreachable vault would otherwise mark
    a healthy member unrecoverable and make /password refuse to fix it."""
    key = env.get("RECOVERY_BACKUP_KEY", "")
    if not key or not member_escrow.has_blob(uid):
        return "not_recoverable"
    try:
        password = member_escrow.open_password(uid, key)
    except member_escrow.EscrowError:
        return "unknown"          # the blob exists; we just could not read it
    email = vault_account.vault_email(uid)
    try:
        kdf, iters = _vault_prelogin(email)
        if kdf != vault_account.KDF_PBKDF2:
            return "not_recoverable"
        status, _, _ = _vault_connect_token(email, password, iters)
    except requests.RequestException:
        return "unknown"
    return vault_account.probe_verdict(status)


def _cached_vault_probe(uid, env):
    now = time.time()
    cache = session.get("vault_probe") or {}
    hit = cache.get(uid)
    if hit and now - hit.get("t", 0) < 180:
        return hit.get("v", "unknown")
    verdict = _probe_vault(uid, env)
    cache[uid] = {"t": now, "v": verdict}
    session["vault_probe"] = cache
    return verdict


def _seal_password(uid, password, env):
    key = env.get("RECOVERY_BACKUP_KEY", "")
    if not key:
        raise household.HouseholdError(
            "Backup unlock is not enabled — HomeBrain cannot keep a recoverable vault password")
    member_escrow.seal(uid, password, key)


def _nc_password_works(uid, password, env):
    """Ask Nextcloud, over OCS, whether these are really their credentials.

    Sealing a password nobody verified is how a mistyped one ends up in the
    escrow while the member keeps a different password on Files — three
    services, two passwords, and a blob that lies."""
    port = env.get("NEXTCLOUD_PORT", "8080")
    try:
        r = requests.get(
            f"http://127.0.0.1:{port}/ocs/v1.php/cloud/user?format=json",
            auth=(uid, password), headers={"OCS-APIRequest": "true"},
            timeout=15)
    except requests.RequestException as e:
        raise household.HouseholdError(
            f"Could not check that password with Nextcloud ({e})")
    return r.status_code == 200


def _ha_user_id(users, uid):
    for u in users or []:
        if u.get("username") == uid:
            return u.get("user_id")
    return None


def nc_occ_json(*args):
    """An occ command that speaks JSON, parsed. Beats scraping occ's tables,
    which are formatted for people and change between versions."""
    proc = nc_occ(*args, "--output=json")
    if proc.returncode != 0:
        # occ reports some failures on stdout, not stderr — read both or the
        # owner gets a shrug.
        raise NextcloudError((proc.stderr.strip() or proc.stdout.strip()
                              or "Nextcloud refused the command")[:200])
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError:
        raise NextcloudError("Nextcloud returned something that is not JSON")


def not_a_member(user, env):
    """The check every member route repeats: a plausible Nextcloud uid, not the
    off-site receiver, and never the owner — whose account runs occ and holds
    the Vault.

    Membership is not "looks like an id HomeBrain would mint". The roster is
    every Nextcloud account, and the vault+ chip posts that uid as-is.
    Nextcloud treats uids as case-insensitive, so the owner check does too:
    otherwise `Admin` would pass when .env says `admin` and we would try to
    hang a second vault on the owner's account."""
    owner = (env.get("NEXTCLOUD_ADMIN_USER") or "").lower()
    return (not NC_UID.match(user) or user.lower() in RESERVED_MEMBERS
            or vault_account.vault_email(user) == env.get("VAULT_OWNER_EMAIL", "").lower()
            or (owner and user.lower() == owner))


SIZE_UNITS = {"B": 1, "KB": 1024, "MB": 1024 ** 2, "GB": 1024 ** 3, "TB": 1024 ** 4}


def parse_size(text):
    """"200 GB" -> bytes, on Nextcloud's 1024-based reading of those units."""
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([KMGT]?B)", text.strip(), re.I)
    return int(float(m.group(1)) * SIZE_UNITS[m.group(2).upper()]) if m else 0


def human_size(num):
    """Bytes -> the shortest unit that keeps it under four digits."""
    for unit in ("B", "KB", "MB", "GB"):
        if num < 1024:
            return f"{num:.0f} {unit}" if unit == "B" else f"{num:.1f} {unit}"
        num /= 1024
    return f"{num:.1f} TB"


def ensure_default_quota():
    """Give accounts a finite ceiling. Unlimited is the Nextcloud default.

    Where the files sit on the same filesystem as Docker, Home Assistant and
    the backup staging area, one camera roll filling the disk does not merely
    stop photo upload — it stops the house. A quota cannot make overcommitment
    impossible, since several people can each be under theirs and over the
    disk between them, but it bounds any single account, which is the runaway
    this actually sees.

    Derived from the filesystem rather than hardcoded, because a constant that
    is sensible on a 4 TB box is absurd on a 250 GB one. Asserted once: after
    that the value is the owner's, and this must not argue with them."""
    if nc_occ("config:app:get", "files", "default_quota").stdout.strip():
        return
    path = get_env_config().get("NEXTCLOUD_DATA_DIR") or NC_DATA_DEFAULT
    try:
        total = shutil.disk_usage(path).total
    except OSError:
        return          # no filesystem to reason about; leave the default alone
    quota_gb = max(10, total // 4 // (1024 ** 3))
    nc_occ("config:app:set", "files", "default_quota", "--value", f"{quota_gb} GB")


@app.route("/api/household/owner/vault", methods=["GET", "POST"])
@limiter.limit("10 per minute")
def household_owner_vault():
    if not session.get("authenticated"):
        return jsonify({"error": "unauthenticated"}), 401
    vault = owner_vault.OwnerVault(get_env_config(), update_env_var)
    try:
        # A synthetic vault already mapped to a household member cannot be
        # adopted as the owner. Validate live membership on GET and POST.
        members = nc_occ_json("user:list")
        member_emails = {vault_account.vault_email(uid) for uid in members
                         if uid.lower() != vault.uid.lower()}
        available = [u for u in vault.users() if u.get("email", "").lower() not in member_emails]
        if request.method == "GET":
            return jsonify({"accounts": [{"id": u["id"], "email": u["email"]}
                                         for u in available],
                            "linked_id": vault.env.get("VAULT_OWNER_ID", ""),
                            "managed": vault.env.get("VAULT_OWNER_PASSWORD_MANAGED") == "true"})
        body = request.get_json(silent=True) or {}
        if body.get("action") == "create":
            result = vault.provision()
        elif body.get("action") == "link":
            if not any(u["id"] == body.get("id") for u in available):
                return jsonify({"error": "Choose an unlinked vault; a household member’s vault cannot become the owner vault"}), 409
            result = vault.link(body.get("id"), body.get("password", ""),
                                body.get("managed") is True)
        elif body.get("action") == "verify":
            result = vault.verify()
        else:
            return jsonify({"error": "Choose create, link, or verify"}), 400
        return jsonify(result)
    except (owner_vault.OwnerVaultError, member_escrow.EscrowError,
            vault_account.VaultAccountError, NextcloudError) as e:
        return jsonify({"error": str(e)}), 409
    except requests.RequestException:
        return jsonify({"error": "Vault is unreachable; retry when it is available"}), 503


@app.route("/api/household/members")
def list_household_members():
    env = get_env_config()
    admin_user = env.get("NEXTCLOUD_ADMIN_USER", "")
    errors = {}
    try:
        accounts = nc_occ_json("user:list", "--info")
    except NextcloudError as e:
        accounts = None
        errors["files"] = str(e)

    vault_users, ha_users = [], []
    vault_known, ha_known = True, False
    if env.get("VAULT_ENABLED", "true") == "false":
        vault_known = False
    else:
        try:
            vault_users = _list_vault_users()
        except Exception as e:
            errors["vault"] = str(e)[:200]
            vault_known = False
    if env.get("HA_PASSWORD_MANAGED") == "true":
        try:
            ha_users = _list_ha_users(env)
            ha_known = True
        except Exception as e:
            errors["ha"] = str(e)[:200]

    # Deliberately no prune here. Discovery never writes (invariant 3), and
    # pruning against a service that just failed to answer is how a member
    # who kept a vault after their Files account went loses their sealed
    # password to a routine Vaultwarden restart. selftest.check_vault prunes,
    # and only when it could read every service.
    roster = household.merge_roster(
        accounts, vault_users, ha_users, admin_user,
        reserved=RESERVED_MEMBERS, sealed_uids=member_escrow.sealed_uids(),
        vault_known=vault_known, ha_known=ha_known,
        owner_vault_id=env.get("VAULT_OWNER_ID", ""), nc_known=accounts is not None)
    assistants = household_agents.chats(integrations.OPENCLAW_DIR)
    owner_person = integrations.owner_person()
    for member in roster["members"]:
        member["is_owner"] = member["user"] == owner_person
        member["assistant"] = member["is_owner"] or member["user"] in assistants
        if member["vault"]:
            member["vault_email"] = vault_account.vault_email(member["user"])
    roster["errors"] = errors
    if roster["owner"]:
        owner = roster["owner"]
        owner["vault_status"] = (
            "disabled" if env.get("VAULT_ENABLED", "true") == "false" else
            "unknown" if not vault_known else
            "unlinked" if not env.get("VAULT_OWNER_ID") else
            "missing" if not owner["vault"] else
            "needs_relink" if owner["vault_email"].lower() != env.get("VAULT_OWNER_EMAIL", "").lower() else
            "needs_attention" if env.get("VAULT_OWNER_PASSWORD_STATUS") == "needs_attention" else
            "managed" if env.get("VAULT_OWNER_PASSWORD_MANAGED") == "true" else "independent")
    roster["flags"] = {
        "ha_managed": env.get("HA_PASSWORD_MANAGED") == "true",
        "vault_known": vault_known,
        "ha_known": ha_known,
        "backup_unlock": bool(env.get("RECOVERY_BACKUP_KEY")),
        "assistant": bool(activation.telegram_paired_ids(integrations.OPENCLAW_DIR)),
        "url": nc_client_url(env)[0],
        "needs_mesh_app": bool(env.get("MESH_DOMAIN")) and env.get("DEPLOYMENT_MODE") != "local",
        **member_app_urls(env),
    }
    return jsonify(roster)


@app.route("/api/household/members/<user>")
def household_member_detail(user):
    """What one person is using, and every device that can sign in as them.

    Both halves come from the same place for a reason: a phone that stopped
    uploading and a phone that should no longer be able to are the same
    question asked twice, and the answer to both is this list."""
    env = get_env_config()
    if not_a_member(user, env):
        return jsonify({"error": "Not a household member"}), 400
    try:
        info = nc_occ_json("user:info", user)
        tokens = nc_occ_json("user:auth-tokens:list", user)
    except NextcloudError as e:
        return jsonify({"error": str(e)}), 502
    # Nextcloud reports storage as an empty list, not an object, until the
    # account has logged in once — so the ceiling has to come from the quota
    # itself or a newly added person reads as having no limit at all.
    storage = info.get("storage") or {}
    quota = info.get("quota") or "none"
    return jsonify({
        "user": user,
        "name": info.get("display_name") or user,
        "quota": quota,
        "used": storage.get("used", 0),
        "total": storage.get("total") or parse_size(quota),
        "last_seen": info.get("last_seen") or "never",
        "devices": sorted(
            ({"id": t.get("id"), "name": t.get("name") or "cli",
              "last_activity": t.get("lastActivity", 0)} for t in tokens),
            key=lambda d: d["last_activity"], reverse=True),
        "recoverable": _cached_vault_probe(user, env),
        "sealed": member_escrow.has_blob(user),
        "vault_email": vault_account.vault_email(user),
    })


@app.route("/api/household/members/<user>/devices/<int:token_id>", methods=["DELETE"])
@limiter.limit("20 per minute")
@account_mutation
def revoke_household_device(user, token_id):
    """Cut off one device without disturbing the others or the account."""
    env = get_env_config()
    if not_a_member(user, env):
        return jsonify({"error": "Not a household member"}), 400
    try:
        proc = nc_occ("user:auth-tokens:delete", user, str(token_id))
    except NextcloudError as e:
        return jsonify({"error": str(e)}), 502
    if proc.returncode != 0:
        return jsonify({"error": (proc.stderr.strip() or proc.stdout.strip()
                                  or "Could not revoke the device")[:200]}), 400
    return jsonify({"status": "ok"})


@app.route("/api/household/members/<user>/quota", methods=["POST"])
@limiter.limit("20 per minute")
@account_mutation
def set_household_quota(user):
    """Set one person's ceiling.

    Refuses to set it below what they are already storing. Nextcloud accepts
    that happily and the person simply stops being able to upload, with
    nothing on their phone explaining why — a quota is a limit on growth here,
    not a demand to delete."""
    env = get_env_config()
    if not_a_member(user, env):
        return jsonify({"error": "Not a household member"}), 400
    quota = (request.get_json(silent=True) or {}).get("quota", "")
    quota = str(quota).strip()
    if not re.fullmatch(r"(none|default|\d+(\.\d+)?\s*[KMGT]?B)", quota, re.I):
        return jsonify({"error": "Use a size like \"200 GB\", or \"none\""}), 400
    try:
        if quota.lower() not in ("none", "default"):
            used = (nc_occ_json("user:info", user).get("storage") or {}).get("used", 0)
            if parse_size(quota) < used:
                return jsonify({"error": f"They are already storing "
                                         f"{human_size(used)} — a smaller quota "
                                         f"would stop their uploads, not free space"}), 409
        proc = nc_occ("user:setting", user, "files", "quota", quota)
    except NextcloudError as e:
        return jsonify({"error": str(e)}), 502
    if proc.returncode != 0:
        return jsonify({"error": (proc.stderr.strip() or proc.stdout.strip()
                                  or "Could not set the quota")[:200]}), 400
    return jsonify({"status": "ok", "quota": quota})


def _taken_outside_nextcloud(user, env):
    """An id free in Nextcloud can still be taken in the vault or in HA.

    merge_roster joins on the Nextcloud uid, so creating Files `alex` while a
    vault or Home Assistant `alex` already exists does not collide loudly — it
    merges the two into one row on the next refresh, and that row now stands
    for two different passwords while the escrow blob describes only the newer
    one. Every later promise breaks quietly: `/password` resets what it can and
    the rest drifts, and the sealed copy recovery depends on is wrong.

    DELETE reaches this honestly rather than exotically — it removes services
    one at a time, so dropping Files and keeping the vault leaves this id
    behind by design.

    Returns a message for the owner, or None. Raises HouseholdError when a
    service could not be asked: silence there is not evidence of absence, and
    creating anyway is exactly how the two-password row gets made. Adding a
    member is rare and interactive, so "try again in a moment" is a much
    cheaper failure than a member whose sealed password is a lie.
    """
    # A box whose vault was never provisioned has no admin token, and its
    # vault accounts never reach the roster either — merge_roster is handed an
    # empty list, so nothing can merge and there is nothing here to guard.
    # Blocking such a box would make adding anyone impossible, forever. This
    # is the same reasoning as the HA_PASSWORD_MANAGED skip below, and it is
    # a local .env read, not a call that can fail on its own.
    #
    # Every other failure means the vault IS configured and merely did not
    # answer — exactly when guessing is dangerous.
    email = vault_account.vault_email(user)
    if not _vault_admin_token_plain():
        return _taken_in_home_assistant(user, env)
    try:
        for v in _list_vault_users():
            if (v.get("email") or "").strip().lower() == email:
                return (f"A Vault account for {email} already exists. HomeBrain did not "
                        f"just create it, so it has its own password — adding Files under "
                        f"the same name would leave them with two. Remove it from the Vault "
                        f"first, or pick a different name.")
    except Exception as e:
        raise household.HouseholdError(
            f"Could not check the Vault for an existing {user} ({e}). Try again in a moment.")

    return _taken_in_home_assistant(user, env)


def _taken_in_home_assistant(user, env):
    """The Home Assistant half of _taken_outside_nextcloud. Same contract."""
    # With HA unmanaged its accounts never enter the roster, so none can merge.
    if env.get("HA_PASSWORD_MANAGED") != "true":
        return None
    try:
        for h in _list_ha_users(env):
            if (h.get("username") or "").strip() == user:
                return (f'A Home Assistant login called "{user}" already exists. HomeBrain '
                        f"did not create it, so it has its own password — adding Files under "
                        f"the same name would leave them with two. Remove it in Home Assistant "
                        f"first, or pick a different name.")
    except Exception as e:
        raise household.HouseholdError(
            f"Could not check Home Assistant for an existing {user} ({e}). "
            f"Try again in a moment.")
    return None


@account_mutation
def create_household_member(name, user, services):
    """Create a person. Files always; vault and home only if in services.

    Returns (payload_dict, http_status).
    """
    if not MEMBER_ID.match(user) or user in RESERVED_MEMBERS:
        return {"error": "Use 2-32 letters or digits — no spaces"}, 400

    env = get_env_config()
    if user == env.get("NEXTCLOUD_ADMIN_USER", ""):
        return {"error": "That is the owner's account"}, 400

    services = list(services)
    if "files" not in services:
        services.insert(0, "files")
    if "vault" in services and not env.get("RECOVERY_BACKUP_KEY"):
        return {"error": "Backup unlock is not enabled — HomeBrain cannot "
                         "create a recoverable vault"}, 409
    if "home" in services and env.get("HA_PASSWORD_MANAGED") != "true":
        return {"error": "Home Assistant manages its own login — "
                         "HomeBrain cannot add people to it"}, 409

    try:
        if user in (nc_occ_json("user:list") or {}):
            return {"error": f'The account "{user}" already exists.'}, 400
    except NextcloudError as e:
        return {"error": str(e)}, 502

    try:
        clash = _taken_outside_nextcloud(user, env)
    except SERVICE_ERRORS as e:
        return {"error": str(e)}, 502
    if clash:
        return {"error": clash}, 400

    password = member_password()
    results = {}
    sealed_here = False
    try:
        _seal_password(user, password, env)
        sealed_here = True
    except SERVICE_ERRORS as e:
        if "vault" in services:
            return {"error": str(e)}, 409

    try:
        ensure_default_quota()
        proc = nc_occ("user:add", "--password-from-env",
                      "--display-name", name or user, user,
                      env_extra={"OC_PASS": password})
        if proc.returncode != 0:
            if sealed_here:
                member_escrow.drop(user)
            return {"error": (proc.stderr.strip() or proc.stdout.strip()
                              or "Could not add the user")[:200]}, 400
        ensure_photo_settings()
        payload = pairing_payload(user, password, env)
        results["files"] = "ok"
    except NextcloudError as e:
        if sealed_here:
            member_escrow.drop(user)
        return {"error": str(e)}, 502

    if "vault" in services:
        try:
            _create_vault_account(user, name or user, password)
            results["vault"] = "ok"
        except SERVICE_ERRORS as e:
            results["vault"] = str(e)
    if "home" in services:
        try:
            token = _ha_token_cached(env)
            household.ha_create_member(token, name or user, user, password)
            results["home"] = "ok"
        except SERVICE_ERRORS as e:
            results["home"] = str(e)

    payload["name"] = name or user
    payload["services"] = results
    payload["vault_email"] = vault_account.vault_email(user)
    payload.update(member_app_urls(env))
    payload["password"] = password
    return payload, 200


@app.route("/api/household/members", methods=["POST"])
@limiter.limit("10 per minute")
def add_household_member():
    """Create a person. Files always; vault and home only if ticked."""
    body = request.get_json(silent=True) or {}
    name = (body.get("name") or "").strip()
    user = (body.get("user") or name).strip().lower().replace(" ", "")
    services = _services_from_body(body, default=("files",))
    payload, code = create_household_member(name, user, services)
    return jsonify(payload), code


@app.route("/api/household/members/<user>/services", methods=["POST"])
@limiter.limit("10 per minute")
@account_mutation
def add_household_services(user):
    """Add vault and/or HA using the sealed (or typed) password. Does not mint."""
    env = get_env_config()
    if not_a_member(user, env):
        return jsonify({"error": "Not a household member"}), 400
    body = request.get_json(silent=True) or {}
    wanted = _services_from_body(body, default=())
    wanted = [s for s in wanted if s != "files"]
    if not wanted:
        return jsonify({"error": "Tick vault or home"}), 400
    if "vault" in wanted and not env.get("RECOVERY_BACKUP_KEY"):
        return jsonify({"error": "Backup unlock is not enabled — HomeBrain cannot "
                                 "create a recoverable vault"}), 409
    if "home" in wanted and env.get("HA_PASSWORD_MANAGED") != "true":
        return jsonify({"error": "Home Assistant manages its own login — "
                                 "HomeBrain cannot add people to it"}), 409

    password = (body.get("password") or "").strip()
    typed = bool(password)
    key = env.get("RECOVERY_BACKUP_KEY", "")
    if not password and key and member_escrow.has_blob(user):
        try:
            password = member_escrow.open_password(user, key)
        except member_escrow.EscrowError:
            password = ""
    if not password:
        # The dashboard matches on "type the password" to know it should prompt.
        # Keep that substring if this wording changes. Not "from the sheet":
        # a hand-made account never had one, and neither did a member created
        # before backup unlock was on.
        return jsonify({"error": "Type the password they use for Files — HomeBrain "
                                 "does not have one stored for them"}), 400
    if typed:
        try:
            if not _nc_password_works(user, password, env):
                return jsonify({"error": "That is not their Files password — "
                                         "nothing was changed."}), 400
        except SERVICE_ERRORS as e:
            return jsonify({"error": str(e)}), 502
    if key:
        try:
            _seal_password(user, password, env)
        except SERVICE_ERRORS as e:
            return jsonify({"error": str(e)}), 409

    info = {}
    try:
        info = nc_occ_json("user:info", user)
    except NextcloudError:
        pass
    name = (info.get("display_name") if isinstance(info, dict) else None) or user
    results = {}
    if "vault" in wanted:
        try:
            _create_vault_account(user, name, password)
            results["vault"] = "ok"
        except SERVICE_ERRORS as e:
            results["vault"] = str(e)
    if "home" in wanted:
        try:
            token = _ha_token_cached(env)
            household.ha_create_member(token, name, user, password)
            results["home"] = "ok"
        except SERVICE_ERRORS as e:
            results["home"] = str(e)

    # Their password does not change here — but a vault they cannot find is a
    # vault they do not have, and its username is an email, not their uid.
    # POST /members hands these back in the pairing payload; a service added
    # months later needs them just as much. Only for services that succeeded:
    # an address for an account that was not created is worse than silence.
    resp = {"status": "ok", "user": user, "services": results}
    urls = member_app_urls(env)
    if results.get("vault") == "ok":
        resp["vault_email"] = vault_account.vault_email(user)
        resp["vault_url"] = urls["vault_url"]
    if results.get("home") == "ok":
        resp["home_url"] = urls["home_url"]
    return jsonify(resp)


@app.route("/api/household/members/<user>/password", methods=["POST"])
@limiter.limit("10 per minute")
@account_mutation
def reset_household_password(user):
    """Issue a new password for every service they are already on."""
    env = get_env_config()
    if not_a_member(user, env):
        return jsonify({"error": "Not a household member"}), 400
    try:
        enc = nc_occ("encryption:status")
        if "enabled: true" in enc.stdout:
            return jsonify({"error": "Server-side encryption is on — resetting a "
                                     "password here would lose that user's files"}), 409
    except NextcloudError as e:
        return jsonify({"error": str(e)}), 502

    old = None
    key = env.get("RECOVERY_BACKUP_KEY", "")
    if key and member_escrow.has_blob(user):
        try:
            old = member_escrow.open_password(user, key)
        except member_escrow.EscrowError:
            old = None

    on_vault = False
    try:
        on_vault = any(
            (v.get("email") or "").strip().lower() == vault_account.vault_email(user)
            for v in _list_vault_users())
    except Exception:
        on_vault = False
    on_home = False
    ha_uid = None
    if env.get("HA_PASSWORD_MANAGED") == "true":
        try:
            ha_users = _list_ha_users(env)
            if any(h.get("is_owner") and h.get("username", "").lower() == user.lower() for h in ha_users):
                return jsonify({"error": "Home Assistant’s owner cannot be reset as a member"}), 400
            ha_uid = _ha_user_id(ha_users, user)
            on_home = bool(ha_uid)
        except Exception:
            on_home = False

    vault_note = None
    if on_vault:
        verdict = _probe_vault(user, env) if old else "not_recoverable"
        if verdict == "unknown":
            # We never got to ask. Files and Home still get their new
            # password; the vault is left exactly as it is, and the reply
            # says which of the two happened.
            vault_note = ("Their vault was left alone — HomeBrain could not "
                          "reach it to check. Try the vault again in a minute.")
            on_vault = False
        elif verdict != "recoverable":
            vault_note = ("Their vault password was left alone — they changed it "
                          "in the Bitwarden app, and HomeBrain cannot rotate it.")
            on_vault = False

    password = member_password()
    try:
        proc = nc_occ("user:resetpassword", "--password-from-env", user,
                      env_extra={"OC_PASS": password})
        if proc.returncode != 0:
            return jsonify({"error": (proc.stderr.strip() or proc.stdout.strip()
                                      or "Could not reset the password")[:200]}), 400
        ensure_photo_settings()
        payload = pairing_payload(user, password, env)
    except NextcloudError as e:
        return jsonify({"error": str(e)}), 502

    # Sealed only now that Nextcloud has accepted it. Earlier, and a failed
    # reset leaves the blob holding a password no service takes — which reads
    # afterwards as "not recoverable" for a member who was fine.
    results = {"files": "ok"}
    try:
        _seal_password(user, password, env)
    except household.HouseholdError:
        pass

    if on_vault and old:
        try:
            verdict = _reset_vault_password(user, old, password)
            integrations.forget_vault(user)
            results["vault"] = "ok" if verdict == "recoverable" else verdict
        except SERVICE_ERRORS as e:
            results["vault"] = str(e)
    elif vault_note:
        results["vault"] = vault_note
    if on_home and ha_uid:
        try:
            household.ha_change_password(_ha_token_cached(env), ha_uid, password)
            results["home"] = "ok"
        except SERVICE_ERRORS as e:
            results["home"] = str(e)

    cache = session.get("vault_probe") or {}
    cache.pop(user, None)
    session["vault_probe"] = cache
    payload["password"] = password
    payload["name"] = user
    payload["services"] = results
    payload["vault_email"] = vault_account.vault_email(user)
    payload.update(member_app_urls(env))
    return jsonify(payload)


@app.route("/api/household/assistant")
def household_assistant_bot():
    """Where a person starts: the bot, for their own phone."""
    bot = integrations.telegram_bot()
    if not bot["ok"]:
        return jsonify({"error": f"Telegram does not answer for your bot: {bot['error']}"}), 502
    url = f"https://t.me/{bot['bot_username']}"
    try:
        return jsonify({"url": url, "qr": qr_code(url)})
    except NextcloudError as e:
        return jsonify({"error": str(e)}), 502


@app.route("/api/household/assistant/waiting")
def household_assistant_waiting():
    return jsonify({"people": household_agents.waiting(integrations.OPENCLAW_DIR)})


@app.route("/api/household/members/<user>/assistant", methods=["POST", "DELETE"])
@limiter.limit("10 per minute")
@account_mutation
def household_member_assistant(user):
    if not_a_member(user, get_env_config()):
        return jsonify({"error": "Not a household member"}), 400
    if request.method == "DELETE":
        integrations.disconnect_member(user)
        return jsonify({"status": "disconnected"})
    try:
        info = nc_occ_json("user:info", user)
    except NextcloudError:
        return jsonify({"error": "They need a Files account first."}), 400
    values = request.get_json(silent=True) or {}
    name = info.get("display_name") or user
    if str(values.get("owner")).lower() == "true":
        body, status = integrations.connect_owner(user, name)
    else:
        body, status = integrations.connect_member(user, name, values.get("code", ""))
    return jsonify(body), status


@app.route("/api/household/members/<user>", methods=["DELETE"])
@limiter.limit("10 per minute")
@account_mutation
def delete_household_member(user):
    env = get_env_config()
    if not_a_member(user, env):
        return jsonify({"error": "Not a household member"}), 400
    body = request.get_json(silent=True) or {}
    wanted = _services_from_body(body, default=("files", "vault", "home"))
    if "home" in wanted and env.get("HA_PASSWORD_MANAGED") == "true":
        try:
            if any(h.get("is_owner") and h.get("username") == user for h in _list_ha_users(env)):
                return jsonify({"error": "Home Assistant's owner cannot be deleted"}), 400
        except SERVICE_ERRORS as e:
            return jsonify({"error": "Could not verify Home Assistant ownership: " + str(e)}), 503
    results = {}

    if "vault" in wanted:
        try:
            jwt = _vault_admin_jwt()
            email = vault_account.vault_email(user)
            for v in _list_vault_users():
                if (v.get("email") or "").strip().lower() == email:
                    vid = v.get("id") or v.get("_id") or v.get("uuid")
                    if vid and jwt:
                        dr = _vault_admin_client().request(
                            "POST", f"/admin/users/{vid}/delete", json={}, timeout=15)
                        if dr.status_code not in (200, 201, 204):
                            raise household.HouseholdError(
                                f"Vault refused to delete the account ({dr.status_code})")
                    break
            integrations.forget_vault(user)
            results["vault"] = "ok"
        except Exception as e:
            results["vault"] = str(e)[:200]

    if "home" in wanted and env.get("HA_PASSWORD_MANAGED") == "true":
        try:
            ha_users = _list_ha_users(env)
            uid = _ha_user_id(ha_users, user)
            if uid:
                household.ha_delete_member(_ha_token_cached(env), user, uid)
            results["home"] = "ok"
        except SERVICE_ERRORS as e:
            results["home"] = str(e)

    if "files" in wanted:
        try:
            proc = nc_occ("user:delete", user)
        except NextcloudError as e:
            return jsonify({"error": str(e), "services": results}), 502
        if proc.returncode != 0:
            return jsonify({"error": (proc.stderr.strip() or proc.stdout.strip()
                                      or "Could not remove the user")[:200],
                            "services": results}), 400
        results["files"] = "ok"

    # Drop escrow only when they are gone from every service. Deleting
    # Files while keeping a vault would otherwise lose the password the
    # public reset API needs.
    still = False
    if "files" not in wanted or results.get("files") != "ok":
        try:
            still = user in nc_occ_json("user:list", "--info")
        except NextcloudError:
            still = True
    if not still and results.get("vault") != "ok":
        try:
            email = vault_account.vault_email(user)
            still = any(
                (v.get("email") or "").strip().lower() == email
                for v in _list_vault_users())
        except Exception:
            still = True
    if not still and results.get("home") != "ok" and env.get("HA_PASSWORD_MANAGED") == "true":
        try:
            still = bool(_ha_user_id(_list_ha_users(env), user))
        except Exception:
            still = True
    if not still:
        member_escrow.drop(user)
        integrations.disconnect_member(user, forget=True)
    failed = [k for k, v in results.items() if v != "ok"]
    if failed:
        # "removed" while their vault account is still there is the sentence
        # an owner acts on and never revisits.
        return jsonify({"status": "partial", "services": results,
                        "error": "Removed from " +
                                 (", ".join(k for k, v in results.items() if v == "ok")
                                  or "nothing") +
                                 f"; still on: {', '.join(failed)}."}), 409
    return jsonify({"status": "removed", "services": results})


# --- Routes: FTP Management ---
@app.route("/api/ftp/users", methods=["GET"])
def list_ftp_users():
    """Parses VSFTPD config to return list of FTP users and their mapped Nextcloud users."""
    users = []
    user_conf_dir = "/etc/vsftpd/user_conf"
    
    if os.path.exists(user_conf_dir):
        try:
            for ftp_user in os.listdir(user_conf_dir):
                conf_path = os.path.join(user_conf_dir, ftp_user)
                nc_user = "Unknown"
                if os.path.isfile(conf_path):
                    with open(conf_path, "r") as f:
                        # We look for the comment we injected: # NC_USER=admin
                        for line in f:
                            if line.startswith("# NC_USER="):
                                nc_user = line.split("=")[1].strip()
                                break
                    users.append({"ftp_user": ftp_user, "nc_user": nc_user})
        except Exception as e:
            return jsonify({"error": str(e)}), 500
            
    return jsonify(users)

@app.route("/api/ftp/setup", methods=["POST"])
@limiter.limit("5 per minute")
def setup_ftp():
    if task_running():
        return jsonify({"error": "Task running"}), 409

    data = request.json
    nc_user = data.get("nc_user")
    ftp_user = data.get("ftp_user")
    ftp_pass = data.get("ftp_pass")

    if not all([nc_user, ftp_user, ftp_pass]):
        return jsonify({"error": "Missing required fields"}), 400
        
    # Validation: FTP User should be alphanumeric
    if not ftp_user.isalnum():
        return jsonify({"error": "FTP Username must be alphanumeric"}), 400

    # Ensure utility script is executable
    subprocess.run(["chmod", "+x", SCRIPT_UTILITIES])

    # Write the password to a private temp file (0600) and pass only its path —
    # this keeps the secret out of argv (and therefore out of `ps`). utilities.sh
    # reads then shreds the file.
    fd, pass_file = tempfile.mkstemp(prefix="hb_ftp_", suffix=".pw")
    try:
        os.write(fd, ftp_pass.encode())
    finally:
        os.close(fd)
    os.chmod(pass_file, 0o600)

    cmd = (
        f"bash {shlex.quote(SCRIPT_UTILITIES)} setup "
        f"{shlex.quote(nc_user)} {shlex.quote(ftp_user)} {shlex.quote(pass_file)} "
        f">> {LOG_FILES['setup']} 2>&1"
    )

    if not start_background_task("Setup FTP Server", cmd, "setup"):
        try:
            os.remove(pass_file)
        except OSError:
            pass
        return jsonify({"error": "Task running"}), 409
    return jsonify({"status": "started"})

@app.route("/api/ftp/delete", methods=["POST"])
@limiter.limit("5 per minute")
def delete_ftp():
    if task_running():
        return jsonify({"error": "Task running"}), 409

    ftp_user = request.json.get("ftp_user")
    if not ftp_user or not ftp_user.isalnum():
        return jsonify({"error": "Invalid FTP username"}), 400

    cmd = f"bash {SCRIPT_UTILITIES} delete {shlex.quote(ftp_user)} >> {LOG_FILES['setup']} 2>&1"

    if not start_background_task("Delete FTP User", cmd, "setup"):
        return jsonify({"error": "Task running"}), 409
    return jsonify({"status": "started"})


# --- Routes: Network (stable address for cameras) ---
# Cameras can't resolve mDNS (.local) and consumer routers often can't reserve a
# DHCP lease, so a fixed IP on the box is the reliable way to keep a camera's FTP
# target valid. Pinning uses a confirm-or-revert guard (see utilities.sh) so a bad
# address self-heals back to DHCP rather than locking the box off the network.
_IPV4_RE = re.compile(r"^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$")

def _valid_ipv4(s):
    m = _IPV4_RE.match((s or "").strip())
    return bool(m) and all(0 <= int(g) <= 255 for g in m.groups())

@app.route("/api/network/info", methods=["GET"])
def api_network_info():
    """Current addressing (iface, method, ip, gateway, dns) + a suggested free static IP."""
    try:
        out = subprocess.check_output(
            ["bash", SCRIPT_UTILITIES, "network_info"], text=True, timeout=20
        ).strip()
        return Response(out, mimetype="application/json")
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/network/pin", methods=["POST"])
@limiter.limit("10 per minute")
def api_network_pin():
    """Apply a static IP to the running device with an auto-revert guard.

    The box's IP changes ~2s after this returns, so the client must reconnect at
    the new address and POST /api/network/confirm before the revert window
    elapses, or addressing rolls back to DHCP automatically.
    """
    data = request.json or {}
    ip = (data.get("ip") or "").strip()
    prefix = str(data.get("prefix") or "24").strip()
    gateway = (data.get("gateway") or "").strip()
    dns = (data.get("dns") or gateway).strip()
    try:
        revert = str(max(30, min(600, int(data.get("revert", 180)))))
    except (TypeError, ValueError):
        revert = "180"

    if not _valid_ipv4(ip):
        return jsonify({"error": "Invalid IP address"}), 400
    if not _valid_ipv4(gateway):
        return jsonify({"error": "Invalid gateway"}), 400
    if not prefix.isdigit() or not (1 <= int(prefix) <= 32):
        return jsonify({"error": "Invalid prefix length"}), 400
    if not dns or any(not _valid_ipv4(d) for d in dns.split()):
        return jsonify({"error": "Invalid DNS server"}), 400

    subprocess.run(["chmod", "+x", SCRIPT_UTILITIES])
    try:
        # network_pin schedules a detached applier and returns immediately, so
        # this call does not block on the IP change itself.
        subprocess.check_output(
            ["bash", SCRIPT_UTILITIES, "network_pin", ip, prefix, gateway, dns, revert],
            text=True, timeout=15, stderr=subprocess.STDOUT,
        )
    except subprocess.CalledProcessError as e:
        return jsonify({"error": (e.output or "").strip() or "Failed to schedule static IP"}), 500
    except Exception as e:
        return jsonify({"error": str(e)}), 500

    return jsonify({
        "status": "applying",
        "new_ip": ip,
        "new_url": f"http://{ip}/",
        "revert_seconds": int(revert),
    })

@app.route("/api/network/confirm", methods=["POST"])
@limiter.limit("10 per minute")
def api_network_confirm():
    """Persist the pending static IP and cancel the auto-revert guard."""
    try:
        subprocess.check_output(
            ["bash", SCRIPT_UTILITIES, "network_confirm"], text=True, timeout=30,
            stderr=subprocess.STDOUT,
        )
        return jsonify({"status": "confirmed"})
    except subprocess.CalledProcessError as e:
        return jsonify({"error": (e.output or "").strip() or "Confirm failed"}), 500
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/network/dhcp", methods=["POST"])
@limiter.limit("10 per minute")
def api_network_dhcp():
    """Revert addressing to automatic (DHCP)."""
    subprocess.run(["chmod", "+x", SCRIPT_UTILITIES])
    try:
        subprocess.check_output(
            ["bash", SCRIPT_UTILITIES, "network_dhcp"], text=True, timeout=30,
            stderr=subprocess.STDOUT,
        )
        return jsonify({"status": "reverting"})
    except subprocess.CalledProcessError as e:
        return jsonify({"error": (e.output or "").strip() or "Revert failed"}), 500
    except Exception as e:
        return jsonify({"error": str(e)}), 500

if __name__ == "__main__":
    try:
        migration.run_migrations()
    except Exception as e:
        # Log to file so we can see it, but don't crash the web server
        logging.error(f"CRITICAL: Migration failed: {e}")
        
    # Attempt update before starting web server
    # threading.Thread(target=perform_first_boot_update).start()

    # For local dev only; in production, use Gunicorn
    # app.run(host="0.0.0.0", port=80, debug=True)  # Keep debug=True for dev, but remove in prod    

# Exempt polling endpoints from rate limiting to prevent UI "Request Failed" errors
limiter.exempt(get_task_status)
limiter.exempt(system_status)

# --- Template Injection: Login Gate ---
# We inject the login page dynamically to avoid file dependencies for this critical security feature
from flask import render_template_string
@app.errorhandler(401)
def custom_401(e):
    # Dynamic Title based on state
    # During handover both passwords open the box (see login()), so say so —
    # the owner reaching this page after losing their session has only ever
    # been shown the one on the device label.
    if is_setup_complete() and is_handover_pending():
        title = "Master Access"
        hint = "Enter your Master Admin Password, or the Factory Password from your device label."
    elif is_setup_complete():
        title = "Master Access"
        hint = "Enter your Master Admin Password."
    else:
        title = "Factory Access"
        hint = "Enter the Factory Password found on your device label."

    # Self-contained on purpose — this 401 surface must work even if every
    # template file is broken. Tokens hand-picked to match _theme.html light
    # mode so the page reads consistently with the rest of the dashboard.
    resp = Response(render_template_string("""
    <!DOCTYPE html>
    <html lang="en" data-theme="light"><head><title>{{ product }} Access</title>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <script>
      (function () {
        try {
          var stored = localStorage.getItem('hb-theme');
          var theme = (stored === 'dark' || stored === 'light') ? stored : 'light';
          document.documentElement.setAttribute('data-theme', theme);
        } catch (e) {}
      })();
    </script>
    <style>
      :root, :root[data-theme="light"] {
        --bg:#f4f6f3; --surface:#ffffff; --text:#0f1813; --text-dim:#5b6660;
        --border:#d6dbd3; --accent:#16a34a; --accent-hover:#128039;
        --accent-ring:rgba(22,163,74,0.28); --danger:#b91c1c;
        color-scheme: light;
      }
      :root[data-theme="dark"] {
        --bg:#0e1311; --surface:#181d1a; --text:#e8ede9; --text-dim:#9aa39d;
        --border:#2a3128; --accent:#2ecc71; --accent-hover:#27b765;
        --accent-ring:rgba(46,204,113,0.32); --danger:#ef4444;
        color-scheme: dark;
      }
      * { box-sizing: border-box; }
      html, body { height: 100%; }
      body {
        margin: 0;
        font-family: 'Inter', 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif;
        background: var(--bg);
        color: var(--text);
        display: grid;
        place-items: center;
        padding: 24px;
      }
      .card {
        width: 100%;
        max-width: 380px;
        background: var(--surface);
        border: 1px solid var(--border);
        border-radius: 12px;
        padding: 32px 28px;
        box-shadow: 0 1px 0 rgba(15,24,19,0.02), 0 6px 24px rgba(15,24,19,0.06);
      }
      h1 {
        font-size: 1.25rem;
        margin: 0 0 6px;
        font-weight: 600;
        letter-spacing: -0.01em;
      }
      p.hint {
        margin: 0 0 22px;
        font-size: 0.9rem;
        color: var(--text-dim);
      }
      input[type="password"] {
        width: 100%;
        padding: 11px 13px;
        font-size: 0.95rem;
        font-family: inherit;
        background: var(--surface);
        color: var(--text);
        border: 1px solid var(--border);
        border-radius: 8px;
        outline: none;
        transition: border-color 120ms ease, box-shadow 120ms ease;
      }
      input[type="password"]:focus {
        border-color: var(--accent);
        box-shadow: 0 0 0 3px var(--accent-ring);
      }
      button {
        width: 100%;
        margin-top: 14px;
        padding: 11px 13px;
        font-size: 0.95rem;
        font-family: inherit;
        font-weight: 600;
        background: var(--accent);
        color: #ffffff;
        border: 1px solid var(--accent);
        border-radius: 8px;
        cursor: pointer;
        transition: background-color 120ms ease;
      }
      button:hover { background: var(--accent-hover); border-color: var(--accent-hover); }
      button:active { transform: translateY(1px); }
      .err {
        margin: 14px 0 0;
        font-size: 0.85rem;
        color: var(--danger);
        min-height: 1.1em;
      }
      .linkbtn {
        display: inline;
        width: auto;
        margin: 18px 0 0;
        padding: 0;
        background: none;
        border: none;
        color: var(--text-dim);
        font-size: 0.82rem;
        font-weight: 500;
        text-decoration: underline;
        cursor: pointer;
      }
      .linkbtn:hover { background: none; color: var(--accent); }
      input[type="text"], textarea {
        width: 100%;
        padding: 11px 13px;
        font-size: 0.95rem;
        font-family: inherit;
        background: var(--surface);
        color: var(--text);
        border: 1px solid var(--border);
        border-radius: 8px;
        outline: none;
        transition: border-color 120ms ease, box-shadow 120ms ease;
      }
      textarea { resize: vertical; min-height: 64px; margin-bottom: 10px; }
      input[type="text"]:focus, textarea:focus {
        border-color: var(--accent);
        box-shadow: 0 0 0 3px var(--accent-ring);
      }
      .field-label {
        display: block;
        font-size: 0.8rem;
        color: var(--text-dim);
        margin: 12px 0 5px;
      }
      .rule { font-size: 0.78rem; color: var(--text-dim); margin: 6px 0 0; }
      .ok { margin: 14px 0 0; font-size: 0.85rem; color: var(--accent); min-height: 1.1em; }
      .hidden { display: none; }
    </style>
    </head><body>
    <main class="card">
      <div id="login-view">
        <h1>{{ title }}</h1>
        <p class="hint">{{ hint }}</p>
        <form id="f" autocomplete="on">
          <input type="password" name="password" placeholder="Password" required autofocus autocomplete="current-password">
          <button type="submit">Unlock</button>
          <p class="err" id="err"></p>
        </form>
        {% if show_recovery %}
        <button type="button" class="linkbtn" id="show-recovery">Forgot your password?</button>
        {% endif %}
      </div>

      {% if show_recovery %}
      <div id="recovery-view" class="hidden">
        <h1>Recover Access</h1>
        <p class="hint">Enter your recovery phrase and choose a new master password. This resets access to the Dashboard, Nextcloud and Home Assistant — it also recovers managed owner vaults; independently managed vaults keep their own password.</p>
        <p class="hint"><strong>About your existing backups:</strong> they are sealed with the master password that was in use when each one was made, so they will still need that old password to restore. A fresh backup is taken automatically under your new password as soon as the reset finishes.</p>
        <form id="rf" autocomplete="off">
          <label class="field-label" for="rec-phrase">Recovery phrase</label>
          <textarea id="rec-phrase" name="phrase" placeholder="six words separated by spaces" required autocomplete="off" spellcheck="false"></textarea>
          <label class="field-label" for="rec-pw">New master password</label>
          <input type="password" id="rec-pw" name="new_password" placeholder="New password" required autocomplete="new-password">
          <label class="field-label" for="rec-pw2">Confirm new password</label>
          <input type="password" id="rec-pw2" placeholder="Repeat new password" required autocomplete="new-password">
          <p class="rule">{{ password_rule }}</p>
          <button type="submit">Reset password</button>
          <p class="err" id="rec-err"></p>
          <p class="ok" id="rec-ok"></p>
        </form>
        <button type="button" class="linkbtn" id="back-login">&larr; Back to login</button>
      </div>
      {% endif %}
    </main>
    <script>
      document.getElementById('f').addEventListener('submit', async (e) => {
        e.preventDefault();
        const err = document.getElementById('err');
        err.textContent = '';
        try {
          const r = await fetch('/login', { method: 'POST', body: new FormData(e.target) });
          const d = await r.json();
          if (d.status === 'success') { location.reload(); }
          else { err.textContent = d.error || 'Login failed'; }
        } catch (ex) {
          err.textContent = 'Network error — try again';
        }
      });
    </script>
    {% if show_recovery %}
    <script>
      const loginView = document.getElementById('login-view');
      const recView = document.getElementById('recovery-view');
      document.getElementById('show-recovery').addEventListener('click', () => {
        loginView.classList.add('hidden'); recView.classList.remove('hidden');
      });
      document.getElementById('back-login').addEventListener('click', () => {
        recView.classList.add('hidden'); loginView.classList.remove('hidden');
      });
      document.getElementById('rf').addEventListener('submit', async (e) => {
        e.preventDefault();
        const err = document.getElementById('rec-err');
        const ok = document.getElementById('rec-ok');
        err.textContent = ''; ok.textContent = '';
        const phrase = document.getElementById('rec-phrase').value;
        const pw = document.getElementById('rec-pw').value;
        const pw2 = document.getElementById('rec-pw2').value;
        if (pw !== pw2) { err.textContent = 'Passwords do not match'; return; }
        try {
          const r = await fetch('/api/recovery/reset', {
            method: 'POST', headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({ phrase: phrase, new_password: pw })
          });
          const d = await r.json();
          if (d.status === 'started') {
            ok.textContent = 'Recovery accepted. Returning to login…';
            setTimeout(() => location.reload(), 3500);
          } else {
            err.textContent = d.error || 'Recovery failed';
          }
        } catch (ex) {
          err.textContent = 'Network error — try again';
        }
      });
    </script>
    {% endif %}
    </body></html>
    """, title=title, hint=hint,
         # This handler is deliberately self-contained and so bypasses the
         # inject_platform context processor — which means the product name has
         # to be passed in, or the login gate (the first page an owner ever
         # sees) hardcodes "HomeBrain" on a no-GPU box. Found on the RPi4.
         product=("HomeBrain" if has_gpu() else "HomeCloud"),
         show_recovery=(is_setup_complete() and _recovery_configured()),
         password_rule=recovery.NEW_PASSWORD_RULE), 401)
    
    # Prevent browser caching of the login gate
    resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    resp.headers["Pragma"] = "no-cache"
    return resp

# --- Robustness: Auto-Resume Setup on Restart ---
def resume_incomplete_setup():
    """Checks if setup was interrupted (e.g. by reboot) and resumes it automatically."""
    try:
        # Simple lock to prevent multiple workers from triggering resume
        resume_lock = os.path.join(tempfile.gettempdir(), "homebrain_resume.lock")
        if os.path.exists(resume_lock):
            return

        if is_setup_started() and not is_setup_complete():
            # Claim lock (cleared on reboot naturally via tmp)
            with open(resume_lock, 'w') as f: f.write("locked")
            
            logging.info("Detected interrupted setup state.")
            
            # If credentials don't exist (neither final nor staging), setup failed too early.
            # We reset the state so the user is redirected to Welcome screen to try again.
            if not os.path.exists(INSTALL_CREDS_PATH) and not os.path.exists(STAGING_CREDS_PATH):
                logging.warning("Credentials missing. Resetting setup state to allow retry.")
                try: os.remove(SETUP_STARTED_MARKER)
                except: pass
                # .restoring is setup state too, and index() now keeps the
                # wizard on the progress screen for as long as it exists.
                # Leaving it behind would send a box that is being sent BACK to
                # the welcome screen to a progress screen that never moves.
                try: os.remove(RESTORING_MARKER)
                except: pass
                return

            # This path re-runs deploy.sh and nothing else, so an interrupted
            # RESTORE cannot be picked up where it stopped — there is no resume
            # point in the middle of an archive. Record it as the failed
            # restore it is: the resumed deploy then promotes the credentials
            # normally, and the owner is told the files did not come back
            # instead of being left on a progress screen waiting for a second
            # half that is never going to run.
            if os.path.exists(RESTORING_MARKER):
                logging.warning("Setup was interrupted mid-restore; a restore cannot be resumed.")
                try:
                    open(RESTORE_FAILED_MARKER, "w").close()
                    os.remove(RESTORING_MARKER)
                except Exception as e:
                    logging.error(f"Could not close out the interrupted restore: {e}")

            logging.info("Resuming deployment script...")
            # Announce resume in logs for the UI +
            try:
                with open(LOG_FILES['setup'], "a") as f:
                    f.write(f"\n\n{'='*40}\n SYSTEM RESTART DETECTED: Resuming Installation... \n{'='*40}\n\n")
            except: pass
            
            cmd = f"bash {SCRIPT_DEPLOY} >> {LOG_FILES['setup']} 2>&1"
            if not start_background_task("Resumed Setup", cmd, "setup"):
                logging.warning("Resumed setup skipped: another task is running")
    except Exception as e:
        logging.error(f"Failed to resume setup: {e}")

# Start resume check in background on app load
threading.Thread(target=resume_incomplete_setup, daemon=True).start()
if os.path.basename(sys.argv[0]) == "gunicorn":  # not in tests: it changes the real network
    threading.Thread(target=mesh.watch_shared, daemon=True).start()
