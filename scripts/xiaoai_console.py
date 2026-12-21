#!/usr/bin/env python3
"""Capture L05C boot output and detect the NuttX shell prompt (ap>/nsh>/login:).

Also watches for BootROM SYNC packets for diagnostics.  If BootROM stays in
download mode, this script tries a simple SYNC handshake + FLASH_BOOT; note
that on L05C 1.68.2 FLASH_BOOT from bootloader mode does NOT boot the firmware
(see docs/flash-protocol.md).  The verified recovery is to load the programmer
and send SYS FLASH_BOOT while it is running, or simply power-cycle the speaker.
"""
import argparse
import sys
import time

import serial

BES_BAUD = 921600


def checksum(pkt):
    return (0xFF - (sum(pkt) & 0xFF)) & 0xFF


def pkt(cmd, seq, data=b""):
    p = bytearray([0xBE, cmd, seq & 0xFF, len(data)])
    p.extend(data)
    p.append(checksum(p))
    return bytes(p)


def extract_packet(buf, timeout=0.0):
    """Extract one valid BES packet from buf if present."""
    while buf and buf[0] != 0xBE:
        buf.pop(0)
    if len(buf) >= 5:
        total = 5 + buf[3]
        if len(buf) >= total:
            raw = bytearray(buf[:total])
            if checksum(raw[:-1]) == raw[-1]:
                del buf[:total]
                return raw
            buf.pop(0)
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("port", default="COM5", nargs="?")
    ap.add_argument("--wait", type=int, default=240)
    ap.add_argument("--log", default="backup/console_boot.log")
    args = ap.parse_args()

    ser = serial.Serial(args.port, BES_BAUD, timeout=0.05)
    out = open(args.log, "wb")
    buf = bytearray()
    pktbuf = bytearray()
    start = time.time()
    sync_seen = None
    boot_forced = False
    prompt_seen = None
    login_seen = False
    commands = [b"\r\n", b"free\r\n", b"df -h\r\n", b"ps\r\n"]
    cmd_idx = 0
    last_cmd = 0.0
    prompt_time = None
    last_nudge = 0.0
    saw_text = False

    print(f"Listening on {args.port} at {BES_BAUD} for up to {args.wait}s; power on the speaker now.", flush=True)
    try:
        while time.time() - start < args.wait:
            now = time.time()
            data = ser.read(4096)
            if data:
                out.write(data)
                out.flush()
                buf.extend(data)
                pktbuf.extend(data)
                # ASCII-safe live preview for the task log
                txt = "".join(chr(b) if 32 <= b < 127 or b in (10, 13, 9) else "." for b in data)
                print(txt, end="", flush=True)
                if len(buf) > 4096:
                    del buf[:-4096]

            # parse any BES packets
            while True:
                p = extract_packet(pktbuf)
                if p is None:
                    break
                cmd = p[1]
                d = p[4:-1]
                print(f"\n[BES packet cmd=0x{cmd:02x} data={d.hex(' ')}]", flush=True)
                if cmd == 0x50 and sync_seen is None:
                    sync_seen = now
                    print("[BootROM SYNC request seen; waiting 2s for normal boot]", flush=True)

            tail = bytes(buf[-400:])
            if prompt_seen is None:
                if b"ap>" in tail:
                    prompt_seen = "ap>"
                    prompt_time = now
                    print("\n=== DETECTED PROMPT ap> ===", flush=True)
                elif b"nsh>" in tail:
                    prompt_seen = "nsh>"
                    prompt_time = now
                    print("\n=== DETECTED PROMPT nsh> ===", flush=True)
                elif b"login:" in tail.lower():
                    login_seen = True
                    print("\n=== DETECTED login: (patch may have failed) ===", flush=True)

            # If BootROM asked for SYNC and did not proceed on its own, handshake and FLASH_BOOT.
            if sync_seen is not None and not boot_forced and prompt_seen is None and now - sync_seen > 2.0:
                print("[Sending SYNC handshake + FLASH_BOOT to jump to firmware]", flush=True)
                try:
                    got_ready = False
                    end = time.time() + 2.5
                    seq = 0
                    last_sync = 0.0
                    while time.time() < end and not got_ready:
                        if time.time() - last_sync > 0.2:
                            ser.write(pkt(0x50, seq, b"\x01"))
                            ser.flush()
                            seq = (seq + 1) & 0xFF
                            last_sync = time.time()
                        d2 = ser.read(1024)
                        if d2:
                            out.write(d2); out.flush()
                            pktbuf.extend(d2)
                            print("\n[HS RX]", d2.hex(" "), flush=True)
                        while True:
                            p2 = extract_packet(pktbuf)
                            if p2 is None:
                                break
                            if p2[1] == 0x50 and p2[4] == 0x02:
                                got_ready = True
                    if got_ready:
                        ser.write(pkt(0x00, 1, b"\xf3"))
                        ser.flush()
                        print("[Sent FLASH_BOOT]", flush=True)
                        time.sleep(0.3)
                        d3 = ser.read(1024)
                        if d3:
                            out.write(d3); out.flush()
                            print("[FLASH_BOOT RX]", d3.hex(" "), flush=True)
                    else:
                        print("[SYNC handshake did not reach 0x02; continuing to listen]", flush=True)
                except Exception as e:
                    print(f"[boot force error: {e}]", flush=True)
                boot_forced = True

            # nudge with Enter only if real boot text appeared and no prompt yet
            if prompt_seen is None and now - start > 2.0:
                if any(k in tail for k in (b"NuttX", b"MiAi", b"Booting", b"boot", b"NSh", b"nsh")):
                    saw_text = True
                if saw_text and now - last_nudge > 2.0:
                    ser.write(b"\r")
                    ser.flush()
                    last_nudge = now

            if prompt_seen is not None:
                if cmd_idx == 0:
                    if now - prompt_time > 0.4 and now - last_cmd > 0.4:
                        ser.write(commands[cmd_idx]); ser.flush()
                        last_cmd = now; cmd_idx += 1
                elif cmd_idx < len(commands):
                    if now - last_cmd > 1.2:
                        ser.write(commands[cmd_idx]); ser.flush()
                        last_cmd = now; cmd_idx += 1
                else:
                    if now - last_cmd > 2.0:
                        print("\n=== COMMANDS COMPLETE ===", flush=True)
                        break
        print(f"\n=== DONE prompt={prompt_seen} login={login_seen} bytes={len(buf)} ===", flush=True)
    finally:
        out.close()
        ser.close()


if __name__ == "__main__":
    main()
