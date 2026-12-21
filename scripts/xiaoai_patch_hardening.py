#!/usr/bin/env python3
"""L05C 1.68.2 hardening patch (patch 4, run while the UART is still attached):

1) rcS (flash 0x66A065): 'm' -> '#' in "    mico_statpoint &\n", turning the
   Xiaomi statistics reporter autostart into a comment.  This permanently frees
   the 3 task slots it occupies (mico_statpoint + sp_nxreq + statpoint), which
   makes built-in apps usable over telnet without killing tasks after every boot.

2) upgrade_proxy_send_check_start (flash 0x16B1A8, VA 0x2C16B1A8):
   first 4 bytes 7f b5 00 23 (push {r0-r6,lr}; movs r3,#0) -> 00 20 70 47
   (movs r0,#0; bx lr).  This makes every OTA check-start call a no-op,
   covering the mico_aivs voice-confirmed upgrade path as well as mico_ota.

Only the 32 KiB blocks [0x668000, 0x670000) and [0x168000, 0x170000) are
rewritten, each verified against the current reference image before writing
and read back from both flash aliases afterwards.  After both blocks pass,
SYS FLASH_BOOT is sent while the programmer is still running to boot firmware.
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
BLOCK_SIZE = 0x8000

# (name, block_offset, patch_offset, expected_old, new_bytes)
PATCHES = [
    (
        "rcS mico_statpoint autostart -> comment",
        0x668000,
        0x66A065,
        b"m",
        b"#",
    ),
    (
        "upgrade_proxy_send_check_start -> return 0",
        0x168000,
        0x16B1A8,
        bytes.fromhex("7f b5 00 23"),
        bytes.fromhex("00 20 70 47"),
    ),
]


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


def write_block(link, ser, block_offset, old_block, new_block):
    current = link.bulk_read(FLASH_READ_BASE + block_offset, BLOCK_SIZE, timeout=15)
    if current == new_block:
        log(f"Block 0x{block_offset:x}: already patched; skipping")
        return
    if current != old_block:
        diffs = [i for i, (a, b) in enumerate(zip(current, old_block)) if a != b]
        raise RuntimeError(
            f"Device block 0x{block_offset:x} differs from reference at {len(diffs)} bytes, "
            f"first {[hex(i) for i in diffs[:10]]}; aborting"
        )
    log(f"Block 0x{block_offset:x}: pre-write check OK")

    write_addr = FLASH_WRITE_BASE + block_offset
    erase_data = struct.pack("<II", write_addr, BLOCK_SIZE) + bytes([0x00, 0x80, 0x00, 0x00])
    req = raw_packet(0x61, 0x05, erase_data)
    log(f"TX ERASE_BURN_START addr=0x{write_addr:08x} len=0x{BLOCK_SIZE:x}: {req.hex(' ')}")
    ser.write(req)
    ser.flush()
    seq, data = wait_cmd(link, 0x61, timeout=30)
    if not data or data[0] != 0x00:
        raise RuntimeError(f"ERASE_BURN_START failed: {data.hex(' ')}")
    log("Erase accepted; sending 32 KiB block...")

    crc = zlib.crc32(new_block) & 0xFFFFFFFF
    chunk = 0
    burn_data = struct.pack("<H", BLOCK_SIZE) + b"\x00\x00" + struct.pack("<I", crc) + bytes([chunk & 0xFF, 0x00, 0x00])
    req = raw_packet(0x62, 0xC1 + chunk, burn_data)
    log(f"TX ERASE_BURN_DATA seq=0x{0xC1+chunk:02x} crc=0x{crc:08x} header={req.hex(' ')} + {len(new_block)} bytes")
    ser.write(req)
    ser.write(new_block)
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
                status = data[0]
                if status in (0x00, 0x60):
                    ok = True
                    break
                raise RuntimeError(f"Burn failed with status 0x{status:02x}")
            raise RuntimeError(f"Short burn reply: {data.hex(' ')}")
    if not ok:
        raise TimeoutError("No burn acknowledgement")

    log("Write sent; verifying readback...")
    time.sleep(0.5)
    try:
        link.resync_programmer()
    except Exception as e:
        log(f"Resync after write warning: {e}")
    rb = link.bulk_read(FLASH_READ_BASE + block_offset, BLOCK_SIZE, timeout=15)
    rb2 = link.bulk_read(FLASH_WRITE_BASE + block_offset, BLOCK_SIZE, timeout=15)
    log(f"Readback 0x28000000 base matches patched block: {rb == new_block}")
    log(f"Readback 0x2C000000 base matches patched block: {rb2 == new_block}")
    if rb != new_block or rb2 != new_block:
        diffs = [i for i, (a, b) in enumerate(zip(rb, new_block)) if a != b]
        log(f"Diff count={len(diffs)} first={[hex(i) for i in diffs[:10]]}")
        raise RuntimeError(f"Readback mismatch for block 0x{block_offset:x}!")
    log(f"BLOCK 0x{block_offset:x} VERIFIED")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("port", default="COM5", nargs="?")
    ap.add_argument("--current-image", default="backup/flash_16mb_login_otaoff_telnet.bin",
                    help="local reference image matching current device flash")
    ap.add_argument("--blob", default="tools/bestool-py/payload/programmer2001.bin")
    ap.add_argument("--patched-image", default="backup/flash_16mb_login_otaoff_telnet_hardened.bin")
    ap.add_argument("--reboot-first", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    current_img = bytearray(open(args.current_image, "rb").read())
    if len(current_img) != 0x1000000:
        raise RuntimeError("current image size is not 16 MiB")

    old_blocks = {}
    new_blocks = {}
    patched = bytearray(current_img)
    for name, block_off, patch_off, old, new in PATCHES:
        old_block = bytes(current_img[block_off:block_off + BLOCK_SIZE])
        rel = patch_off - block_off
        if not (0 <= rel and rel + len(old) <= BLOCK_SIZE):
            raise RuntimeError(f"{name}: patch offset 0x{patch_off:x} is outside block 0x{block_off:x}")
        if old_block[rel:rel + len(old)] != old:
            raise RuntimeError(
                f"{name}: expected {old.hex(' ')} at 0x{patch_off:x}, "
                f"found {old_block[rel:rel+len(old)].hex(' ')}"
            )
        new_block = bytearray(old_block)
        new_block[rel:rel + len(new)] = new
        new_block = bytes(new_block)
        old_blocks[block_off] = old_block
        new_blocks[block_off] = new_block
        patched[patch_off:patch_off + len(new)] = new
        log(f"Prepared: {name} at 0x{patch_off:x}: {old.hex(' ')} -> {new.hex(' ')}")

    patched = bytes(patched)
    with open(args.patched_image, "wb") as f:
        f.write(patched)
    log(f"Patched reference image sha256={hashlib.sha256(patched).hexdigest()} -> {args.patched_image}")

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

        if args.dry_run:
            for block_off in old_blocks:
                cur = link.bulk_read(FLASH_READ_BASE + block_off, BLOCK_SIZE, timeout=15)
                log(f"Dry run: block 0x{block_off:x} matches current reference: {cur == old_blocks[block_off]}")
            return

        for block_off in old_blocks:
            write_block(link, ser, block_off, old_blocks[block_off], new_blocks[block_off])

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
