#!/usr/bin/env python3
"""Tiny client for the L05C telnetd NuttShell (port 23) used by this project.

The L05C firmware ships an unauthenticated telnetd built-in app.  Once
/etc/init.d/rcS is patched to start `telnetd &`, this gives a root NSH prompt
("ap> ") over WiFi with no serial cable attached.

Subset of NSH features that work over telnet:
  - NSH shell built-ins execute directly in the telnet session task:
    ps, kill, echo, cat, ls, set, getprop, setprop, reboot, source, ...
  - Built-in *apps* (hello, uorb_wifi_recorder, wifi_recorder, ...) and
    background jobs (`&`, which calls pthread_create) need a free task slot.
    Stock firmware has 128 task slots; this project's task256 patch raises the
    limit to 256 (see docs/task-slots-and-builtin-apps.md).

Examples:
  python l05c_telnet.py 192.168.1.50 "ps"
  python l05c_telnet.py 192.168.1.50 --reclaim-slots "getprop model"
  python l05c_telnet.py 192.168.1.50 -i
"""
import argparse
import re
import socket
import sys
import time

MAX_TASKS = 256  # patched firmware (task256); stock L05C is 128


class TelnetConsole:
    IAC = 0xFF

    def __init__(self, host, port=23, timeout=6.0):
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.sock.settimeout(0.2)
        self.read_until_prompt(timeout=timeout)

    @staticmethod
    def strip_iac(data):
        out = bytearray()
        i = 0
        n = len(data)
        while i < n:
            if data[i] == 0xFF and i + 1 < n:
                cmd = data[i + 1]
                if cmd in (0xFB, 0xFC, 0xFD, 0xFE) and i + 2 < n:
                    i += 3
                else:
                    i += 2
                continue
            out.append(data[i])
            i += 1
        return bytes(out)

    def drain(self, quiet=0.08, max_time=1.0):
        end = time.time() + max_time
        last = time.time()
        while time.time() < end and time.time() - last < quiet:
            try:
                d = self.sock.recv(65536)
                if d:
                    last = time.time()
            except socket.timeout:
                pass
            except OSError:
                break

    def read_until_prompt(self, timeout=5.0):
        buf = bytearray()
        end = time.time() + timeout
        while time.time() < end:
            try:
                d = self.sock.recv(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            if not d:
                break
            buf.extend(d)
            clean = self.strip_iac(bytes(buf))
            tail = clean[-80:]
            if b"ap>" in tail:
                time.sleep(0.05)
                self.drain(quiet=0.03, max_time=0.15)
                break
        return self.strip_iac(bytes(buf))

    def send(self, cmd, timeout=5.0):
        self.drain()
        self.sock.sendall(cmd.encode("utf-8") + b"\r\n")
        return self.read_until_prompt(timeout=timeout)

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


def ps_rows(console):
    txt = console.send("ps", timeout=8.0).decode("utf-8", "replace")
    rows = []
    for line in txt.splitlines():
        m = re.match(r"^\s*(\d+)\s+(\d+)\s+\d+\s", line)
        if m:
            rows.append((int(m.group(1)), int(m.group(2)), line))
    return rows


def reclaim_slots(console):
    """Print task table usage and, if nearly full, stop mico_statpoint tasks.

    The permanent BES threads + Xiaomi services consume ~124 of 128 slots.
    mico_statpoint (statistics reporter) is non-essential for local audio
    capture and owns 3 tasks: mico_statpoint, sp_nxreq and statpoint.
    """
    rows = ps_rows(console)
    print(f"[slots] used={len(rows)} free={max(0, MAX_TASKS - len(rows))}", flush=True)
    if MAX_TASKS - len(rows) >= 5:
        return rows
    targets = [(p, l.split()[-1]) for p, g, l in rows
               if re.search(r"\b(mico_statpoint|sp_nxreq|statpoint)\b", l)]
    for pid, name in targets:
        print(f"[slots] kill -9 {pid} ({name})", flush=True)
        console.send(f"kill -9 {pid}")
        time.sleep(0.2)
    rows = ps_rows(console)
    print(f"[slots] after reclaim: used={len(rows)} free={max(0, MAX_TASKS - len(rows))}", flush=True)
    return rows


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("host", help="L05C IP address (telnetd port 23)")
    ap.add_argument("commands", nargs="*", help="NSH commands to run")
    ap.add_argument("--port", type=int, default=23)
    ap.add_argument("--reclaim-slots", action="store_true",
                    help="report task-slot usage and stop mico_statpoint if slots are tight")
    ap.add_argument("-i", "--interactive", action="store_true", help="interactive shell")
    args = ap.parse_args()

    console = TelnetConsole(args.host, args.port)
    try:
        if args.reclaim_slots:
            reclaim_slots(console)
        for cmd in args.commands:
            out = console.send(cmd).decode("utf-8", "replace")
            out = out.replace("\r", "")
            print(out, end="" if out.endswith("\n") else "\n", flush=True)
        if args.interactive:
            print("Connected. Type NSH commands (Ctrl-D / 'exit' to quit).")
            try:
                while True:
                    line = input("l05c> ")
                    if not line.strip():
                        continue
                    if line.strip() in ("exit", "quit"):
                        break
                    out = console.send(line).decode("utf-8", "replace").replace("\r", "")
                    print(out, flush=True)
            except (EOFError, KeyboardInterrupt):
                print()
    finally:
        console.close()


if __name__ == "__main__":
    main()
