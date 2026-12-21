#!/usr/bin/env python3
"""Send shell commands to L05C NuttShell over COM5 and capture output."""
import argparse
import re
import sys
import time

import serial

ANSI = re.compile(rb"\x1b\[[0-9;?]*[A-Za-z]")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", default="COM5")
    ap.add_argument("--delay", type=float, default=0.8)
    ap.add_argument("--timeout", type=float, default=120.0)
    ap.add_argument("--log", default="backup/shell_cmd.log")
    ap.add_argument("commands", nargs="+")
    args = ap.parse_args()

    ser = serial.Serial(args.port, 921600, timeout=0.05)
    log = open(args.log, "wb")
    def read_for(sec):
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
        read_for(0.3)
        ser.write(b"\r\n"); ser.flush()
        initial = read_for(0.5)
        for cmd in args.commands:
            print(f"\n===== CMD: {cmd} =====", flush=True)
            ser.write(cmd.encode("utf-8") + b"\r\n"); ser.flush()
            data = bytearray()
            end = time.time() + args.timeout
            # wait until prompt ap> appears after command, or timeout
            while time.time() < end:
                d = ser.read(4096)
                if d:
                    data.extend(d)
                    log.write(d); log.flush()
                    tail = bytes(data[-200:])
                    if b"ap>" in tail and len(data) > len(cmd) + 2:
                        # read a little more after prompt then stop
                        data.extend(read_for(0.15))
                        break
                elif data and data.endswith(b"ap>"):
                    break
                else:
                    if time.time() > end:
                        break
            if not data:
                data = read_for(args.delay)
            text = ANSI.sub(b"", bytes(data)).decode("utf-8", "replace").replace("\r", "")
            print(text, flush=True)
    finally:
        log.close()
        ser.close()


if __name__ == "__main__":
    main()
