#!/usr/bin/env python3
"""Enable persistent telnetd root shell on L05C 1.68.2 (no serial needed daily).

Builds on the already-applied OTA-disable patch. Replaces the rcS line
    "    #ico_ota &\n"   (15 bytes)
with
    "    telnetd & \n"   (15 bytes)
so /etc/init.d/rcS starts telnetd at every normal boot while mico_ota stays
disabled. Only the 32 KiB flash block [0x668000, 0x670000) is rewritten.
After verification, calls SYS FLASH_BOOT from programmer mode to boot firmware.
"""
import argparse
import hashlib
import struct
import time
import zlib

import serial

from xiaoai_dump import BES_BAUD, Link, log

FLASH_READ_BASE = 0x28000000
FLASH_WRITE_BASE = 0x2C000000
BLOCK_OFFSET = 0x668000
BLOCK_SIZE = 0x8000
PATCH_OFF = 0x66A07A
PATCH_IN_BLOCK = PATCH_OFF - BLOCK_OFFSET
OLD_LINE = b"    #ico_ota &\n"
NEW_LINE = b"    telnetd & \n"
assert len(OLD_LINE) == len(NEW_LINE) == 15


def raw_packet(cmd, seq, data):
    pkt = bytearray([0xBE, cmd, seq & 0xFF, len(data)])
    pkt.extend(data)
    pkt.append((0xFF - (sum(pkt) & 0xFF)) & 0xFF)
    return bytes(pkt)


def wait_cmd(link, expected_cmd, timeout=30):
    end = time.time() + timeout
    while time.time() < end:
        try:
            p = link.read_packet(max(0.2, end - time.time()))
        except TimeoutError:
            continue
        cmd, seq, data = p[1], p[2], p[4:-1]
        log(f"RX cmd=0x{cmd:02x} seq=0x{seq:02x} data={data.hex(' ')}")
        if cmd == expected_cmd:
            return seq, data
    raise TimeoutError(f"timeout waiting for cmd 0x{expected_cmd:02x}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("port", default="COM5", nargs="?")
    ap.add_argument("--backup", default="backup/flash_16mb.bin")
    ap.add_argument("--current-image", default="backup/flash_16mb_login_otaoff.bin",
                    help="local reference image matching current device flash")
    ap.add_argument("--blob", default="tools/bestool-py/payload/programmer2001.bin")
    ap.add_argument("--patched-image", default="backup/flash_16mb_login_otaoff_telnet.bin")
    ap.add_argument("--reboot-first", action="store_true",
                    help="send 'reboot' to the running NuttX shell and wait for BootROM SYNC")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    backup = open(args.backup, "rb").read()
    current_img = bytearray(open(args.current_image, "rb").read())
    if len(backup) != 0x1000000 or len(current_img) != 0x1000000:
        raise RuntimeError("image size is not 16 MiB")
    block_off_in_img = BLOCK_OFFSET
    cur_block = bytes(current_img[block_off_in_img:block_off_in_img + BLOCK_SIZE])
    log(f"Current image rcS fragment: {cur_block[PATCH_IN_BLOCK-4:PATCH_IN_BLOCK+20]!r}")
    if cur_block[PATCH_IN_BLOCK - 4:PATCH_IN_BLOCK + len(OLD_LINE) - 4] != OLD_LINE:
        raise RuntimeError("expected '#ico_ota &' line not found in current image")
    if backup[PATCH_OFF - 4:PATCH_OFF + len(OLD_LINE) - 4] != OLD_LINE.replace(b"#", b"m"):
        # backup original line check: original was '    mico_ota &\n'
        if backup[PATCH_OFF - 4:PATCH_OFF + len(OLD_LINE) - 4] != b"    mico_ota &\n":
            raise RuntimeError("unexpected original backup rcS line")

    patched_block = bytearray(cur_block)
    rel = PATCH_IN_BLOCK - 4
    patched_block[rel:rel + len(NEW_LINE)] = NEW_LINE
    patched_block = bytes(patched_block)

    full_patched = bytearray(current_img)
    full_patched[PATCH_OFF - 4:PATCH_OFF - 4 + len(NEW_LINE)] = NEW_LINE
    with open(args.patched_image, "wb") as f:
        f.write(full_patched)
    log(f"Expected patched block sha256={hashlib.sha256(patched_block).hexdigest()}")
    log(f"Patched reference image sha256={hashlib.sha256(full_patched).hexdigest()} -> {args.patched_image}")

    ser = serial.Serial(args.port, BES_BAUD, timeout=0.05, write_timeout=5)
    link = Link(ser)
    try:
        if args.reboot_first:
            log("Sending 'reboot' to running NuttX shell to enter BootROM...")
            time.sleep(0.2)
            ser.reset_input_buffer()
            ser.write(b"\r\nreboot\r\n")
            ser.flush()
            time.sleep(0.3)
        state = link.wait_bootloader(max_wait=30 if args.reboot_first else 900)
        if state == "bootloader":
            link.load_programmer(args.blob)
            time.sleep(0.3)
        else:
            log("Programmer already running")
        link.flash_info()

        current = link.bulk_read(FLASH_READ_BASE + BLOCK_OFFSET, BLOCK_SIZE, timeout=15)
        if current == patched_block:
            log("Telnetd patch already present on device; nothing to write")
            return
        if current != cur_block:
            diffs = [i for i, (a, b) in enumerate(zip(current, cur_block)) if a != b]
            raise RuntimeError(f"Device block differs from current reference at {len(diffs)} bytes, first {[hex(i) for i in diffs[:10]]}; aborting")
        log("Pre-write check OK: device block matches current reference image")

        if args.dry_run:
            log("Dry run only; no erase/burn sent")
            return

        write_addr = FLASH_WRITE_BASE + BLOCK_OFFSET
        erase_data = struct.pack("<II", write_addr, BLOCK_SIZE) + bytes([0x00, 0x80, 0x00, 0x00])
        req = raw_packet(0x61, 0x05, erase_data)
        log(f"TX ERASE_BURN_START addr=0x{write_addr:08x} len=0x{BLOCK_SIZE:x}: {req.hex(' ')}")
        ser.write(req)
        ser.flush()
        seq, data = wait_cmd(link, 0x61, timeout=30)
        if not data or data[0] != 0x00:
            raise RuntimeError(f"ERASE_BURN_START failed: {data.hex(' ')}")
        log("Erase accepted; sending 32 KiB block...")

        crc = zlib.crc32(patched_block) & 0xFFFFFFFF
        chunk = 0
        burn_data = struct.pack("<H", BLOCK_SIZE) + b"\x00\x00" + struct.pack("<I", crc) + bytes([chunk & 0xFF, 0x00, 0x00])
        req = raw_packet(0x62, 0xC1 + chunk, burn_data)
        log(f"TX ERASE_BURN_DATA seq=0x{0xC1+chunk:02x} crc=0x{crc:08x} header={req.hex(' ')} + {len(patched_block)} bytes")
        ser.write(req)
        ser.write(patched_block)
        ser.flush()
        time.sleep(0.4)
        end = time.time() + 60
        ok = False
        while time.time() < end:
            try:
                p = link.read_packet(1.0)
            except TimeoutError:
                continue
            cmd, rseq, data = p[1], p[2], p[4:-1]
            log(f"ACK RX cmd=0x{cmd:02x} seq=0x{rseq:02x} data={data.hex(' ')}")
            if cmd == 0x62:
                if len(data) >= 3:
                    status, b1, b2 = data[0], data[1], data[2]
                    log(f"Burn reply status=0x{status:02x} bytes={b1:02x} {b2:02x}")
                    if status in (0x00, 0x60):
                        ok = True
                        break
                    raise RuntimeError(f"Burn failed with status 0x{status:02x}")
                else:
                    raise RuntimeError(f"Short burn reply: {data.hex(' ')}")
        if not ok:
            raise TimeoutError("No burn acknowledgement")

        log("Write sent; verifying readback...")
        time.sleep(0.5)
        try:
            link.resync_programmer()
        except Exception as e:
            log(f"Resync after write warning: {e}")
        rb = link.bulk_read(FLASH_READ_BASE + BLOCK_OFFSET, BLOCK_SIZE, timeout=15)
        rb2 = link.bulk_read(FLASH_WRITE_BASE + BLOCK_OFFSET, BLOCK_SIZE, timeout=15)
        log(f"Readback 0x28000000 base matches patched block: {rb == patched_block}")
        log(f"Readback 0x2C000000 base matches patched block: {rb2 == patched_block}")
        log(f"Readback rcS line: {rb[rel:rel+len(NEW_LINE)]!r} (expected {NEW_LINE!r})")
        if rb != patched_block or rb2 != patched_block:
            diffs = [i for i, (a, b) in enumerate(zip(rb, patched_block)) if a != b]
            log(f"Diff count={len(diffs)} first={[hex(i) for i in diffs[:10]]}")
            raise RuntimeError("Readback mismatch!")
        log("PATCH VERIFIED: 32 KiB romfs block written and read back byte-for-byte")

        log("Sending SYS FLASH_BOOT in programmer mode to boot firmware...")
        try:
            link.send(0x00, b"\xf3")
            end = time.time() + 3
            while time.time() < end:
                try:
                    p = link.read_packet(0.5)
                    log(f"FLASH_BOOT RX cmd=0x{p[1]:02x} data={p[4:-1].hex(' ')}")
                except TimeoutError:
                    break
            log("FLASH_BOOT sent; speaker should boot normally")
        except Exception as e:
            log(f"FLASH_BOOT warning: {e}")
    finally:
        try:
            ser.close()
        except Exception:
            pass


if __name__ == "__main__":
    main()
