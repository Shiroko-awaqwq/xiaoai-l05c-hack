# 任务槽扩容到 256 与内置 app 注入

本文记录在 L05C 1.68.2 上把 NuttX 任务槽上限从 128 提升到 256、修复 procfs 随之而来的 128 项限制，以及向内置 app 表注入自定义程序（`l05ctool`）的方法。

> 这些修改属于对 NuttX 内核 / 固件页面的二进制补丁，只适用于已验证的 1.68.2 固件。请先保留完整 16 MiB 备份，理解 [flash-protocol.md](flash-protocol.md) 的风险后再操作。

## 1. 任务表从 128 扩到 256

### 1.1 原始布局

- `CONFIG_MAX_TASKS=128`，`g_pidhash` 位于 RAM `0x3400FFEC`，每项 12 字节 `{tcb_ptr, int16 pid, int32 counter}`，共 128 项。
- `PIDHASH(pid)` 在多个函数里用 `pid & 0x7F` 取下标；遍历任务用 128 次循环。
- NuttX 用户堆结束地址是 `0x34800000`。

### 1.2 新布局

- 把任务表搬到 RAM 顶部 `0x347FF400`，共 256 项（256 × 12 = 3072 字节，结束于 `0x347FFC00`）。
- 堆结束地址从 `0x34800000` 缩小到 `0x347FF000`，给新表让出 4 KiB（`free` 显示 `Umem` 总量由 `7207120` 变为 `7203024` 字节）。
- 所有 `pid & 0x7F` 改为 `uxtb`（等价 `pid & 0xFF`），任务表初始化循环改为 256 项、每项清零 12 字节，任务迭代上限改为 256 项。

涉及到的 NuttX 内核页（NuttX RAM 映像 VA = flash 偏移 + `0x17F20C`）：

| flash 偏移 | 原字节 | 新字节 | 说明 |
| --- | --- | --- | --- |
| `0x0B863C` | `00 00 80 34` | `00 f0 7f 34` | 堆末尾 `0x34800000` → `0x347FF000` |
| `0x0922F8` 等 7 处 | `ec ff 00 34` | `00 f4 7f 34` | `g_pidhash` 字面量 `0x3400FFEC` → `0x347FF400` |
| `0x092152` | `4f f6 ff 70` | `40 f2 00 15` | 初始化循环 `movw r5,#0x100` |
| `0x092180` | `01 3d 13 60 90 80 02 f1 0c 02` | `13 60 53 60 93 60 0c 32 01 3d` | 每条目清 `tcb/pid/counter` 12 字节，步长 12 |
| `0x093D6A` 等 | 见脚本 | 见脚本 | 哈希掩码 `and #0x7F` → `uxtb`；迭代上限 `0x180` → `0x300`（单位是 4 字节字，即 256 项） |

7 处 `g_pidhash` 字面量分别在 flash `0x922F8`、`0x93A6C`、`0x93AD0`、`0x93D74`、`0x940D8`、`0x9412C`、`0x95A4C`。完整补丁列表和原始字节断言见 [`scripts/xiaoai_patch_task256.py`](../scripts/xiaoai_patch_task256.py)。

### 1.3 procfs 的隐藏 128 项限制

任务表扩到 256 后，创建任务本身已经可以超过 128；但 `ps` / `ls /proc` 会把 `/proc` 根目录的 PID 收集到一个固定结构里：

- `procfs` 根目录 `opendir` 在 XIP 代码 flash `0x442424` 处分配 `0x114` 字节的目录私有结构；
- 它调用 `nxsched_foreach` 遍历任务，回调位于 flash `0x442564`，把任务 PID 写入结构偏移 `0x0E` 开始的 `int16_t` 数组；
- 回调在写入前检查 `count <= 0x7F`，超过就触发 debug assert，设备重启——这正是“第 129 个任务后运行 `ps` 就挂”的根因；
- 结构末尾 `+0x110` 存放 procfs operations 指针，与 PID 数组相邻。

修复（同属 flash 页 `0x442000`）：

| flash 偏移 | 原字节 | 新字节 | 说明 |
| --- | --- | --- | --- |
| `0x442444` | `4f f4 8a 70` | `4f f4 05 70` | 分配大小 `0x114` → `0x214` |
| `0x442470` | `c4 f8 10 31` | `c4 f8 10 32` | root dir 存 ops 指针 `+0x110` → `+0x210` |
| `0x442318` | `c4 f8 10 51` | `c4 f8 10 52` | 子目录存 ops 指针 `+0x110` → `+0x210` |
| `0x4422C2` | `d4 f8 10 11` | `d4 f8 10 12` | 读取 ops 指针 `+0x110` → `+0x210` |
| `0x442574` | `7f 2b` | `ff 2b` | PID 快照上限 `cmp r3,#0x7f` → `#0xff` |

这样 PID 数组可容纳 256 项（`0x0E + 512 = 0x20E`），ops 指针在 `0x210`，总分配 `0x214` 字节。

### 1.4 离线生成补丁镜像

```bash
python scripts/xiaoai_patch_task256.py \
  --input backup/flash_16mb_final_dump.bin \
  --output backup/flash_16mb_task256.bin \
  --pages backup/task256_pages.bin
```

- `--input` 需要是已经包含登录/OTA/telnetd/hardening 补丁的 16 MiB 备份；脚本逐字节核对每处原始字节。
- 输出的 `--pages` 是运行时按 4 KiB 扇区擦写用的记录文件：重复的 `[u32 app_off][4096 字节页]`，其中 `app_off = flash_offset - 0x80000`（即 `/dev/app` 偏移）。本次涉及的页为 flash `0x92000`、`0x93000`、`0x94000`、`0x95000`、`0xB8000`、`0x442000`（`/dev/app` 偏移 `0x12000`、`0x13000`、`0x14000`、`0x15000`、`0x38000`、`0x3C2000`）。
- 本机实际是通过 telnet Shell 运行临时 loader，在运行时解锁 SPI NOR 状态寄存器 SR1 后按 4 KiB 扇区执行 `ERASE`/`WRITE` 写入这些页的；离线脚本只负责生成镜像与页记录，不会自动写设备。

> SPI NOR 写保护提示：本机每次启动后 SR1 会回到 `0x38`，此时对部分扇区的擦写会“返回成功但不持久化”。需要先用固件自带的 SPI 接口在关中断状态下写 `SR1=0`，再回读确认。仅通过 UART programmer 整体烧写 32 KiB 块则不受该运行时保护影响。

### 1.5 验证结果

重启进入新内核后：

- `free`：`Umem` 总量从 `7207120` 变为 `7203024` 字节（减少 4 KiB 给 256 项任务表）。
- `ps` / `ls /proc` 正常；修改前 129 个任务时 procfs 断言重启，修改后 **同时 224 个任务**下 `ps` 与 `ls /proc` 均返回 224 条记录（包含 PID ≥ 128、最大 PID 380）。
- **8 个并发 telnet 会话**（131 个任务）下各会话均可正常收发命令，关闭会话后任务槽回收、任务数回落。
- 内置 app `l05ctool`、`mico_aivs`、`mico_alarm` 等原有服务正常，系统未再因超过 128 任务重启。

限制与注意：

- 256 是任务表硬上限；接近 256 时 heap 也只剩约 2～3 MB。
- PID 分配器的冲突重试次数（`0x214B3C` 处 `movs r3,#0x80`）和 CPU 统计归一化循环（`0x2132C6` 处 `movs r4,#0x80`）仍按 128 项实现：任务数很多时极端情况下 PID 分配可能重试 128 次后失败，高槽位的 CPU 百分比统计可能略偏高；224 任务实测稳定。
- 该补丁只改任务表/堆/procfs 数据布局，不改任何小米业务逻辑；恢复原状需要写回上述 6 个 flash 页。

## 2. 向内置 app 表注入自定义程序

### 2.1 内置 app 表结构

- 内置 app 表项基址 VA `0x2C5540E8`（flash `0x5540E8`），项大小 16 字节：
  `{ name_ptr (u32 VA), priority (u32), stacksize (u32), main (u32 Thumb 入口) }`。
- 表项数量在 VA `0x2C5540E4`（flash `0x5540E4`），1.68.2 上为 `94`（`0x5E`，索引 `0..93`）。其中索引 93（flash `0x5546B8`）原本是全 0 空项，可用于注入；不改动计数即可被 `builtin_isavail` 搜索到。
- 注入程序名称字符串放在 flash `0x868000`，代码放在 `0x868100`（该区域属于 app 分区末尾全 `0xFF` 的空白页 `0x862000..0x8DF000`）。

### 2.2 注入 `l05ctool`

示例源码在 [`scripts/builtin_app_example/l05ctool.c`](../scripts/builtin_app_example/l05ctool.c)，链接脚本 [`link.ld`](../scripts/builtin_app_example/link.ld) 把它放在 `0x2C868100`。用 zig 交叉编译（仓库不提交编译好的二进制）：

```bash
zig cc -target thumb-freestanding-eabi -mcpu=baseline -mfloat-abi=soft \
  -Os -ffreestanding -fno-builtin -fno-stack-protector \
  -fno-unwind-tables -fno-asynchronous-unwind-tables -nostdlib -fno-pic \
  -Wl,-T,scripts/builtin_app_example/link.ld -Wl,-e,l05c_main \
  scripts/builtin_app_example/l05ctool.c -o l05ctool.elf
zig objcopy -O binary l05ctool.elf l05ctool.bin
```

运行离线注入脚本（在上一节的 `flash_16mb_task256.bin` 基础上）：

```bash
python scripts/xiaoai_inject_builtin_app.py \
  --input backup/flash_16mb_task256.bin \
  --app-bin l05ctool.bin \
  --name l05ctool \
  --output backup/flash_16mb_task256_l05ctool.bin
```

脚本会写入：

- flash `0x868000`：`6c 30 35 63 74 6f 6f 6c 00`（`"l05ctool\0"`）
- flash `0x868100`：`l05ctool.bin` 原始机器码（入口需在偏移 0）
- flash `0x5546B8` 的表项（16 字节）：

```text
00 80 86 2c  64 00 00 00  00 10 00 00  01 81 86 0c
name_ptr     priority     stacksize    main (0x0C868101，Thumb 位)
```

重启后通过 telnet Shell 执行 `l05ctool`：

```text
l05ctool
L05C native app: hello from injected code!
```

> 注意：自定义内置 app 仍需要空闲任务槽来 spawn；打完 256 槽补丁后可用任务槽明显更充裕。不要在 app 里使用静态可写数组（如果把代码映射在只读 flash 上会触发 fault），需要缓冲时使用栈内存。修改内置 app 表属于固件级操作，请先在备份镜像上确认偏移与空项内容完全一致。
