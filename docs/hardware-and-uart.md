# 硬件、拆机与 UART 串口

## 1. 设备与固件识别

本项目验证对象：

| 项目 | 值 |
| --- | --- |
| 型号 | 小米小爱音箱 Play 增强版 **L05C** |
| 主控 | BES2300 / best2001 |
| RTOS | NuttX |
| 固件版本 | `MiAiSoundbox-L05C 1.68.2` |
| 构建信息 | `NuttX version 0.0.0 1.68.2 Nov 24 2025 15:38:36`（设备上 `cat /proc/version`） |
| Flash | 16 MiB SPI flash（`0x1000000` 字节） |
| 启动方式 | 12V 直流供电，冷启动时 BootROM → bootloader → NuttX |
| 配置确认 | NuttX Shell 中 `getprop model` 返回 `L05C` |

固件文件参考哈希（仅用于识别同版本，**仓库不附带固件文件**）：

```text
5aa56ae9abc406ab92b398f14e7b6936a82fb1d43ea61b5f0a46c7a1ff687852  mico_832ff_1.68.2_nuttx.bin        (8,264,836 bytes)
151244cbca957ec733e49a9597a0f64213a9a28ba4ddac83ebda34e00af54105  mico_832ff_1.68.2_nuttx.bin.lzma   (5,124,152 bytes)
be0f2bec1078a171b0ae995333833e0b3c9fc1a6a8bf130572acaf2080ed57aa  flash_16mb.bin                     (16,777,216 bytes, 本项目设备的原始全量备份)
```

> 全量 flash 转储包含设备序列号、DID、KEY、MAC、WiFi 配置等个人/设备凭据，**不要上传到公开网络**。

## 2. 拆机与测试点

- 拆开外壳后可在 PCB 上找到 BES2300 主控与若干测试点。本次实际使用的是标记为 **`TX0`、`RX0`、`TP7`** 的三个点（有人称其为 L05B/L05C 系列常见的调试串口测试点）。
- **接线前务必用万用表确认地线**：不同批次/主板丝印可能不同，TP7 在本次设备上作为地线使用，但不能假定所有批次都一样。找到与 USB-TTL 的 GND 等电位的点再接 GND。
- 串口电平为 **3.3V TTL**。CH340 模块如果有 3.3V/5V 电平选择跳线，请切到 3.3V；**不要把 5V 电平接到主板 TX/RX**。
- 接线方式（交叉）：CH340 的 **RXD** 接主板 **TX0**，CH340 的 **TXD** 接主板 **RX0**，CH340 的 **GND** 接主板地线。主板由自身 12V 电源供电，CH340 不需要向主板供电；两者必须共地。
- 串口参数：**921600 bps，8N1，无流控**。本项目所有脚本默认此波特率。
- 焊接可以使用细导线 + 焊台（或先按住杜邦线验证再焊）；如果只是先做实验，TX0/RX0 测试盘相邻，注意不要连锡。串口只需在首次刷补丁时使用，完成后可拆除。

> 本项目早期实验把 CH340 的串口焊/夹到 TX0、RX0、TP7 上；文档没有附板卡照片，避免误导不同批次。请结合自己板子的丝印与万用表定位。

## 3. CH340 驱动与串口号（Windows）

- 驱动来自 WCH 官方 CH341SER（`CH341SER.EXE` / `CH341SER.INF`），本仓库不分发厂商驱动二进制。
- 安装后设备管理器会出现 `USB-SERIAL CH340 (COMx)`，例如本项目使用 `COM5`。
- 命令行安装可用 `pnputil`（以管理员权限运行 PowerShell）：

```powershell
pnputil.exe /add-driver "C:\path\to\ch341\CH341SER.INF" /install
pnputil.exe /scan-devices
Get-PnpDevice -Class Ports | Select-Object Status,FriendlyName,InstanceId
```

> 也可以用官方安装程序图形界面安装。Linux 下内核通常自带 `ch341` 驱动，设备为 `/dev/ttyUSB0`；脚本的 `port` 参数可以直接传 `/dev/ttyUSB0`。

## 4. 开机串口行为与调试

- 给音箱上电时，BootROM 会通过串口交互。我们的 `xiaoai_dump.py` 等脚本在检测到 BootROM SYNC 后发送同步握手，进入下载模式后加载 programmer。
- 正常运行固件时，NuttX Shell 会输出启动日志并给出提示符 `ap> `（本固件字符串在 VA `0x2C557784`）。未打登录绕过补丁时会出现登录验证流程；打补丁后直接得到 `ap>`。
- `scripts/xiaoai_console.py` 可监听串口启动日志，在检测到 BootROM SYNC 时也可完成 SYNC 握手并发送 `FLASH_BOOT`，然后自动执行 `free`、`df -h`、`ps` 等命令收集信息。
- 串口助手/脚本不要在固件正常运行且未进入 BootROM 时随意发送二进制包；遇到乱码先确认波特率 921600。
- 日志里可能包含二进制或非 UTF-8 字节：在 Windows 控制台打印前设置 `PYTHONIOENCODING=utf-8` 可以避免 GBK 编码异常。

## 5. 常用串口工具

| 工具 | 用途 | 示例 |
| --- | --- | --- |
| `scripts/xiaoai_dump.py` | 只读 dump 16 MiB flash | `python scripts/xiaoai_dump.py COM5 --out backup/flash_16mb.bin` |
| `scripts/xiaoai_console.py` | 捕获开机日志、检测 `ap>` | `python scripts/xiaoai_console.py COM5 --log backup/console_boot.log` |
| `scripts/xiaoai_cmd.py` | 在已运行的 NSH Shell 执行命令 | `python scripts/xiaoai_cmd.py COM5 "ps"` |
| `scripts/xiaoai_try.py` | 发送命令并定时发按键（如 3 秒后 Ctrl-C） | `python scripts/xiaoai_try.py COM5 --after 3:ctrl-c "uorb_wifi_recorder start"` |
| `scripts/xiaoai_patch_login.py` | 写入登录绕过补丁 | 见 [patches.md](patches.md) |
| `scripts/xiaoai_patch_ota_disable.py` | 持久关闭 `mico_ota` | 见 [patches.md](patches.md) |
| `scripts/xiaoai_patch_telnetd.py` | 开机启动 `telnetd` | 见 [patches.md](patches.md) |
| `scripts/xiaoai_patch_hardening.py` | 永久注释 `mico_statpoint` 自启 + 封堵 OTA 手动检查路径 | 见 [patches.md](patches.md) |

> 串口助手脚本依赖 `pyserial`。若用 `uv` 临时运行，需要写 `uv run --no-project --with pyserial python scripts/xxx.py ...`。
