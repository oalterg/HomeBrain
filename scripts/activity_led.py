#!/usr/bin/env python3
"""Slowly pulse the case's LED strip while the agent is working.

The 12 V strip hangs on RGB_LED1, driven by the ASRock board's USB LED
controller. The controller's own breathing mode is too fast and bright even at
its slowest, so this steps the brightness itself. It never sends the save
command (0x12): the header stays off at power-on, until this service says
otherwise.

Working means llama-server is generating, a tool call is open, or a picture or
video is being made. Each is read from its owner rather than counted from
start/stop events, so a crashed run cannot leave the light on.
"""

from contextlib import closing
import glob
import json
import math
import os
import select
import signal
import sqlite3
import sys
import threading
import time
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))
import media_jobs

CONTROLLER = "000026CE:000001A2"
PERIOD = 12  # seconds from one brightest point to the next
DIM, BRIGHT = 3, 64  # of 255
LINGER = 5  # seconds; bridges the gaps between the steps of one run
SLOTS = "http://127.0.0.1:8001/slots"
OPENCLAW_DB = "file:/home/homebrain/.openclaw/state/openclaw.sqlite?mode=ro"
# A gateway restart loses the end of whatever was running, so only this boot counts.
OPEN_TOOL = """
    SELECT 1 FROM audit_events s
    WHERE s.action = 'tool.action.started'
      AND s.occurred_at >= (SELECT max(started_at_ms) FROM gateway_boot_lifecycle)
      AND NOT EXISTS (
        SELECT 1 FROM audit_events f
        WHERE f.run_id = s.run_id
          AND (f.action = 'agent.run.finished'
               OR (f.action = 'tool.action.finished' AND f.tool_call_id = s.tool_call_id)))
    LIMIT 1"""


def generating():
    try:
        with urllib.request.urlopen(SLOTS, timeout=3) as r:
            return any(s["is_processing"] for s in json.load(r))
    except TimeoutError:
        return True  # connected but no answer: it is busy with a long prompt
    except OSError:
        return False  # stopped, or still loading the model


def tool_running():
    try:
        with closing(sqlite3.connect(OPENCLAW_DB, uri=True)) as db:
            return db.execute(OPEN_TOOL).fetchone() is not None
    except sqlite3.Error as e:
        print(f"Cannot read OpenClaw's tool calls: {e}", flush=True)
        return False


def set_light(fd, level):
    report = bytearray(65)
    report[1] = 0x10  # set zone; byte 3 = zone 0 = RGB_LED1
    report[4] = 1 if level else 0  # steady, or off
    report[5:8] = bytes([level] * 3)  # all three colour pins: the strip may sit on any
    report[8] = report[9] = 0xFF
    os.write(fd, report)
    if not select.select([fd], [], [], 2)[0]:
        raise OSError("the LED controller did not answer")
    os.read(fd, 64)


def pulse(fd):
    """One slow swell from dim to bright and back."""
    start, last = time.monotonic(), None
    while (t := (time.monotonic() - start) / PERIOD) < 1:
        # The eye sees brightness as roughly the 1/2.2 power of the light.
        swell = ((1 - math.cos(2 * math.pi * t)) / 2) ** 2.2
        level = round(DIM + (BRIGHT - DIM) * swell)
        if level != last:
            set_light(fd, level)
            last = level
        time.sleep(0.02)


def watch(working):
    last_busy = 0
    while True:
        # A tool call or media job always follows a generation, so an idle box
        # never opens the agent's database.
        if generating() or (working.is_set() and (tool_running() or media_jobs.active())):
            last_busy = time.monotonic()
            if not working.is_set():
                print("Agent working: pulsing", flush=True)
                working.set()
        elif working.is_set() and time.monotonic() - last_busy >= LINGER:
            print("Agent idle: off after this pulse", flush=True)
            working.clear()
        time.sleep(1)


def main():
    controllers = [p.split("/")[4] for p in glob.glob("/sys/class/hidraw/*/device/uevent")
                   if CONTROLLER in open(p).read()]
    if not controllers:
        print("No LED controller on this board.")
        return
    fd = os.open(f"/dev/{controllers[0]}", os.O_RDWR)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit())
    working = threading.Event()
    # Its own thread: llama-server can take seconds to answer, and the fade must not wait.
    watcher = threading.Thread(target=watch, args=(working,), daemon=True)
    try:
        set_light(fd, 0)
        watcher.start()
        while watcher.is_alive():
            if working.wait(5):
                pulse(fd)
                if not working.is_set():
                    set_light(fd, 0)
        sys.exit("The activity watcher stopped.")
    finally:
        set_light(fd, 0)


if __name__ == "__main__":
    main()
