#!/usr/bin/env python3
"""Read-only L05C/L05B flash dumper over CH340 UART.

Protocol ported from fantomgs/bestool-py (MIT) with fixes:
- wr_seq wraps at 8 bits
- waits indefinitely (configurable) for BootROM two-stage SYNC
- verifies flash mapping before dumping
- resyncs programmer periodically and reports progress
No flash write commands are issued by this script.
"""
import argparse
import hashlib
import struct
import sys
import time
import zlib
from datetime import datetime, timedelta

import serial

BES_BAUD = 921600

CMD_SYNC = 0x50
CMD_CODE_INFO = 0x53
CMD_CODE = 0x54
CMD_RUN = 0x55
CMD_SECTOR_SIZE = 0x60
CMD_FLASH_CMD = 0x65
CMD_BULK_READ = 0x03


def log(*a):
    print(f"[{datetime.now().strftime('%H:%M:%S')}]", *a, flush=True)


def checksum(pkt):
    return (0xFF - (sum(pkt) & 0xFF)) & 0xFF


class Link:
    def __init__(self, port):
        self.port = port
        self.seq = 0
        self.rxbuf = bytearray()

    def send(self, msg_type, data=b""):
        pkt = bytearray([0xBE, msg_type, self.seq & 0xFF, len(data)])
        pkt.extend(data)
        pkt.append(checksum(pkt))
        self.seq = (self.seq + 1) & 0xFF
        self.port.write(pkt)
        self.port.flush()
        return pkt

    def _extract_packet(self, timeout=0.2):
        """Read from serial until a complete valid BES packet is available, or timeout."""
        end = time.time() + timeout
        while True:
            # strip noise before 0xBE
            while self.rxbuf and self.rxbuf[0] != 0xBE:
                self.rxbuf.pop(0)
            if len(self.rxbuf) >= 5:
                dlen = self.rxbuf[3]
                total = 5 + dlen
                if len(self.rxbuf) >= total:
                    raw = bytearray(self.rxbuf[:total])
                    if checksum(raw[:-1]) != raw[-1]:
                        # bad checksum; drop one byte and rescan
                        self.rxbuf.pop(0)
                        continue
                    del self.rxbuf[:total]
                    return raw
            if time.time() >= end:
                return None
            n = self.port.in_waiting
            if n:
                self.rxbuf.extend(self.port.read(n))
            else:
                chunk = self.port.read(1)
                if chunk:
                    self.rxbuf.extend(chunk)

    def read_packet(self, timeout=5.0):
        p = self._extract_packet(timeout)
        if p is None:
            raise TimeoutError("timeout waiting for BES packet")
        return p

    def send_sync(self):
        return self.send(CMD_SYNC, bytes([0x01]))

    def wait_bootloader(self, max_wait=900, sync_interval=0.25):
        log(f"Waiting for BootROM SYNC on {self.port.port} (up to {max_wait}s)...")
        log("Power on the speaker now (12V). Keep it powered.")
        start = time.time()
        last_send = 0.0
        raw_ascii = bytearray()

        def flush_ascii():
            if raw_ascii:
                text = raw_ascii.decode("utf-8", "replace").replace("\r", "")
                for line in text.splitlines():
                    if line.strip():
                        log("UART:", line[:200])
                raw_ascii.clear()

        while time.time() - start < max_wait:
            now = time.time()
            if now - last_send >= sync_interval:
                self.send_sync()
                last_send = now
            # inspect incoming
            n = self.port.in_waiting
            if n:
                data = self.port.read(n)
                self.rxbuf.extend(data)
                # keep printable stream separately for diagnostics
                for b in data:
                    if b == 0xBE:
                        pass
                    elif 32 <= b < 127 or b in (10, 13, 9):
                        raw_ascii.append(b)
                    elif len(raw_ascii) > 0:
                        raw_ascii.append(10)
            while True:
                # if buffer starts with 0xBE and looks like a packet, try parse
                while self.rxbuf and self.rxbuf[0] != 0xBE:
                    b = self.rxbuf.pop(0)
                    if 32 <= b < 127 or b in (10, 13, 9):
                        raw_ascii.append(b)
                    elif raw_ascii:
                        raw_ascii.append(10)
                if len(self.rxbuf) >= 5:
                    dlen = self.rxbuf[3]
                    total = 5 + dlen
                    if len(self.rxbuf) >= total:
                        raw = bytearray(self.rxbuf[:total])
                        if checksum(raw[:-1]) == raw[-1]:
                            del self.rxbuf[:total]
                            cmd, data = raw[1], raw[4:-1]
                            log(f"RX packet cmd=0x{cmd:02x} data={data.hex(' ')}")
                            if cmd == CMD_SYNC and data:
                                code = data[0]
                                if code == 0x00:
                                    log("SYNC stage 1 (0x00): bootloader initializing, send SYNC again")
                                    last_send = 0.0
                                elif code == 0x02:
                                    log("SYNC stage 2 (0x02): bootloader ready")
                                    flush_ascii()
                                    return "bootloader"
                                elif code == 0x0F:
                                    log("SYNC reply 0x0f: programmer already running")
                                    # consume the SECTOR_SIZE packet the programmer sends next
                                    end_ss = time.time() + 3
                                    while time.time() < end_ss:
                                        p_ss = self._extract_packet(0.3)
                                        if p_ss is None:
                                            continue
                                        c_ss, d_ss = p_ss[1], p_ss[4:-1]
                                        if c_ss == CMD_SECTOR_SIZE:
                                            ver, ssize = struct.unpack("<HI", d_ss)
                                            log(f"Programmer already running: ver 0x{ver:04x}, sector 0x{ssize:08x}")
                                            break
                                    flush_ascii()
                                    return "programmer"
                                elif code in (0x55, 0x56, 0x57):
                                    log(f"SYNC secure-mode reply 0x{code:02x} (continuing)")
                                else:
                                    log(f"SYNC unknown reply 0x{code:02x}")
                            elif cmd == CMD_SECTOR_SIZE:
                                log("SECTOR_SIZE packet noticed")
                            continue
                        else:
                            self.rxbuf.pop(0)
                            continue
                break
            # periodically print raw boot text if no packet
            if len(raw_ascii) > 200:
                flush_ascii()
        raise TimeoutError("BootROM SYNC did not arrive in time")

    def resync_programmer(self):
        self.send_sync()
        end = time.time() + 5
        saw_prog = False
        while time.time() < end:
            p = self._extract_packet(0.5)
            if p is None:
                continue
            cmd, data = p[1], p[4:-1]
            log(f"resync RX cmd=0x{cmd:02x} data={data.hex(' ')}")
            if cmd == CMD_SYNC and data and data[0] == 0x0F:
                saw_prog = True
            elif cmd == CMD_SECTOR_SIZE:
                if not saw_prog:
                    return
                ver, ssize = struct.unpack("<HI", data)
                log(f"Resync OK: programmer ver 0x{ver:04x}, sector 0x{ssize:08x}")
                return
            elif cmd == CMD_SYNC and data and data[0] == 0x02:
                raise RuntimeError("Programmer disappeared, back at bootloader")
        log("Resync timeout (continuing anyway)")

    def load_programmer(self, blob_path):
        with open(blob_path, "rb") as f:
            payload = f.read()
        entry, security, version, _, build_info_addr = struct.unpack("<IHHII", payload[:16])
        log(f"Programmer header: entry=0x{entry:08x} sec={security} ver={version} buildaddr=0x{build_info_addr:08x}")
        dst_addr = None
        if entry == 0xBE57EC1C:
            if version in (0, 2):
                code_offset = 0x41C
            elif version == 4:
                code_offset = 0x61C
            else:
                raise RuntimeError(f"Unsupported programmer format version {version}")
            dst_addr = struct.unpack("<I", payload[-4:])[0]
            code_payload = payload[code_offset:-4]
            build_info = code_payload[build_info_addr - dst_addr:].decode("utf-8")
            log(f"Programmer build: {build_info}, load addr 0x{dst_addr:08x}")
        else:
            code_payload = payload
        size = len(code_payload)
        w_entry, w_param, sp, address = struct.unpack("<IIII", code_payload[:16])
        if dst_addr is not None and dst_addr != address:
            raise RuntimeError("load address mismatch")
        crc = zlib.crc32(code_payload)
        log(f"Sending CODE_INFO addr=0x{address:08x} size={size} crc=0x{crc:08x}")
        self.send(CMD_CODE_INFO, struct.pack("<III", address, size, crc))
        while True:
            p = self.read_packet(10)
            cmd, data = p[1], p[4:-1]
            log(f"CODE_INFO reply cmd=0x{cmd:02x} data={data.hex(' ')}")
            if cmd == CMD_CODE_INFO:
                if data[0] == 0:
                    break
                if data[0] == 0x0F:
                    log("Programmer already running (0x0f)")
                    return
                raise RuntimeError(f"CODE_INFO rejected: 0x{data[0]:02x}")
        log("Sending CODE payload...")
        self.send(CMD_CODE, bytes([0x00, 0x00, 0x00]))
        self.port.write(code_payload)
        self.port.flush()
        while True:
            p = self.read_packet(20)
            cmd, data = p[1], p[4:-1]
            log(f"CODE reply cmd=0x{cmd:02x} data={data.hex(' ')}")
            if cmd == CMD_CODE:
                if data[0] == 0x20:
                    break
                raise RuntimeError(f"CODE load error 0x{data[0]:02x}")
            if cmd == CMD_SECTOR_SIZE:
                return
        log("Sending RUN...")
        self.send(CMD_RUN, b"")
        while True:
            p = self.read_packet(20)
            cmd, data = p[1], p[4:-1]
            log(f"RUN reply cmd=0x{cmd:02x} data={data.hex(' ')}")
            if cmd == CMD_SECTOR_SIZE:
                ver, ssize = struct.unpack("<HI", data)
                log(f"Programmer running: ver 0x{ver:04x}, sector size 0x{ssize:08x}")
                return ver, ssize
            if cmd == CMD_RUN:
                raise RuntimeError("Programmer exited instead of running")

    def flash_info(self):
        self.send(CMD_FLASH_CMD, bytes([0x11]))
        p = self.read_packet(5)
        log(f"Flash ID reply: {p[4:-1].hex(' ')}")
        self.send(CMD_FLASH_CMD, bytes([0x12]))
        p = self.read_packet(5)
        log(f"Flash UID reply: {p[4:-1].hex(' ')}")

    def bulk_read(self, address, size, timeout=10.0):
        self.send(CMD_BULK_READ, struct.pack("<II", address, size))
        end = time.time() + timeout
        pkt = None
        while time.time() < end:
            p = self._extract_packet(0.5)
            if p is None:
                continue
            cmd, data = p[1], p[4:-1]
            if cmd == CMD_BULK_READ:
                if not data or data[0] != 0:
                    raise RuntimeError(f"BULK_READ status error: {data.hex(' ')}")
                pkt = p
                break
            else:
                log(f"Ignoring packet during BULK_READ cmd=0x{cmd:02x} data={data.hex(' ')}")
        if pkt is None:
            raise TimeoutError(f"BULK_READ command reply timeout at 0x{address:08x}")
        # read raw payload bytes; some may already be buffered after the command reply
        out = bytearray()
        if self.rxbuf:
            take = min(len(self.rxbuf), size)
            out.extend(self.rxbuf[:take])
            del self.rxbuf[:take]
        end = time.time() + timeout
        while len(out) < size and time.time() < end:
            n = self.port.in_waiting
            if n:
                out.extend(self.port.read(min(n, size - len(out))))
            else:
                chunk = self.port.read(min(size - len(out), 1024))
                if chunk:
                    out.extend(chunk)
        if len(out) != size:
            raise TimeoutError(f"BULK_READ short read at 0x{address:08x}: {len(out)}/{size}")
        return bytes(out)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("port", default="COM5", nargs="?", help="serial port (default: COM5)")
    ap.add_argument("--out", default="backup/flash_16mb.bin")
    ap.add_argument("--blob", default="tools/bestool-py/payload/programmer2001.bin")
    ap.add_argument("--wait", type=int, default=900)
    ap.add_argument("--size", type=lambda x: int(x, 0), default=0x1000000)
    ap.add_argument("--chunk", type=lambda x: int(x, 0), default=0x4000)
    ap.add_argument("--offset", type=lambda x: int(x, 0), default=0)
    ap.add_argument("--resume", action="store_true")
    args = ap.parse_args()

    ser = serial.Serial(args.port, BES_BAUD, timeout=0.05, write_timeout=5)
    link = Link(ser)
    try:
        state = link.wait_bootloader(max_wait=args.wait)
        if state == "bootloader":
            link.load_programmer(args.blob)
        else:
            log("Programmer already active; skipping load")
        time.sleep(0.3)
        link.flash_info()

        # Determine which base exposes the 16MB flash and check firmware header magic.
        candidates = [0x2C000000, 0x28000000]
        base = None
        for cand in candidates:
            try:
                hdr = link.bulk_read(cand + 0x80000, 16, timeout=5)
                log(f"Probe 0x{cand + 0x80000:08x}: {hdr.hex(' ')}")
                if hdr[:4] == bytes.fromhex("1cec57be"):
                    base = cand
                    log(f"Found firmware magic 1C EC 57 BE at base 0x{cand:08x} + 0x80000")
            except Exception as e:
                log(f"Probe base 0x{cand:08x} failed: {e}")
        if base is None:
            # fall back to first candidate that can read basic data
            for cand in candidates:
                try:
                    hdr = link.bulk_read(cand, 16, timeout=5)
                    log(f"Fallback probe 0x{cand:08x}: {hdr.hex(' ')}")
                    if hdr != b"\xff" * 16:
                        base = cand
                        log(f"Using fallback base 0x{cand:08x}")
                        break
                except Exception as e:
                    log(f"Fallback probe 0x{cand:08x} failed: {e}")
        if base is None:
            raise RuntimeError("Cannot determine flash read base")

        log(f"Dumping 0x{args.size:x} bytes from 0x{base:08x} to {args.out}")
        import os
        os.makedirs(os.path.dirname(args.out), exist_ok=True)
        t0 = time.time()
        last_resync = time.time()
        offset = args.offset
        if offset:
            if not args.resume:
                raise RuntimeError("--offset requires --resume")
            if os.path.getsize(args.out) != offset:
                raise RuntimeError(f"resume size mismatch: {os.path.getsize(args.out)} != {offset}")
            log(f"Resuming at offset 0x{offset:x}")
            f = open(args.out, "r+b")
            f.seek(offset)
        else:
            f = open(args.out, "wb")
        with f:
            addr = base + offset
            remain = args.size - offset
            done = offset
            while remain > 0:
                n = min(args.chunk, remain)
                data = None
                for attempt in range(4):
                    try:
                        data = link.bulk_read(addr, n, timeout=15)
                        break
                    except Exception as e:
                        log(f"Read error at 0x{addr:08x} attempt {attempt+1}: {e}")
                        time.sleep(0.2)
                        try:
                            link.resync_programmer()
                        except Exception as e2:
                            log(f"Resync error: {e2}")
                if data is None:
                    raise RuntimeError(f"Failed to read 0x{n:x} bytes at 0x{addr:08x} after retries")
                f.write(data)
                addr += len(data)
                remain -= len(data)
                done += len(data)
                if done % (0x100000) < args.chunk or remain == 0:
                    fps = (done - offset) / max(time.time() - t0, 1e-6)
                    log(f"Progress {done}/{args.size} ({done/args.size*100:.1f}%) {fps/1024:.0f} KiB/s")
                if time.time() - last_resync > 10:
                    link.resync_programmer()
                    last_resync = time.time()
                time.sleep(0.01)
            f.flush()
            os.fsync(f.fileno())
        digest = hashlib.sha256(open(args.out, "rb").read()).hexdigest()
        log(f"DONE file={args.out} size={os.path.getsize(args.out)} sha256={digest}")
        print(f"SHA256 {digest} {args.out}", flush=True)
    finally:
        try:
            ser.close()
        except Exception:
            pass


if __name__ == "__main__":
    main()
