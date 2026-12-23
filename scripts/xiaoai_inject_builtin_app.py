#!/usr/bin/env python3
"""Offline injector: add a custom built-in app to an L05C 16 MiB flash image.

The NuttX built-in app table lives in flash page 0x554000 (VA 0x2C5540E8,
16-byte entries {name_ptr, priority, stacksize, main}, entry count at
0x5540E4).  On firmware 1.68.2 the count is 94 (0x5E) and entry 93 is a
zero-filled slot, which this script can fill with a custom app.

We place the app's name string at flash 0x868000 and its ARM Thumb code at
0x868100 (linked at VA 0x2C868100; main pointer 0x0C868101 uses the 0x0C flash
alias with the Thumb bit).  That area is part of the free 0xFF tail of the app
partition (0x862000..0x8DF000).

Example app source and linker script are in scripts/builtin_app_example/.
Build the raw binary yourself (the repo does not ship compiled app blobs):

    zig cc -target thumb-freestanding-eabi -mcpu=baseline -mfloat-abi=soft \
        -Os -ffreestanding -fno-builtin -fno-stack-protector \
        -fno-unwind-tables -fno-asynchronous-unwind-tables -nostdlib -fno-pic \
        -Wl,-T,scripts/builtin_app_example/link.ld -Wl,-e,l05c_main \
        scripts/builtin_app_example/l05ctool.c -o l05ctool.elf
    zig objcopy -O binary l05ctool.elf l05ctool.bin

The injector is offline; it does not write to the device.
"""
import argparse
import hashlib
import struct
from pathlib import Path

FLASH_SIZE = 0x1000000
NAME_OFF = 0x868000
NAME_SLOT = 0x100
CODE_OFF = 0x868100
CODE_LIMIT = 0x8E0000  # end of app partition
TABLE_COUNT_OFF = 0x5540E4
TABLE_BASE_OFF = 0x5540E8
ENTRY_SIZE = 16
NAME_VA = 0x2C868000
PRIORITY = 100
STACKSIZE = 0x1000


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", default="backup/flash_16mb_task256.bin",
                    help="input 16 MiB flash image")
    ap.add_argument("--app-bin", required=True,
                    help="raw binary linked at 0x2C868100 (entry at offset 0)")
    ap.add_argument("--name", default="l05ctool", help="command name in the built-in table")
    ap.add_argument("--table-index", type=int, default=93,
                    help="free table slot to fill (default 93 for 1.68.2)")
    ap.add_argument("--output", default="backup/flash_16mb_task256_l05ctool.bin",
                    help="output patched 16 MiB image")
    args = ap.parse_args()

    data = bytearray(Path(args.input).read_bytes())
    if len(data) != FLASH_SIZE:
        raise SystemExit(f"input is {len(data)} bytes, expected 16 MiB")

    app = Path(args.app_bin).read_bytes()
    if not app:
        raise SystemExit("app binary is empty")
    name = args.name.encode()
    if len(name) + 1 > NAME_SLOT:
        raise SystemExit("name too long (max 255 bytes)")
    if CODE_OFF + len(app) > CODE_LIMIT:
        raise SystemExit("app binary does not fit in the free app-partition tail")

    count = struct.unpack_from("<I", data, TABLE_COUNT_OFF)[0]
    if not (0 <= args.table_index < count):
        raise SystemExit(f"table index {args.table_index} out of range (count={count})")
    entry_off = TABLE_BASE_OFF + args.table_index * ENTRY_SIZE
    if any(data[entry_off:entry_off + ENTRY_SIZE]):
        raise SystemExit(f"table entry {args.table_index} at 0x{entry_off:x} is not empty")

    name_area = data[NAME_OFF:NAME_OFF + NAME_SLOT]
    code_area = data[CODE_OFF:CODE_OFF + len(app)]
    if any(b != 0xFF for b in name_area) or any(b != 0xFF for b in code_area):
        raise SystemExit("target app area is not all 0xFF; refusing to overwrite")

    data[NAME_OFF:NAME_OFF + len(name) + 1] = name + b"\x00"
    data[CODE_OFF:CODE_OFF + len(app)] = app
    main_ptr = 0x0C000000 + CODE_OFF + 1  # flash alias 0x0C + Thumb bit
    struct.pack_into("<IIII", data, entry_off, NAME_VA, PRIORITY, STACKSIZE, main_ptr)

    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(data)
    print(f"injected '{args.name}' into table slot {args.table_index} "
          f"(entry @{entry_off:x}, code @{CODE_OFF:x} len={len(app)})")
    print(f"wrote {out_path} ({len(data)} bytes) sha256={hashlib.sha256(data).hexdigest()}")


if __name__ == "__main__":
    main()
