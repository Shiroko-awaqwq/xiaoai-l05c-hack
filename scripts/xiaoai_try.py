#!/usr/bin/env python3
"""Run a command on L05C shell, optionally send keys later, capture output."""
import argparse
import re
import sys
import time

import serial

ANSI = re.compile(rb"\x1b\[[0-9;?]*[A-Za-z]")
CTRL = {"ctrl-c": b"\x03", "ctrl-d": b"\x04", "enter": b"\r\n", "ctrlc": b"\x03"}


def parse_key(key):
    if key.startswith("line:"):
        return key[5:].encode("utf-8") + b"\r\n"
    return CTRL.get(key, key.encode("latin1"))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", default="COM5")
    ap.add_argument("--wait", type=float, default=3.0, help="seconds to capture after command")
    ap.add_argument("--timeout", type=float, default=15.0, help="max wait for initial prompt")
    ap.add_argument("--log", default="backup/shell_try.log")
    ap.add_argument("--raw-log", default=None, help="save raw bytes instead of text")
    ap.add_argument("--no-prompt", action="store_true", help="do not require ap> prompt")
    ap.add_argument("--after", action="append", default=[], metavar="DELAY:KEY",
                    help="e.g. 3:ctrl-c 1:enter")
    ap.add_argument("cmd", nargs="?")
    args = ap.parse_args()

    ser = serial.Serial(args.port, 921600, timeout=0.05)
    log = open(args.log, "wb")
    out = bytearray()

    def drain(sec):
        end = time.time() + sec
        data = bytearray()
        while time.time() < end:
            d = ser.read(4096)
            if d:
                data.extend(d)
                log.write(d)
                log.flush()
        return bytes(data)

    try:
        # wait for prompt
        buf = bytearray()
        end = time.time() + args.timeout
        while time.time() < end and not args.no_prompt:
            d = ser.read(4096)
            if d:
                buf.extend(d)
                log.write(d)
                log.flush()
                if b"ap>" in buf[-200:]:
                    break
        if buf:
            out.extend(buf)
        if args.cmd:
            ser.write(args.cmd.encode("utf-8") + b"\r\n")
            ser.flush()
        schedule = []
        for item in args.after:
            delay, key = item.split(":", 1)
            schedule.append((float(delay), parse_key(key)))
        elapsed = 0.0
        step = 0.1
        remaining = args.wait
        while remaining > 0:
            time.sleep(min(step, remaining))
            d = drain(0.02)
            if d:
                out.extend(d)
            elapsed += min(step, remaining)
            remaining -= min(step, remaining)
            while schedule and elapsed >= schedule[0][0]:
                _, key = schedule.pop(0)
                ser.write(key)
                ser.flush()
        out.extend(drain(0.2))
    finally:
        log.close()
        ser.close()

    text = ANSI.sub(b"", bytes(out)).decode("utf-8", "replace").replace("\r", "")
    print(text, flush=True)
    if args.raw_log:
        with open(args.raw_log, "wb") as f:
            f.write(out)


if __name__ == "__main__":
    main()
