#!/usr/bin/env python3
"""Slowly pulse the case's LED strip while the agent is working.

The 12 V strip hangs on RGB_LED1, driven by the ASRock board's USB LED
controller. The controller does the breathing by itself, so this only writes
when the agent starts or stops. It never sends the save command (0x12): the
header stays off at power-on, until this service says otherwise.

Working means llama-server is generating, a tool call is open, or a picture or
video is being made. Each is read from its owner rather than counted from
start/stop events, so a crashed run cannot leave the light on.
"""

from contextlib import closing
import glob
import json
import os
import select
import signal
import sqlite3
import sys
import time
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))
import media_jobs

CONTROLLER = "000026CE:000001A2"
OFF, BREATHE = 0, 2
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


def set_light(fd, mode):
    report = bytearray(65)
    report[1] = 0x10  # set zone; byte 3 = zone 0 = RGB_LED1
    report[4] = mode
    report[5:8] = b"\xff\xff\xff"  # all three colour pins: the strip may sit on any
    report[8] = 0xFF  # slowest
    report[9] = 0xFF
    os.write(fd, report)
    if not select.select([fd], [], [], 2)[0]:
        raise OSError("the LED controller did not answer")
    os.read(fd, 64)


def main():
    controllers = [p.split("/")[4] for p in glob.glob("/sys/class/hidraw/*/device/uevent")
                   if CONTROLLER in open(p).read()]
    if not controllers:
        print("No LED controller on this board.")
        return
    fd = os.open(f"/dev/{controllers[0]}", os.O_RDWR)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit())
    on, last_busy = False, 0
    try:
        set_light(fd, OFF)
        while True:
            # A tool call or media job always follows a generation, so an idle
            # box never opens the agent's database.
            if generating() or (on and (tool_running() or media_jobs.active())):
                last_busy = time.monotonic()
                if not on:
                    set_light(fd, BREATHE)
                    on = True
                    print("Agent working: pulsing", flush=True)
            elif on and time.monotonic() - last_busy >= LINGER:
                set_light(fd, OFF)
                on = False
                print("Agent idle: off", flush=True)
            time.sleep(1)
    finally:
        set_light(fd, OFF)


if __name__ == "__main__":
    main()
