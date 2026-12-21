# BES UART 协议、Flash 地址映射与读写/启动流程

> 本文档记录在 L05C 1.68.2（BES2300/best2001，16 MiB flash）上实际验证过的协议细节。协议的基础结构来自上游 `Ralim/bestool` 的 `Notes.md` 与 `fantomgs/bestool-py`，我们在此之上补充了 L05C 特有的地址别名、擦写响应和启动坑。

## 1. 地址模型

- 运行时虚拟地址（VA）与 flash 偏移的换算：

```text
VA = 0x2C000000 + flash_offset
```

例如 flash 偏移 `0x1153CA` 对应运行地址 `0x2C1153CA`。

- 通过 UART programmer 访问 flash 时存在**两个基址别名**：
  - **写入/擦除使用基址 `0x2C000000`**（例如写 flash 偏移 `0x110000` 的块，发地址 `0x2C110000`）。
  - **读取使用基址 `0x28000000`**（例如读同一块，发地址 `0x28110000`）。
  - 实际测试中两个基址有时都能读；为稳妥起见，补丁脚本在写入后分别从 `0x28000000 + offset` 和 `0x2C000000 + offset` 读回整块并逐字节比较。
- 固件魔数 **`1C EC 57 BE`** 位于 flash 偏移 `0x80000`（`xiaoai_dump.py` 通过探测 `base + 0x80000` 处前 4 字节是否为 `1c ec 57 be` 来识别可用的读取基址，失败则回退探测非 0xFF 的基址）。
- 整片 flash 大小 `0x1000000`（16 MiB）。

## 2. UART 帧格式

串口参数：**921600 bps，8N1，无流控**。

每一帧是 BES 自定义二进制包：

```text
BE  <cmd>  <seq>  <len>  <data: len bytes...>  <checksum>
```

- `BE`：固定帧头
- `cmd`：1 字节命令
- `seq`：1 字节序号，按 8 位回绕（`seq = (seq + 1) & 0xFF`；部分上游实现此处有回绕 bug，已在本项目脚本中修正）
- `len`：1 字节数据长度
- `checksum`：1 字节，满足整包所有字节（含 `BE`、`cmd`、`seq`、`len`、`data`、`checksum` 自身）之和的低 8 位为 `0xFF`：

```python
checksum = (0xFF - (sum(pkt_without_checksum) & 0xFF)) & 0xFF
```

例如主机发送 SYNC 请求 `BE 50 00 01 01 EF`：前 5 字节之和 `0xBE+0x50+0x00+0x01+0x01 = 0x110`，低 8 位 `0x10`，`0xFF-0x10 = 0xEF`。

## 3. BootROM 握手（SYNC）

音箱上电时/处于 BootROM 或 bootloader 时，主机反复发送单字节 SYNC 数据 `0x01`：

```text
TX: BE 50 <seq> 01 01 <cs>
```

BootROM 的两阶段回应（不同模式数据字节不同）：

| 阶段 | 典型回复数据 | 含义 |
| --- | --- | --- |
| 阶段 1 | `00 00 01`（cmd 0x50） | BootROM 初始化中，继续发送 SYNC |
| 阶段 2 | `00 02 01`（cmd 0x50） | Bootloader 就绪，可以加载 programmer |
| 已在运行 | data[0] == `0x0F`，随后收到 `0x60` SECTOR_SIZE 包 | programmer 已在运行，跳过加载 |

上游 `Notes.md` 还记录了安全启动变体（data[0] 为 `0x55/0x56/0x57` 等），本机为普通启动模式。脚本 `xiaoai_dump.py` 对未知/安全模式回复只记录日志并继续等待。

## 4. 加载 programmer

`tools/bestool-py/payload/programmer2001.bin`（从上游 bestool-py 获取，**本项目不附带**）是 BES 的上传下载小工具。加载流程：

1. **CODE_INFO（0x53）**：发送 12 字节数据 `<III`：`address`, `size`, `zlib.crc32(code_payload)`。等待回复 cmd `0x53` 且 data[0] == `0x00`（成功）。若 data[0] == `0x0F` 表示 programmer 已在运行。
   - payload 头部若 `entry == 0xBE57EC1C`（带 BES 封装头），按 version 处理：version 0/2 时代码偏移 `0x41C`，version 4 时 `0x61C`，代码末尾 4 字节是加载地址；脚本会检查其与代码头中的地址一致。
2. **CODE（0x54）**：先发送数据 `00 00 00`，紧接着直接写整个 `code_payload` 原始字节。程序回复 cmd `0x54`，成功时 data[0] == `0x20`。
3. **RUN（0x55）**：发送空数据，之后收到 cmd `0x60`（SECTOR_SIZE），数据格式 `<HI`：programmer 版本（如 `0x0103`）与扇区/块大小（本项目观察到 `0x8000`；具体值以设备回复为准）。

## 5. Flash 读取（BULK_READ，cmd 0x03）

发送 `<II`：`address`, `size`，地址使用读取基址 `0x28000000 + offset`。

- 先收到 cmd `0x03` 的应答包，`data[0] == 0x00` 表示 OK；
- 紧接着是原始数据字节流（长度 = 请求的 size）。注意应答包后面紧跟的数据可能和下一个串口读缓冲区粘在一起，`xiaoai_dump.py` 的做法是先检查 `rxbuf` 里已缓存的字节再继续从串口读满 size。
- 脚本以 16 KiB（`0x4000`）为 chunk 读取，每 10 秒左右发一次 SYNC 让 programmer 保持响应，读取出错自动重试最多 4 次。
- 读取前会先发 `FLASH_CMD`（0x65）子命令 `0x11`（读 Flash ID）和 `0x12`（读 UID）做基本连通性确认。

完整 16 MiB 读取在本机大概数分钟量级（脚本会打印 KiB/s 进度）。

## 6. Flash 擦除与写入（0x61 / 0x62）

本项目采用**32 KiB 块级读-改-写**：只擦写包含补丁的最小块 `[offset, offset+0x8000)`，绝不整片擦除。

### 6.1 擦除块（cmd 0x61）

```text
TX data (12 bytes): struct.pack("<II", write_addr, block_size) + bytes([0x00, 0x80, 0x00, 0x00])
   write_addr = 0x2C000000 + offset
   block_size = 0x8000
```

- 等待 cmd `0x61` 回复，`data[0] == 0x00`（erase accepted）。
- 实测原始帧示例（seq `0x05`）：`BE 61 05 0C ...cs`。

### 6.2 写入块（cmd 0x62）

帧数据头 11 字节 + 直接附加 32 KiB 原始块数据（注意：这 32 KiB 不是塞在 `len` 字段里——`len` 只有 11，之后紧跟块字节）：

```text
data (11 bytes): <H len=0x8000> <00 00> <I crc32(block_data)> <chunk=0x00> <00 00>
seq = 0xC1 + chunk_index   （本项目单块只写一次，chunk_index = 0，seq = 0xC1）
```

- 发送后等待 cmd `0x62` 的 ACK。**本机 programmer 返回状态 `0x60`（表示已接受/进度）**，上游 Notes 也记录 `60 00 00` 等；个别实现可能返回 `0x00`。本项目脚本接受 `0x00` 或 `0x60`。
- 数据长度字段在 hex log 中看起来是 `0B`（11），紧接着是 11 字节头，再接着 32768 字节数据。

### 6.3 校验

写入后等待约 0.5 秒，发送 SYNC 重新同步 programmer（`resync_programmer()` 会识别 0x0F + 0x60），然后分别从 `0x28000000 + offset` 和 `0x2C000000 + offset` 读回整个 32 KiB 块，与期望块逐字节比较。不匹配则报错并打印前几个差异位置。

只有**设备当前块内容与本地参考镜像完全一致**（或已经是目标补丁块，幂等）时才继续写；否则脚本会中止，避免覆盖未知状态。

## 7. 启动与退出：容易踩的坑

写入完成、programmer 仍在运行时，有两个系统命令可用（cmd 0x00）：

| 命令 | 帧数据 | 作用 | 本机验证结果 |
| --- | --- | --- | --- |
| SYS REBOOT | `F1`（如 `BE 00 <seq> 01 F1 <cs>`） | 复位 programmer / 回到 BootROM-bootloader 流程 | 之后设备停在 BootROM/bootloader，再发 FLASH_BOOT 不能启动固件 |
| SYS FLASH_BOOT | `F3`（如 `BE 00 <seq> 01 F3 <cs>`） | **让 programmer 直接启动 flash 固件** | ✅ 回复 cmd `0x00` data `00`，随后正常启动固件 |

### 重要经验

- **正确启动方式**：写块/校验完成后，趁 programmer 仍在运行，直接发送 **SYS FLASH_BOOT**（`BE 00 seq 01 F3 cs`）。`xiaoai_patch_telnetd.py`、`xiaoai_patch_hardening.py` 与修复后的 `xiaoai_patch_ota_disable.py --boot-after` 都使用此方法。
- **错误路径**：先发 `SYS REBOOT`（`BE 00 seq 01 F1 cs`）让设备回到 bootloader，再在 bootloader 阶段发送 FLASH_BOOT（`BE 00 seq 01 F3 cs`）在 L05C 1.68.2 上**无法启动**：设备会一直反复输出 BootROM SYNC（`BE 50 <seq> 03 00 00 01 ...`），看起来像卡住。此时不要慌，也不要乱写 flash。
- **救砖/恢复**：重新让脚本握手 SYNC（收到阶段 2 `0x02`）、加载 programmer（若尚未运行）、然后直接发 SYS FLASH_BOOT 即可回到固件；或者干脆给音箱断电再上电冷启动。设备固件本身没有被破坏，只是卡在下载模式。
- 任何时候都优先保留原始 16 MiB 备份，并能通过 BootROM 重新写入任意原始 32 KiB 块。

## 8. 本项目参考镜像哈希

以下哈希基于我们设备原始备份（`be0f2bec...`）逐级打补丁得到，方便你验证脚本行为是否与文档一致（这些是本地参考文件，**不是可下载固件**）：

| 参考镜像 | 修改 | SHA-256 |
| --- | --- | --- |
| `backup/flash_16mb.bin` | 原始 16 MiB | `be0f2bec1078a171b0ae995333833e0b3c9fc1a6a8bf130572acaf2080ed57aa` |
| `backup/flash_16mb_login.bin` | 0x1153CA 登录补丁 | `de839da0cc37ce1b9ec1b1d22972050da15e22ed1d233e23f7bedd410697c7ab` |
| `backup/flash_16mb_login_otaoff.bin` | + 0x66A07A 禁 OTA | `ff2d1885bafaebd7959f324dcc2b0d58c713cd9c19eb972bef1b48003621cbea` |
| `backup/flash_16mb_login_otaoff_telnet.bin` | + 0x66A076 telnetd 行 | `45540c7973b8181c0882f11e5faa737f1fff941c8b99621e907ace31d1904a47` |
| `backup/flash_16mb_login_otaoff_telnet_hardened.bin` | + 0x66A065 注释 statpoint + 0x16B1A8 OTA 检查 no-op | `6d5af7ebfa1f412c4d7c52bf415a7f748a437c9a335b5c986657202d917790e9` |

（`backup/flash_16mb_patched.bin`、`flash_16mb_root_otaoff.bin`、`flash_16mb_root_telnet.bin`、`flash_16mb_final.bin` 是本地研究时使用的旧文件名，内容与上表对应阶段相同。实际设备运行后 `/data` 等动态分区会变化，因此从设备重新 dump 的 16 MiB 文件 SHA-256 可能与上表不同；校验时只需逐字节比较补丁所在的 32 KiB 块，或忽略 `0x8EC000` 之后的动态数据区。）
