#!/usr/bin/env python3
"""Offline patch generator: raise the L05C NuttX task-slot limit from 128 to 256.

Works on a 16 MiB flash dump (e.g. backup/flash_16mb_final_dump.bin, with the
usual login/OTA/telnetd/hardening patches already applied).  It does not talk to
the device; it verifies every original byte and writes:

  * --output   full patched 16 MiB reference image
  * --pages    optional record file used by our runtime flasher:
               repeated [u32 app_off][4096-byte page], where
               app_off = flash_offset - 0x80000 (the /dev/app offset)

Patch summary
-------------
NuttX scheduler (RAM image copied from flash, VA = flash_offset + 0x17F20C):
  * g_pidhash relocated from 0x3400ffec (128 x 12 bytes) to 0x347ff400
    (256 x 12 bytes); the NuttX heap end shrinks 0x34800000 -> 0x347ff000.
  * all 7 g_pidhash literal pools, the task-table init loop and every
    `pid & 0x7f` mask in get_tcb / free / lookup / allocator are updated.
  * task iterator bound 128 -> 256 entries.

procfs XIP code (flash 0x442000 page):
  * root /proc directory snapshots PIDs into a fixed buffer; widen the buffer
    from 0x114 to 0x214 bytes, move the ops pointer 0x110 -> 0x210 and raise
    the debug-assert limit from 0x7f to 0xff.  Without this, ps / ls /proc
    assert and reboot once more than 128 tasks exist.

Caveats: 256 is a hard table limit.  The allocator retry count and the CPU
stats normalization loop are still 128-entry loops; 224 tasks were verified
stable in testing, but very close to 256 slots allocation may fail.
"""
import argparse
import hashlib
import struct
from pathlib import Path

FLASH_SIZE = 0x1000000
APP_BASE = 0x80000  # /dev/app maps to flash offset 0x80000
VA_FLASH_DELTA = 0x17F20C  # VA of the NuttX RAM image = flash offset + delta


def va2fo(va: int) -> int:
    return va - VA_FLASH_DELTA


# (flash_offset, expected_old, new, description)
PATCHES = []


def add_fo(fo: int, old_hex: str, new_hex: str, what: str) -> None:
    old = bytes.fromhex(old_hex)
    new = bytes.fromhex(new_hex)
    assert len(old) == len(new), what
    PATCHES.append((fo, old, new, what))


def add_va(va: int, old_hex: str, new_hex: str, what: str) -> None:
    add_fo(va2fo(va), old_hex, new_hex, what)


# Heap end: 0x34800000 -> 0x347ff000 (reserve space for the larger task table)
add_fo(0xB863C, "00 00 80 34", "00 f0 7f 34", "heap end 0x34800000 -> 0x347ff000")

# All literal pools pointing at g_pidhash: 0x3400ffec -> 0x347ff400
for _fo in (0x922F8, 0x93A6C, 0x93AD0, 0x93D74, 0x940D8, 0x9412C, 0x95A4C):
    add_fo(_fo, "ec ff 00 34", "00 f4 7f 34", f"g_pidhash literal -> 0x347ff400 @{_fo:x}")

# Scheduler init / lookup / free / statistics / allocator
add_va(0x21135E, "4f f6 ff 70", "40 f2 00 15", "task table init: movw r5,#0x100")
add_va(0x21138C, "01 3d 13 60 90 80 02 f1 0c 02",
       "13 60 53 60 93 60 0c 32 01 3d", "task table init: clear 12 bytes/entry, stride 12")
add_va(0x21139E, "03 f0 7f 03", "db b2 00 bf", "idle task hash mask -> uxtb")
add_va(0x212C4A, "00 f0 7f 03", "c3 b2 00 bf", "get_tcb hash mask -> uxtb")
add_va(0x212C9C, "03 f0 7f 03", "db b2 00 bf", "free hash mask -> uxtb")
add_va(0x212F76, "b4 f5 c0 7f", "b4 f5 40 7f", "task iterator bound 0x180 -> 0x300 words")
add_va(0x2132A8, "02 f0 7f 02", "d2 b2 00 bf", "stats gather hash mask -> uxtb")
add_va(0x2132EE, "00 f0 7f 03", "c3 b2 00 bf", "pid lookup hash mask -> uxtb")
add_va(0x214B56, "00 f0 7f 01", "c1 b2 00 bf", "pid allocator hash mask -> uxtb")

# procfs XIP page 0x442000 (flash offsets, not VA-relative)
add_fo(0x4422C2, "d4 f8 10 11", "d4 f8 10 12", "procfs readdir ops ptr +0x110 -> +0x210")
add_fo(0x442318, "c4 f8 10 51", "c4 f8 10 52", "procfs subdir ops ptr +0x110 -> +0x210")
add_fo(0x442444, "4f f4 8a 70", "4f f4 05 70", "procfs dir alloc 0x114 -> 0x214")
add_fo(0x442470, "c4 f8 10 31", "c4 f8 10 32", "procfs root ops ptr +0x110 -> +0x210")
add_fo(0x442574, "7f 2b", "ff 2b", "procfs PID snapshot limit 0x7f -> 0xff")


def build_pages(image: bytes) -> bytes:
    sectors = sorted({fo & ~0xFFF for fo, _, _, _ in PATCHES})
    out = bytearray()
    for sec in sectors:
        out += struct.pack("<I", sec - APP_BASE)
        out += image[sec:sec + 0x1000]
    return bytes(out)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", default="backup/flash_16mb_final_dump.bin",
                    help="input 16 MiB flash dump")
    ap.add_argument("--output", default="backup/flash_16mb_task256.bin",
                    help="output patched 16 MiB image")
    ap.add_argument("--pages", default="backup/task256_pages.bin",
                    help="output 4 KiB page record file ('' to disable)")
    args = ap.parse_args()

    data = bytearray(Path(args.input).read_bytes())
    if len(data) != FLASH_SIZE:
        raise SystemExit(f"input is {len(data)} bytes, expected 16 MiB")

    for fo, old, new, what in PATCHES:
        cur = bytes(data[fo:fo + len(old)])
        if cur == new:
            print(f"skip (already patched) {fo:08x}  {what}")
            continue
        if cur != old:
            raise SystemExit(f"MISMATCH @{fo:08x} ({what}): found {cur.hex(' ')}, "
                             f"expected {old.hex(' ')}")
        data[fo:fo + len(new)] = new
        print(f"patch {fo:08x}  {what}")

    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(data)
    print(f"wrote {out_path} ({len(data)} bytes) sha256={hashlib.sha256(data).hexdigest()}")

    if args.pages:
        pages = build_pages(bytes(data))
        pages_path = Path(args.pages)
        pages_path.parent.mkdir(parents=True, exist_ok=True)
        pages_path.write_bytes(pages)
        print(f"wrote {pages_path} ({len(pages)} bytes, {len(pages)//4100} pages) "
              f"sha256={hashlib.sha256(pages).hexdigest()}")


if __name__ == "__main__":
    main()
