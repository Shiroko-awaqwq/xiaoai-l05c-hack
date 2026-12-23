# 小爱音箱 Play 增强版 L05C 研究工具集（BES2300 / NuttX 1.68.2）

> 在 **小爱音箱 Play 增强版 L05C** 上：持久化免登录 root Shell、持久关闭自动更新（含手动升级路径封堵）、永久释放任务槽、通过 WiFi telnet 无串口控制，利用固件自带的 `wifi_recorder` + `uorb_wifi_recorder` 把三通道麦克风 PCM 实时流式传输到局域网 PC，并在 PC 侧实现离线 VAD / 中文 ASR / 本地 TTS 与回音箱播放的本地语音助手闭环。
>
> 所有研究均在**自己拥有的设备**上完成，目标是探索本地语音接管 / 本地 AI 语音交互的可行性，摆脱对云端语音链路的依赖。这里公开的是**工具、偏移地址、协议分析与踩坑经验**，不包含任何小米固件、完整 flash 转储或第三方受版权保护的二进制。

**English TL;DR** — Research toolkit for the Xiaomi Xiaoai Speaker Play Enhanced (L05C, BES2300/best2001, NuttX 1.68.2, 16 MiB SPI flash). It documents and scripts: UART flash dump/patch, a persistent login bypass, disabling the `mico_ota` autostart and neutering `upgrade_proxy_send_check_start` (covering the manual voice-confirmed upgrade path too), auto-starting the stock `telnetd` for cable-free root shell over LAN, commenting out `mico_statpoint` to free 3 of the 128 task slots permanently (plus scripts to reclaim slots at runtime if needed), patching the NuttX scheduler and procfs to raise the task-slot limit from 128 to 256, injecting a custom built-in app into the firmware app table, streaming live 3-channel 16 kHz PCM from the stock `wifi_recorder` / `uorb_wifi_recorder` apps to a PC, and a PC-side offline local voice assistant loop (energy VAD + Vosk Chinese ASR + wake word + local TTS + LAN upload/playback through the stock `aivsproxy lplayer` media path or `MSTC_WAVPlay`). The hybrid assistant keeps Xiaomi cloud for daily Q&A while routing “请”/AI-mode questions to DeepSeek with SSE streaming, web/HA tools, per-request latency tracing (P50/P95), playback barge-in/stop, continuous follow-up context, verified HA state changes and isolated Claude Code task dispatch. Firmware, speech models and third-party payload blobs are **not** redistributed.

---

## ⚠️ 风险与适用范围（先读）

- **仅适用于已验证的固件版本**：`MiAiSoundbox-L05C 1.68.2`（`NuttX version 0.0.0 1.68.2 Nov 24 2025 15:38:36`，16 MiB flash）。其他版本 / 型号（L05B、L05C 其他固件等）字节布局几乎肯定不同，**不要照搬写 flash**。脚本在写入前会检查原始字节是否与已知备份匹配，不匹配会中止。
- **刷机有变砖风险**。请先完整备份 16 MiB flash 并离线保存；只做最小范围的 32 KiB 块级修改；每一步都从读回数据校验。出问题可用 BootROM + programmer 重新写回备份块（见 [docs/troubleshooting.md](docs/troubleshooting.md)）。
- **`telnetd` 是无密码的 root Shell**，只监听在设备局域网 IP 的 23 端口。任何能连到该端口的人都能拿到 root 控制权。**不要做端口映射到公网**，建议放在隔离的 IoT VLAN / 防火墙后，不用时恢复原始 rcS 补丁。
- 本文档中的地址、函数名、行为来自对当前固件的静态/动态分析；不同批次可能不同，**请以你自己设备的备份与读数验证为准**。
- 本项目仅用于学习、研究与互操作探索；请遵守当地法律法规与设备使用条款。

---

## 已实现的功能

| 功能 | 状态 | 说明 |
| --- | --- | --- |
| CH340 UART 读取 16 MiB flash | ✅ | [scripts/xiaoai_dump.py](scripts/xiaoai_dump.py) |
| 持久绕过 NSH 登录检查 | ✅ | 修改 flash `0x1153CA` 处 4 字节，重启后串口直接 `ap>` |
| 持久禁用 `mico_ota` 自动更新守护进程 | ✅ | 修改 rcS 单个字节，重启后 `ps` 中无 `mico_ota` |
| 封堵 OTA 残余手动路径 | ✅ | 把 `upgrade_proxy_send_check_start` 入口改为直接 `return 0`，覆盖 `mico_aivs` 语音确认路径 |
| 开机自动启动 `telnetd`，无串口 root Shell | ✅ | 用同样长度 15 字节替换 rcS 中 `mico_ota` 行 |
| 永久释放任务槽，解决 telnet 下内置程序无法运行 | ✅ | 注释 rcS 的 `mico_statpoint &` 自启永久省 3 槽；运行时脚本仍可按需回收槽位兜底 |
| 任务槽扩容到 256（含 procfs 修复） | ✅ | 重排 `g_pidhash` 到 `0x347FF400` 并把堆末尾缩小 4 KiB，所有掩码/遍历/初始化改 256 项；修复 procfs `/proc` 根目录固定 128 项 PID 缓存和 assert，224 任务/8 并发 telnet 会话实测正常 |
| 向固件内置 app 表注入自定义程序 | ✅ | 在空表项注入 `l05ctool`，名称在 flash `0x868000`、代码在 `0x868100`，`help`/NSH 可执行；[scripts/xiaoai_inject_builtin_app.py](scripts/xiaoai_inject_builtin_app.py) |
| 纯 WiFi 实时抓取三通道麦克风 PCM | ✅ | `wifi_recorder` + `uorb_wifi_recorder` → TCP → PC，16 kHz / s16le / 3ch |
| 本地语音助手闭环（VAD / 离线 ASR / TTS / 音箱播放） | ✅ | `scripts/l05c_voice_assistant.py`：Vosk 中文离线模型 + 唤醒词 + SAPI TTS + `aivsproxy lplayer` / `MSTC_WAVPlay` 回放 |
| 混合助手：保留小米云日常问答 + “请”/AI 模式走 DeepSeek | ✅ | `scripts/l05c_hybrid_assistant.py`：本地流式 ASR 前缀触发、单会话 `volume 0` + `soundBoxCtl 24 &` 本地打断、云端失败兜底、HA 播放文本 TTS、MiGPT 风格人格；支持 DeepSeek 流式分句朗读、`web_search`/`fetch_url` 联网工具，以及说“把任务派发给 agent”把语音任务注入本机 Claude Desktop Code 会话并读回结果 |
| 低延迟与可观测性 | ✅ | v0.2.0：`scripts/l05c_latency.py` 为每条请求生成 `request_id`，用 `time.monotonic()` 记录 VAD/ASR/意图/LLM 首字/TTS 首音/播放等阶段，输出单行 `[latency]` JSON、每 10 条 P50/P95 `[latency-summary]`，报告写入 `data/latency_metrics.json`，`--latency-report` 离线查看；VAD 尾静音 650→480ms；流式首块 16 字提前切分；LLM 长连接复用与失败重试；`scripts/l05c_llm_client.py` 取消时丢弃脏连接 |
| 连续对话、语音打断与停止 | ✅ | 播放中持续轮询云 ASR，新唤醒立即停止播放/清空队列/取消生成并排队处理新指令；支持“小爱同学，停一下/别说了/安静/stop”；回答后 45 秒内“那它呢/为什么/再详细”等追问自动继续 DeepSeek，保留上下文 |
| 语音控制 Home Assistant 智能家居 | ✅ | 混合助手新增 `ha_list_entities` / `ha_call_service` 工具：说“查询一下空调现在多少度”“关闭空调”“把电视音量调到 20”，DeepSeek 先搜索实体再调用 HA REST API；默认只允许灯/开关/风扇/空调/电视/场景等安全域，锁/警报/脚本等默认拒绝。简单空调查询/开关/调温/切模式支持本地快路径，配置“空调”别名后直接调用 HA，不经过模型；v0.2.0 起服务调用后按 `verify_timeout_s` 校验状态，确认后才说“已执行” |
| 联网/知识问题按需路由 | ✅ | 实时、新闻、天气、价格、网址等问题才附带 `web_search`/`fetch_url` 工具，纯知识/闲聊问题不附带（HA 工具仍可用），减少多余工具轮次 |
| 测试与发布工程化 | ✅ | `tests/` 44 个 unittest（状态机、延迟、LLM 客户端、语音流水线、HA/Claude、并发/soak），`compileall` 静态检查；公开 Release 提供不含凭据的源码 ZIP |
| 本地大语言模型 | 🚧 | 不内置模型；助手支持 `--llm-url` 接入任意 OpenAI 兼容本地服务（Ollama / LM Studio / llama.cpp）；混合助手默认接入 DeepSeek 兼容接口 |

> 备注：补丁 2 关闭了 `mico_ota` 的 rcS 自启动，但 `mico_aivs` 在语音确认升级提示（`upgrade_now.opus`）后还有一条手动升级调用路径。补丁 4 把两条路径共同调用的 `upgrade_proxy_send_check_start`（VA `0x2C16B1A8`）入口改为直接返回 0，已将该残余路径一并封堵。详见 [docs/patches.md](docs/patches.md#4-持久释放任务槽并封堵手动-ota-残余路径)。

---

## 目录结构

```text
xiaoai-l05c-hack/
├── README.md
├── LICENSE
├── requirements.txt
├── requirements-voice.txt              # 语音助手额外依赖（vosk）
├── config/
│   └── hybrid_config.example.json      # 混合助手配置示例（不含凭据）
├── docs/
│   ├── hardware-and-uart.md           # 硬件、拆机焊接、串口与开机行为
│   ├── flash-protocol.md              # BES UART 协议、地址映射、读写/启动坑
│   ├── patches.md                     # 登录绕过 / 禁 OTA / telnetd / 任务槽与 OTA 彻底封堵四个持久补丁
│   ├── no-serial-telnet-and-task-slots.md  # 无串口控制与 128 任务槽根因分析
│   ├── task-slots-and-builtin-apps.md # 任务槽扩到 256、procfs 修复与内置 app 注入
│   ├── audio-capture.md               # 内置录音程序、PCM 格式與抓取流程
│   ├── local-voice-assistant.md       # 本地语音助手：VAD/Vosk ASR/TTS/回放与调试
│   ├── hybrid-assistant.md            # 混合助手：小米云日常 + DeepSeek + 流式/联网/延迟/打断/HA/派发 Claude
│   ├── troubleshooting.md             # 常见故障排查与救砖
│   └── references.md                  # 上游项目与致谢
├── tests/                             # 44 个 unittest 自动化测试（不依赖音箱/网络凭据）
├── CHANGELOG.md                       # 版本变更记录（v0.2.0）
├── DEVELOPMENT_STATUS.md              # 开发状态、已实现/待真机复测清单
├── DEVICE-TEST-MATRIX.md              # 自动化/模拟/真机验证矩阵
├── PROJECT_UPGRADE_REPORT.md          # v0.2.0 升级报告与验收清单
└── scripts/
    ├── README.md
    ├── xiaoai_dump.py                 # 只读 dump 16 MiB flash
    ├── xiaoai_patch_login.py          # 补丁 1：登录检查绕过
    ├── xiaoai_patch_ota_disable.py    # 补丁 2：禁用 mico_ota 自启动
    ├── xiaoai_patch_telnetd.py        # 补丁 3：开机自动 telnetd
    ├── xiaoai_patch_hardening.py      # 补丁 4：永久禁用 mico_statpoint + 封堵 OTA 手动路径
    ├── xiaoai_patch_task256.py        # 离线生成 256 任务槽 + procfs 补丁镜像/4 KiB 页记录
    ├── xiaoai_inject_builtin_app.py   # 离线向内置 app 表注入自定义程序
    ├── builtin_app_example/           # 示例内置 app（l05ctool）源码与链接脚本
    ├── xiaoai_console.py              # 监听开机日志 / 检测 ap> 提示符
    ├── xiaoai_cmd.py                  # 串口执行 NSH 命令
    ├── xiaoai_try.py                  # 串口执行命令并支持定时按键（Ctrl-C 等）
    ├── l05c_telnet.py                 # telnet NSH 客户端 + 任务槽回收
    ├── l05c_capture.py                # 一键抓取三通道 PCM 并导出 WAV
    ├── l05c_stream_listener.py        # 独立 TCP 监听器（调试用）
    ├── l05c_voice_assistant.py        # 本地语音助手：VAD + Vosk ASR + SAPI TTS + 回放
    ├── l05c_latency.py                # 延迟阶段追踪、P50/P95 汇总与报告读写
    ├── l05c_llm_client.py             # OpenAI 兼容长连接 + SSE + 代理客户端
    └── l05c_hybrid_assistant.py       # 混合助手：小米云 + DeepSeek + 流式/联网/HA/派发 Claude
```

> `tools/bestool-py/` 和 `models/` 不随本仓库分发。`programmer2001.bin` 请从上游 bestool-py 获取；Vosk 模型请按 [docs/local-voice-assistant.md](docs/local-voice-assistant.md) 自行下载解压到 `models/`。

---

## 快速开始

### 0. 准备

- Windows / Linux / macOS + Python 3.9+（本项目在 Windows 11 + Python 3.14 下验证）
- 安装依赖：`pip install -r requirements.txt`（主要是 `pyserial`）
- CH340 USB-TTL（3.3V TTL，921600 8N1，无流控），接 L05C 测试点 `TX0` / `RX0` / `TP7` 中的信号与地线（务必用万用表确认地线；CH340 与主板共地；不要向主板 IO 灌 5V）
- 克隆上游 payload 工具（仅用于取得 programmer 二进制）：

```bash
mkdir -p tools
git clone https://github.com/fantomgs/bestool-py tools/bestool-py
# 默认使用的 payload 路径：
# tools/bestool-py/payload/programmer2001.bin
```

- 工作目录建议在仓库根目录执行命令，产物默认写入 `backup/`（已被 `.gitignore` 忽略）。

### 1. 完整备份 flash（只读）

先给音箱断电，运行命令等待 BootROM SYNC，再给音箱上电（12V）：

```bash
python scripts/xiaoai_dump.py COM5 --out backup/flash_16mb.bin
# 可选：指定等待秒数 / 从偏移续传
python scripts/xiaoai_dump.py COM5 --out backup/flash_16mb.bin --wait 900
```

校验 SHA-256 并另存一份离线备份。本项目使用的原始 1.68.2 备份哈希：

```text
be0f2bec1078a171b0ae995333833e0b3c9fc1a6a8bf130572acaf2080ed57aa  flash_16mb.bin
```

> 固件文件 `mico_832ff_1.68.2_nuttx.bin`（NuttX 部分，8,264,836 字节）SHA-256：`5aa56ae9abc406ab92b398f14e7b6936a82fb1d43ea61b5f0a46c7a1ff687852`。完整 16 MiB flash 含设备序列号/DID/KEY 等个人凭据，**不要公开上传**。

### 2. 打补丁（按顺序，每步都会先读设备原块比对再写 32 KiB 并读回校验）

脚本默认会等待 BootROM SYNC / 自动加载 programmer。设备当前运行着 NuttX 时，可加 `--reboot-first`，脚本会通过串口发送 `reboot` 并等待 BootROM SYNC（需要串口已登录且能收发）。

```bash
# 补丁 1：登录检查绕过（块 0x110000，偏移 0x1153CA）
python scripts/xiaoai_patch_login.py COM5 --reboot-first --boot-after

# 补丁 2：关闭 mico_ota 自启动（块 0x668000，偏移 0x66A07A: 'm' -> '#'）
#   --boot-after 会在 programmer 仍运行时发送 SYS FLASH_BOOT 让设备直接启动
python scripts/xiaoai_patch_ota_disable.py COM5 --reboot-first --boot-after

# 补丁 3：同一 rcS 行改为 "    telnetd & \n"，开机自动启动 telnetd
python scripts/xiaoai_patch_telnetd.py COM5 --reboot-first

# 补丁 4（加固）：注释 "    mico_statpoint &\n" 永久释放 3 个任务槽；
#   并把 upgrade_proxy_send_check_start 入口改为直接 return 0，封堵手动升级残余路径
python scripts/xiaoai_patch_hardening.py COM5 --reboot-first
```

> 每个补丁脚本都会生成本地参考镜像（`backup/flash_16mb_login.bin`、`backup/flash_16mb_login_otaoff.bin`、`backup/flash_16mb_login_otaoff_telnet.bin`、`backup/flash_16mb_login_otaoff_telnet_hardened.bin`），后续补丁默认以前一个镜像为基准。参考镜像哈希见 [docs/patches.md](docs/patches.md)。

> **启动注意**：写入校验完成后，本机验证有效的方法是**在 programmer 仍在运行时发送 `SYS FLASH_BOOT`（`BE 00 seq 01 F3 cs`）**；先发 `SYS REBOOT` 再在 bootloader 里发 FLASH_BOOT 在该固件上**不会启动**。补丁 3/4 脚本自动执行；补丁 1/2 可给设备断电重启或加 `--boot-after`。详见 [docs/flash-protocol.md](docs/flash-protocol.md#启动与退出容易踩的坑)。

### 3. 无串口使用：连接 telnetd root Shell

补丁 3/4 生效并重启后，等待约 12 秒 telnet 端口就会回来，但系统服务仍在陆续启动，**建议等 30–40 秒**让任务数稳定后再操作内置程序。

```bash
# 查看任务槽与基本信息（--reclaim-slots 会在槽位紧张时停止非关键统计任务）
python scripts/l05c_telnet.py <音箱IP> --reclaim-slots "ps" "getprop model"

# 交互式 shell（部分 NSH 内建命令可直接跑；内置 app 需要空闲任务槽）
python scripts/l05c_telnet.py <音箱IP> -i
```

此时串口线可以拔掉。日常控制只依赖局域网和 telnetd。

### 4. 纯 WiFi 抓取实时麦克风 PCM

1. PC 防火墙放行入站 TCP 19000（或你自定义的 `--tcp-port`），否则音箱 `wifi_recorder` 连不回来。
2. 运行：

```bash
python scripts/l05c_capture.py --transport telnet --speaker-ip <音箱IP> --seconds 10 --out-prefix capture_voice
```

脚本会：
- 连接 telnetd，等任务数稳定，自动清理残留 recorder；若未打补丁 4 或槽位仍紧张，按需停止 `mico_statpoint` 组并在必要时兜底停止 `mico_memory_monitor` 组释放任务槽；
- 设置运行时属性 `uorb_wifi_recorder.unlock=true`、`uorb_wifi_recorder.type wifi`；
- 在 PC 监听 TCP 端口，启动音箱上的 `wifi_recorder <pc-ip> <port> &` 与 `uorb_wifi_recorder start &`；
- 自动推断回调 IP（多网卡/VPN 环境优先选与音箱同网段的本地 IPv4，也可用 `--pc-ip` 显式指定）；
- 截取后停止 `uorb_wifi_recorder`，并 kill 掉 `wifi_recorder` 及其发送线程；
- 输出 `<prefix>.raw`（3ch s16le 16 kHz 交织）、`<prefix>.stereo.wav`（ch1/ch2 双麦）、`<prefix>.mono.wav`（双麦平均）以及 RMS/峰值统计。

串口备用方式：

```bash
python scripts/l05c_capture.py --transport serial --port-serial COM5 --speaker-ip <音箱IP> --pc-ip <PC在局域网IP> --seconds 10
```

格式、抓取流程与坑详见 [docs/audio-capture.md](docs/audio-capture.md)。

### 5. 本地语音助手（离线 VAD / ASR / TTS / 回音箱播放）

在实时抓流的基础上，`scripts/l05c_voice_assistant.py` 实现了纯局域网的本地语音交互闭环：连续采集 → 能量 VAD 断句 → Vosk 离线中文 ASR → 唤醒词与本地命令路由（或可选本地 LLM）→ Windows SAPI 本地 TTS → HTTP 上传到音箱 → 通过 `aivsproxy lplayer`（默认）或 `MSTC_WAVPlay` 回放。

```bash
# 下载离线中文模型（仅首次，约 42 MB）
mkdir -p models
curl -L -o models/vosk-model-small-cn-0.22.zip \
  https://alphacephei.com/vosk/models/vosk-model-small-cn-0.22.zip
python -c "import zipfile; zipfile.ZipFile('models/vosk-model-small-cn-0.22.zip').extractall('models')"

# 运行助手（建议用非默认唤醒词避免触发小爱云端；夜间可 --volume 5 小音量）
uv run --no-project --with vosk python scripts/l05c_voice_assistant.py \
  --speaker-ip <音箱IP> --wake 本地助手 --volume 5
```

支持时间/日期/音量/复述/自我介绍等离线命令，也支持 `--llm-url` 接入本机 OpenAI 兼容大模型服务。完整说明、播放链路逆向细节与调试参数见 [docs/local-voice-assistant.md](docs/local-voice-assistant.md)。

### 6. 混合助手（保留小米云 + DeepSeek + 智能家居 + 延迟监控）

在已打补丁 3/4 的音箱上，常开 PC 运行 `scripts/l05c_hybrid_assistant.py`：日常问题继续交给原厂小米云；“请……”、AI 模式、常见智能家居指令和身份问题走本地/DeepSeek；说“把任务派发给 agent”可把任务交给本机 Claude Code 会话并读回结果。

```bash
cp config/hybrid_config.example.json config/hybrid_config.json
# 编辑 config/hybrid_config.json：speaker_ip / pc_ip / vosk_model / DeepSeek Key / HA Token 等（不要提交）
uv run --no-project --with vosk python scripts/l05c_hybrid_assistant.py \
  --config config/hybrid_config.json
```

常用语音示例：

- “小爱同学，请帮我介绍一下你自己” / “小爱同学，进入AI模式”
- “小爱同学，查询一下空调现在多少度” / “小爱同学，关闭空调”
- 助手朗读时说“小爱同学，停一下”停止播放；回答后 45 秒内说“那它呢 / 为什么 / 再详细一点”继续追问
- “小爱同学，请把任务派发给 agent，帮我查一下明天上海的天气”

延迟监控与测试：

```bash
python scripts/l05c_hybrid_assistant.py --config config/hybrid_config.json --latency-report
python -m compileall -q scripts tests
python -m unittest discover -s tests -q
```

完整配置、延迟阶段说明、打断/连续对话/HA 校验/派发隔离与故障排查见 [docs/hybrid-assistant.md](docs/hybrid-assistant.md)；版本变更见 [CHANGELOG.md](CHANGELOG.md)。

---

## 核心发现与踩坑速览

1. **地址模型**：运行时 VA = `0x2C000000 + flash 偏移`；读写时 programmer 暴露两个别名基址（本项目读用 `0x28000000`，写用 `0x2C000000`），写入/读回需要从两个基址分别核对。固件魔数 `1C EC 57 BE` 位于偏移 `0x80000`。
2. **BES UART 包**：`BE <cmd> <seq> <len> <data...> <checksum>`，`checksum = (0xFF - sum(pkt) & 0xFF) & 0xFF`。BootROM 两阶段 SYNC：`0x00` → `0x02`；programmer 加载走 CODE_INFO `0x53` / CODE `0x54` / RUN `0x55`，之后返回 SECTOR_SIZE `0x60`。
3. **启动坑**：在 programmer 运行时直接发 `SYS FLASH_BOOT`（`00 01 F3`）即可启动固件；`SYS REBOOT`（`00 01 F1`）回到 BootROM/bootloader 后再发 FLASH_BOOT 在本机不工作，设备会停在 BootROM SYNC。救砖：重新握手、加载 programmer、再发 SYS FLASH_BOOT。
4. **登录绕过**：`nsh_session`（VA `0x2C1153B4`）在 flash `0x1153CA` 的 `bl #0x2c11554c`（`00 f0 bf f8`）改为 `movs r0,#0; nop`（`00 20 00 bf`），跳过登录检查。串口提示符为 `ap> `（字符串在 `0x2C557784`）。重启持久生效。
5. **禁用自动更新（双保险）**：romfs 中 `/etc/init.d/rcS` 位于 flash `0x669D68` 起，正常分支末尾有一行 `    mico_ota &\n`（起始 `0x66A076`，'m' 在 `0x66A07A`）。把 'm' 改为 '#' 变成注释即可阻止 `mico_ota` 守护进程启动。其主函数位于 VA `0x2C16B340`，每 60 秒检查一次，在本地时间 02:45–03:15 窗口满足条件时调用 `upgrade_proxy_send_check_start` 触发云端检查。另外 `mico_aivs` 在用户语音确认升级提示（`upgrade_now.opus`）后也会调用 `upgrade_proxy_send_check_start`（VA `0x2C16B1A8`，flash `0x16B1A8`）；补丁 4 把该函数入口前 4 字节 `7f b5 00 23` 改为 `00 20 70 47`（`movs r0,#0; bx lr`），使所有调用方都直接拿到“无升级”返回值，连手动确认路径一起封堵。
6. **telnetd**：rcS 的工厂测试分支原本就启动 `telnetd &`，正常分支没有。把禁 OTA 后的 `    #ico_ota &\n`（同样 15 字节）替换为 `    telnetd & \n`，就得到开机自启、无需串口的 NSH `ap>` Shell。**无鉴权，务必仅限内网。**
7. **telnet 下内置程序“command not found” / `pthread_create failed: 16` 的真相**：NuttX 只配置了 **128 个任务槽（`CONFIG_MAX_TASKS=128`）**，系统常驻线程与小米服务占了约 124 个；telnetd 自身（daemon / io / session）+ 残留任务会把表填满。表满时 `pthread_create` 扫描 128 项 TCB 表（RAM `0x3400FFEC`，项长 12 字节）失败并返回 `EBUSY=16`；NSH 内置 app 启动失败后回退到 shell 命令表，于是显示 `command not found`。**用 shell 内建命令 `kill -9` 停掉 `mico_statpoint` / `sp_nxreq` / `statpoint` 三个非关键任务即可释放 3 个槽位**，内置 app 立即恢复正常。补丁 4 又把 rcS 中 `    mico_statpoint &\n`（起始 `0x66A061`，'m' 在 `0x66A065`）的 'm' 改成 '#'，这三个任务开机就不再启动，3 个槽位永久可用，无需每次重启后再 kill。
8. **重启时序**：重启后约 12 秒 telnet 可连，但服务仍在创建线程；过早操作可能在启动过程中槽位瞬间被填满而失败，等约 40 秒（脚本会自动等任务数稳定）即可。
9. **录音属性不持久**：`uorb_wifi_recorder.unlock=true` 与 `uorb_wifi_recorder.type wifi` 是运行时属性，重启丢失；每次抓取前需 `setprop`（脚本已自动处理）。
10. **音频格式**：16 kHz、16-bit signed little-endian、3 通道交织；ch0 是几乎恒为 0 的参考通道，ch1/ch2 为双麦（相关系数约 0.906）；速率稳定 96,000 字节/秒；空闲时也持续出流。
11. **不要用 `nxrecorder` 操作 `/dev/audio/pcm0c`**：实测 `nxrecorder` → `device /dev/audio/pcm0c` → `recordraw /data/rec_test.pcm 2 16 16000 4` 触发 `arm_hardfault: Hard Fault escalation`，随后设备自动重启。`mediatool ccreate` 也返回 EINVAL(-22)。请使用内置 `wifi_recorder` + `uorb_wifi_recorder` 路线。
12. **Windows 控制台小坑**：启动日志含非 UTF-8 字节，直接打印可能因 GBK 编码报错；设置 `PYTHONIOENCODING=utf-8`。使用 `uv` 临时环境时 pyserial 要显式 `--with pyserial`。
13. **本地回放路径 `aivsproxy lplayer`**：`aivsproxy volume 0~100` 可调系统媒体音量；`aivsproxy lplayer 1` 触发 `mico_aivs` 的 `LocalPlayer` 播放固定文件 `/data/local_wav.wav`，`aivsproxy lplayer 0` 停止（命令号 `0xA`/`0xB` 由 `0x2C2532FE` 的 `tbb` 跳转表分发）。配合 HTTP + 内置 `curl` 可实现纯网络上传并播放 WAV。
14. **备用回放 `MSTC_WAVPlay <file>`**：工厂测试内置 app，内部调用 NxPlayer 的 `playraw <file> 1 16 48000`，要求 48 kHz 单声道 s16le 裸 PCM；实测会按音频时长阻塞并成功播放。`nxplayer` 的 `device /dev/audio/pcm0p` 路径可用，但不要用 `nxrecorder` 直接碰 `pcm0c`。

---

## 文档索引

- [docs/hardware-and-uart.md](docs/hardware-and-uart.md)：设备识别、拆机与串口接线、驱动、开机日志。
- [docs/flash-protocol.md](docs/flash-protocol.md)：BES UART 协议细节、地址映射、读取/擦除/写入/校验、启动与救砖。
- [docs/patches.md](docs/patches.md)：四个持久补丁（登录绕过、禁 `mico_ota`、telnetd、永久释放任务槽并封堵 OTA 手动路径）的逆向依据、原始字节、rcS 全文、参考哈希与 OTA 机制。
- [docs/no-serial-telnet-and-task-slots.md](docs/no-serial-telnet-and-task-slots.md)：无串口控制、128 任务槽的完整排查过程（含用 `mb` 读运行中 RAM 反汇编的方法）。
- [docs/task-slots-and-builtin-apps.md](docs/task-slots-and-builtin-apps.md)：任务槽 128→256 的 NuttX 调度器/procfs 补丁、离线页生成与自定义内置 app 注入。
- [docs/audio-capture.md](docs/audio-capture.md)：uORB 音频链路、内置 app 行为、PCM 参数、脚本用法。
- [docs/local-voice-assistant.md](docs/local-voice-assistant.md)：本地语音助手（VAD / Vosk 离线 ASR / SAPI TTS / 上传与回放）、唤醒词、LLM 接入与调试。
- [docs/hybrid-assistant.md](docs/hybrid-assistant.md)：混合助手的行为、架构、延迟监控、打断/连续对话/HA 校验、配置字段与排错。
- [PROJECT_UPGRADE_REPORT.md](PROJECT_UPGRADE_REPORT.md)：v0.2.0 升级报告（原状态、修改、性能对照、测试结果、Release 信息、真机验收清单）。
- [DEVELOPMENT_STATUS.md](DEVELOPMENT_STATUS.md) / [DEVICE-TEST-MATRIX.md](DEVICE-TEST-MATRIX.md) / [CHANGELOG.md](CHANGELOG.md)：开发状态、验证矩阵与版本记录。
- [docs/troubleshooting.md](docs/troubleshooting.md)：常见报错与处理办法、救砖流程。
- [docs/references.md](docs/references.md)：上游项目、协议来源与致谢。
- [scripts/README.md](scripts/README.md)：每个脚本的参数与示例。

---

## 上游与致谢

本工作建立在以下开源研究之上，特此致谢：

- [fantomgs/bestool-py](https://github.com/fantomgs/bestool-py)（MIT；BES2300 UART 协议 Python 实现与 `programmer2001.bin` payload 来源）
- [Ralim/bestool](https://github.com/Ralim/bestool)（Windows 版工具与协议记录，`Notes.md` 是理解 0x53/0x54/0x55/0x61/0x62 的起点）
- [duhow/xiaoai-patch](https://github.com/duhow/xiaoai-patch) 及 [issue #19](https://github.com/duhow/xiaoai-patch/issues/19)（小爱音箱 L05B 等型号的逆向与补丁思路）
- [idootop/mi-gpt](https://github.com/idootop/mi-gpt) 与 [Open-XiaoAI](https://github.com/idootop/open-xiaoai)（本地语音接管的思路启发；本项目调研时这些一键方案未覆盖 L05C，因此走上了自研探索路线）

再次强调：**本仓库不包含小米固件、完整 flash 转储、`programmer2001.bin` 或 CH340 厂商驱动**。`programmer` payload 版权归 BES，请从上游 bestool-py 仓库获取并遵循其说明。

---

## 贡献与开源精神

欢迎提交 Issue / PR 补充：

- 其他固件版本 / 批次下这些偏移的差异与适配；
- 更准的本地 ASR / 唤醒词方案，以及本地 LLM（Ollama / llama.cpp）与更自然的对话编排；
- 在局域网侧屏蔽小爱云端语音抢占（同时保留本地麦克风流）的安全方法；
- 更安全的远程控制方式（例如在 telnetd 前加认证、或用自定义内置进程替代无鉴权 telnetd）；
- 更优雅的任务槽管理（例如在 256 槽扩容的基础上继续精简常驻服务、优化 allocator 重试和 CPU 统计循环）。

请勿提交包含个人设备凭据（序列号、DID、KEY、MAC、WiFi 密码、公网域名/IP）的日志或转储。

## License

[MIT](LICENSE)
