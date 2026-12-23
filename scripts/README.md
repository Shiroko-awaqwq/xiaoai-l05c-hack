# 脚本说明

所有脚本默认在仓库根目录运行，产物放在 `backup/`（已 gitignore）或 `--out` 指定的位置。依赖：Python 3.9+、`pyserial`（见根目录 `requirements.txt`）；本地语音助手和混合助手还需要 `vosk`（见 `requirements-voice.txt`）。

> 若使用 `uv` 临时环境：`uv run --no-project --with pyserial python scripts/xxx.py ...`；语音助手 / 混合助手：`uv run --no-project --with vosk python scripts/l05c_voice_assistant.py ...`（或 `l05c_hybrid_assistant.py`）。

## 串口 Flash 工具

### `xiaoai_dump.py` — 只读 dump 16 MiB flash

```bash
python scripts/xiaoai_dump.py COM5 --out backup/flash_16mb.bin
# 可选参数
#   --blob tools/bestool-py/payload/programmer2001.bin  programmer 文件
#   --wait 900            等待 BootROM SYNC 的最长秒数
#   --size 0x1000000      读取大小
#   --chunk 0x4000        单次 BULK_READ 大小
#   --offset 0x... --resume   从已有输出文件续传
```

流程：等待 BootROM SYNC 两阶段握手 → 加载 programmer（若尚未运行）→ 探测读取基址（验证 `0x80000` 处魔数 `1C EC 57 BE`）→ 周期 resync → 分块读取 → 输出 SHA-256。**不发送任何擦除/写入命令**。

### `xiaoai_patch_login.py` — 补丁 1：登录检查绕过

```bash
python scripts/xiaoai_patch_login.py COM5 --backup backup/flash_16mb.bin --reboot-first --boot-after
# 关键参数
#   --backup          原始 16 MiB 备份（默认 backup/flash_16mb.bin）
#   --patched-image   生成的本地参考镜像（默认 backup/flash_16mb_login.bin）
#   --dry-run         只做校验和生成参考镜像，不写设备
#   --reboot-first    先向运行中的串口 Shell 发送 reboot 再等待 BootROM SYNC
#   --boot-after      校验完成后在 programmer 模式发送 SYS FLASH_BOOT 直接启动固件
```

只改写块 `[0x110000, 0x118000)`，补丁位置 `0x1153CA`：`00 f0 bf f8` → `00 20 00 bf`。写入前核对设备原块等于备份，写入后双基址读回验证。

### `xiaoai_patch_ota_disable.py` — 补丁 2：禁用 `mico_ota` 自启动

```bash
python scripts/xiaoai_patch_ota_disable.py COM5 --reboot-first --boot-after
# 关键参数
#   --backup          原始备份（默认 backup/flash_16mb.bin）
#   --base-image      已含登录补丁的参考镜像（默认 backup/flash_16mb_login.bin）
#   --patched-image   输出参考镜像（默认 backup/flash_16mb_login_otaoff.bin）
#   --reboot-first    先重启进入 BootROM
#   --boot-after      校验完成后在 programmer 模式发送 SYS FLASH_BOOT 直接启动固件
#   --dry-run         只校验不写入
```

只改写块 `[0x668000, 0x670000)`，把 rcS 中 `0x66A07A` 的 `m` 改为 `#`，使 `mico_ota &` 成为注释。

### `xiaoai_patch_telnetd.py` — 补丁 3：开机自动 `telnetd`

```bash
python scripts/xiaoai_patch_telnetd.py COM5 --reboot-first
# 关键参数
#   --backup          原始备份（默认 backup/flash_16mb.bin）
#   --current-image   当前设备对应的参考镜像（默认 backup/flash_16mb_login_otaoff.bin）
#   --patched-image   输出参考镜像（默认 backup/flash_16mb_login_otaoff_telnet.bin）
#   --reboot-first    先重启进入 BootROM
#   --dry-run         只校验不写入
```

只改写块 `[0x668000, 0x670000)`，把 15 字节 `    #ico_ota &\n` 替换为等长 `    telnetd & \n`；校验完成自动发 SYS FLASH_BOOT 启动固件。

### `xiaoai_patch_hardening.py` — 补丁 4：永久释放任务槽 + 封堵 OTA 手动路径

```bash
python scripts/xiaoai_patch_hardening.py COM5 --reboot-first
# 关键参数
#   --current-image   当前设备对应的参考镜像（默认 backup/flash_16mb_login_otaoff_telnet.bin）
#   --patched-image   输出参考镜像（默认 backup/flash_16mb_login_otaoff_telnet_hardened.bin）
#   --reboot-first    先重启进入 BootROM
#   --dry-run         只校验不写入
```

同时改写两个 32 KiB 块：
- `[0x668000, 0x670000)`：rcS 中 `0x66A065` 的 `m` → `#`，注释 `    mico_statpoint &\n`，开机后 `mico_statpoint` / `sp_nxreq` / `statpoint` 不再启动，永久省下 3 个任务槽；
- `[0x168000, 0x170000)`：`0x16B1A8`（VA `0x2C16B1A8` `upgrade_proxy_send_check_start`）前 4 字节 `7f b5 00 23` → `00 20 70 47`（`movs r0,#0; bx lr`），让所有 OTA 检查调用直接 no-op。

两个块分别写入并双基址读回校验，完成后自动发 SYS FLASH_BOOT 启动固件。生成的参考镜像 SHA-256：`6d5af7ebfa1f412c4d7c52bf415a7f748a437c9a335b5c986657202d917790e9`。

### `xiaoai_patch_task256.py` — 离线生成 256 任务槽 + procfs 补丁

```bash
python scripts/xiaoai_patch_task256.py \
  --input backup/flash_16mb_final_dump.bin \
  --output backup/flash_16mb_task256.bin \
  --pages backup/task256_pages.bin
```

不连接设备，逐字节核对原始字节后把 NuttX 任务表从 128 项扩到 256 项（`g_pidhash` 搬到 `0x347FF400`，堆末尾缩 4 KiB），同时修复 `procfs` 根目录固定 128 项 PID 数组与调试断言。`--pages` 输出重复的 `[u32 app_off][4096 字节页]` 记录（`app_off = flash_offset - 0x80000`），可用于按 4 KiB 扇区擦写。详见 [../docs/task-slots-and-builtin-apps.md](../docs/task-slots-and-builtin-apps.md)。

### `xiaoai_inject_builtin_app.py` — 离线注入自定义内置 app

```bash
python scripts/xiaoai_inject_builtin_app.py \
  --input backup/flash_16mb_task256.bin \
  --app-bin l05ctool.bin \
  --name l05ctool \
  --output backup/flash_16mb_task256_l05ctool.bin
```

将链接在 `0x2C868100` 的 ARM Thumb 程序写入 flash `0x868100`、名称写到 `0x868000`，并填入内置 app 表（flash `0x5540E8`，16 字节/项）中默认索引 93 的空项。示例源码与 zig 编译命令见 `builtin_app_example/` 和 [../docs/task-slots-and-builtin-apps.md](../docs/task-slots-and-builtin-apps.md)。

### `xiaoai_console.py` — 开机日志监听

```bash
python scripts/xiaoai_console.py COM5 --wait 240 --log backup/console_boot.log
```

监听串口启动日志并检测 `ap>`/`nsh>`/`login:` 提示符；检测到 `ap>` 后自动发送 `free`、`df -h`、`ps` 等命令并记录输出。脚本对 BootROM SYNC 有诊断性握手尝试，但在 L05C 1.68.2 上 bootloader 阶段的 FLASH_BOOT 不能启动固件，正确启动/救砖方式见 [../docs/flash-protocol.md](../docs/flash-protocol.md)。

### `xiaoai_cmd.py` — 串口执行 NSH 命令

```bash
python scripts/xiaoai_cmd.py COM5 "ps"
python scripts/xiaoai_cmd.py COM5 "getprop model" "cat /proc/version"
```

等待 `ap>` 后逐条发送命令并打印（去除 ANSI 颜色/控制序列），同时写入 `--log`。

### `xiaoai_try.py` — 串口执行命令 + 定时按键

```bash
python scripts/xiaoai_try.py COM5 --wait 5 --after 3:ctrl-c "uorb_wifi_recorder start"
```

适合运行会阻塞前台的命令并在指定秒数后发送 `ctrl-c`、`enter` 或 `line:<text>`（例如在另一窗口抓包时定时停止）。

## 网络（无串口）工具

### `l05c_telnet.py` — telnet NSH 客户端 + 任务槽回收

```bash
python scripts/l05c_telnet.py 192.168.1.50 "ps" "getprop model"
python scripts/l05c_telnet.py 192.168.1.50 --reclaim-slots "hello"
python scripts/l05c_telnet.py 192.168.1.50 -i
```

- 连接设备 23 端口，自动去除 telnet IAC 与 `ap>` 提示符噪声。
- `--reclaim-slots`：打印 `used/free`（已打任务槽补丁时为 256 总槽；未打补丁固件实际为 128）；空闲 < 5 时按任务名停止 `mico_statpoint` / `sp_nxreq` / `statpoint` 释放 3 个槽位（打过补丁 4 后它们默认不存在，此逻辑作为未打补丁设备或兜底保留）。
- 可一次传入多条命令，或 `-i` 进入交互模式。

### `l05c_capture.py` — 一键抓取实时 PCM

```bash
python scripts/l05c_capture.py --transport telnet --speaker-ip 192.168.1.50 --seconds 10 --out-prefix capture_voice
python scripts/l05c_capture.py --transport serial --port-serial COM5 --speaker-ip 192.168.1.50 --pc-ip 192.168.1.100 --seconds 10
```

参数：

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `--transport` | `telnet` | `telnet`（纯 WiFi 控制）或 `serial` |
| `--speaker-ip` | 无（telnet 必填） | 音箱 IP；用于 telnet 连接及自动推断回调 IP |
| `--telnet-port` | `23` | telnetd 端口 |
| `--port-serial` | `COM5` | 串口设备（serial 模式） |
| `--pc-ip` | 自动（telnet） | 音箱回调 PC 的地址；telnet 模式优先选取与音箱同网段的本地 IPv4；serial 模式必填 |
| `--listen-bind` | `0.0.0.0` | PC 监听绑定地址 |
| `--tcp-port` | `19000` | 音频 TCP 端口，需放行防火墙 |
| `--seconds` | `10` | 采集秒数 |
| `--out-prefix` | `capture_voice` | 输出前缀，生成 `.raw` / `.stereo.wav` / `.mono.wav` |

自动行为：等任务数稳定 → 清理残留 recorder → 按需回收任务槽 → `setprop unlock/type` → 启动 `wifi_recorder` 与 `uorb_wifi_recorder` → 接收并分析保存 → 停止并清理。

### `l05c_stream_listener.py` — 独立 TCP 监听器

```bash
python scripts/l05c_stream_listener.py --bind 0.0.0.0 --port 19000 --seconds 10 --out live_pcm.raw
```

只负责监听音箱连接、保存原始 3ch PCM、统计字节数/帧数/RMS/峰值；适合调试或自己写控制逻辑时使用。

### `l05c_voice_assistant.py` — 本地语音助手闭环（纯 WiFi / 离线 ASR / 本地 TTS）

```bash
# 首次下载 Vosk 离线中文小模型到 models/vosk-model-small-cn-0.22（约 42 MB）
uv run --no-project --with vosk python scripts/l05c_voice_assistant.py \
  --speaker-ip 192.168.1.50 --wake 本地助手 --volume 5
```

流程：等任务槽稳定 → 释放槽位并启动 `wifi_recorder`/`uorb_wifi_recorder` → 持续接收 3ch PCM → 能量 VAD 断句 → Vosk 离线中文识别 → 唤醒词判断 → 本地命令（时间/日期/音量/复述/自我介绍）或 `--llm-url` 本地 LLM → Windows SAPI 合成 16 kHz WAV → HTTP 上传到 `/data/local_wav.wav` → `aivsproxy lplayer 1` 播放（`--backend mstc` 则转 48 kHz raw 用 `MSTC_WAVPlay`）。

常用调试参数：
```bash
--transcribe-file <16k_mono.wav>      # 只测试 Vosk 识别与唤醒词
--text-command "现在几点了" --no-play # 离线测试回复与 TTS 合成，不发声
--run-seconds 8 --no-play             # 实时采集 8 秒后自动清理退出
--llm-url http://127.0.0.1:11434/v1/chat/completions --llm-model qwen2.5:0.5b
--wake <唤醒词>（可重复） --volume <0-100> --no-save-utterances
```

详细说明见 [../docs/local-voice-assistant.md](../docs/local-voice-assistant.md)。

### `l05c_hybrid_assistant.py` — 混合助手（小米云日常 + 请/AI 模式 DeepSeek + 流式/联网/HA 智能家居/派发 Claude）

```bash
cp config/hybrid_config.example.json config/hybrid_config.json   # 填入 DeepSeek Key、HA Token/实体
uv run --no-project --with vosk python scripts/l05c_hybrid_assistant.py \
  --config config/hybrid_config.json
```

- 日常“小爱同学，现在几点”完全不拦截，继续走原厂小米云；唤醒后以“请”开头、常见智能家居查询/控制句（如“查询一下空调现在多少度”“关闭空调”“打开客厅灯”“把电视音量调到 20”）、问身份/主人（如“我叫什么名字/你是谁”）、说“进入AI模式/退出AI模式”，以及云端返回“不会回答/网络问题/没有发现可以操作的设备/暂不支持该功能”等失败话术时才走本地或 DeepSeek 处理。云端 ASR 把“空调”误听成“酷狗/空掉/空条”等常见同音词时会自动纠正（`[asr-fix]`），再进入本地空调快路径；VAD 灵敏度和 `cloud_failure_patterns` 均可配置。配置 `cloud_asr_primary: true` 后可优先采用小米云端最终 ASR 文本识别命令，本地 Vosk 只作超时兜底。
- DeepSeek 走 SSE 流式返回（`llm.stream`），按句号/问号等分句后依次交给 HA 播放文本，边生成边读；首块可用 `llm.stream_first_chunk_chars` 提前切分；HTTP 客户端默认长连接复用（`llm.reuse_connection`），请求失败自动重试一次，取消/异常时丢弃脏连接。`web.enabled` 打开后，实时/新闻/天气/价格/URL 等问题会按 `web.auto_route` 附带 `web_search`（Bing HTML 直连，失败时网站/代理兜底）和 `fetch_url` 工具，知识类问题不附带联网工具以减少绕路。
- 延迟监控：每条请求生成 `request_id`，用 `time.monotonic()` 记录 `audio_received/vad_started/vad_finished/asr_started/asr_finished/intent_finished/llm_started/first_token_received/first_sentence_ready/tts_started/first_audio_ready/playback_started/playback_finished`；日志输出 `[asr] rid=...`、`[latency] {...}`，每 10 条输出 `[latency-summary]`（P50/P95）并写入 `data/latency_metrics.json`；`--latency-report` 离线查看。VAD 尾静音默认 480ms（`vad_silence_ms`），最短语音 240ms（`vad_min_speech_ms`）。
- 语音打断/停止：播放期间持续轮询云 ASR，检测到新的云唤醒立即本地打断、清空待播分句并取消流式生成，新指令进入 `pending_barge_utterance` 后续处理；说“停一下/别说了/安静/stop”等会停止播放并静默恢复音量。DeepSeek/agent 回答后默认 45 秒（`llm.followup_window_s`）内，带“那/它/为什么/继续”等追问线索的短句会继续走 DeepSeek。
- HA 服务调用后会校验状态变化（`ha_control.verify_timeout_s`，默认 1.2 秒），确认后才回复“已执行”，未确认则回复“已提交…但暂未确认设备状态变化”。
- 派发任务使用唯一 `task_id` 标记隔离当前任务的转录记录，已有待处理任务时拒绝重复派发，超时清理 pending 并忽略迟到记录。
- Home Assistant 智能家居控制：`ha_control`（默认在配置了 `ha.url`/`ha.token` 时启用）让模型调用 `ha_list_entities` 搜索实体状态，再调用 `ha_call_service` 控制允许的设备，如“小爱同学，请把 Shiroko的空调温度调到 26 度”“把电视音量调到 20”或 AI 模式下问“空调现在多少度”。默认只允许 `light/switch/fan/climate/media_player/scene/input_boolean/humidifier`，`lock/alarm_control_panel/camera/script/shell_command` 等危险域默认拒绝；可用 `entity_aliases` 配中文别名、`allowed_entities` 限制白名单。若 `entity_aliases` 把“空调”映射到本地 `climate.*`，简单空调查询/开关/调温/模式切换会走本地快路径直接调用 HA，完全不经过 DeepSeek（`[ha-direct]` 日志）；复杂句和其他设备仍由模型处理。
- 说“小爱同学，请把任务派发给 agent，帮我查一下……”（或“让 agent 帮我……”“把任务转交给 Claude……”）时，脚本通过本机 Claude Code 会话的命名管道把任务消息注入当前 Claude Desktop Code 会话，轮询 JSONL 转录拿到最终回复后分句朗读。Vosk 把 `agent` 识别成“的已经/的一针/俐珍”等也做了兼容。
- 派发桥依赖 Node.js 连接 Windows 命名管道；目标会话需是 `interactive`/`claude-desktop-3p` 且处于 bypass 权限类（否则 Claude Code 会把跨会话消息挂起等待批准）。配置 `agent.session_id` 可固定目标会话，留空则按 `agent.cwd` 或最新活跃 Desktop 会话选择。
- 打断只用**单个 telnet 会话**：`aivsproxy volume 0` + `aivsproxy soundBoxCtl 24 &`（尾部 `&` 让 NSH 约 60 ms 返回，后台“退出小爱”查询约 8 秒，不阻塞采集）。回复通过 Home Assistant 的 `notify.send_message` 调小米音箱“播放文本”TTS。
- 启动时只回收 `mico_memory_monitor` / `mico_ir_agent` 两个小任务组各 2 槽，并每 30 秒复查一次；**切勿 kill `mico_aivs` 组内线程或 `mible*` 等共享服务**，否则可能导致语音服务退出或任务槽耗尽。
- 人格仿 MiGPT `bot/master/room/systemTemplate`，基于 Miyu legacy 设定改写；对话历史写 `data/hybrid_state.json`（gitignore）；原始麦克风先做 80 Hz 高通 + 3.43 kHz 陷波 + 6 倍 Vosk 增益（`audio_preprocess` 可调）；默认 VAD 阈值 60（随空闲底噪自适应；日志打印识别段 rms 平均值/峰值，真人声音较小时可再微调）；另在说话/唤醒监听中每 0.5 秒、空闲每 3 秒轮询音箱 `/tmp/aivs/instruction.log` 的云 ASR 最终文本兜底，避免原始麦克风 Vosk 漏掉较小声的真人命令；云对话 10 秒无新识别/无回答时发本地 `soundBoxCtl 24` 退出卡住的听取状态。
- 调试：`--test-llm "你好"`、`--show-system`、`--fresh-state`、`--volume 0 --no-speak` 静音测试、`--run-seconds N`、`--latency-report`。
- 详细架构、配置字段、Windows 常驻自启与排错见 [../docs/hybrid-assistant.md](../docs/hybrid-assistant.md)。

### `l05c_latency.py` — 语音延迟追踪与 P50/P95 汇总

```bash
python scripts/l05c_hybrid_assistant.py --config config/hybrid_config.json --latency-report
```

提供 `RequestTrace`（阶段打点、`finish()` 计算 `vad_latency_ms` / `asr_latency_ms` / `intent_latency_ms` /
`llm_first_token_ms` / `tts_first_audio_ms` / `first_playback_latency_ms` / `total_reply_ms`）、
`LatencyTracker`（限制最大样本数、按条数输出摘要、原子写 JSON 报告）与 `percentile` / `summarize` 工具函数。
也可在代码中作为独立模块导入，不依赖音箱。

### `l05c_llm_client.py` — OpenAI 兼容 HTTP 长连接 + SSE 客户端

```python
from l05c_llm_client import LLMClient, iter_sse_json
```

用标准库 `http.client` 实现 keep-alive 连接复用、HTTPS CONNECT 代理与 localhost 直连、连接失败重试一次、
流式 SSE（跳过注释/坏行，`[DONE]` 结束）以及取消时丢弃脏连接（`release_stream(resp, reusable=False)`）。
不依赖第三方包。

### 测试与发布文档

- `tests/`：44 个 unittest 用例（状态机、延迟、LLM 客户端、语音流水线、HA/Claude、并发/soak），不需要真实设备或网络凭据。
- 仓库根目录：[CHANGELOG.md](../CHANGELOG.md)、[DEVELOPMENT_STATUS.md](../DEVELOPMENT_STATUS.md)、
  [DEVICE-TEST-MATRIX.md](../DEVICE-TEST-MATRIX.md)、[PROJECT_UPGRADE_REPORT.md](../PROJECT_UPGRADE_REPORT.md)。

## 典型顺序

1. `xiaoai_dump.py` 备份；
2. `xiaoai_patch_login.py` → `xiaoai_patch_ota_disable.py` → `xiaoai_patch_telnetd.py` → `xiaoai_patch_hardening.py`；
3. 拔掉串口，重启音箱等 30–40 秒；
4. `l05c_telnet.py <ip> --reclaim-slots "getprop model"` 验证网络 Shell；
5. `l05c_capture.py --transport telnet --speaker-ip <ip> --seconds 10` 抓取；
6. 下载 Vosk 模型后，`l05c_voice_assistant.py --speaker-ip <ip> --wake 本地助手 --volume 5` 体验本地语音闭环；
7. 复制 `config/hybrid_config.example.json` 并填好凭据后，运行 `l05c_hybrid_assistant.py --config config/hybrid_config.json`，体验保留小米云的混合问答。
