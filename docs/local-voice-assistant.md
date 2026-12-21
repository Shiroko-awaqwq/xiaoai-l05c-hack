# 本地语音助手：VAD + 离线中文 ASR + 本地 TTS + 音箱播放（纯网络）

在已经刷好补丁 3/4（开机 `telnetd`、禁用 `mico_statpoint` 并封堵 OTA 检查）的 L05C 上，本项目打通了不依赖串口、不依赖小米云端的本地语音交互闭环：

```text
L05C 麦克风 (3ch PCM 16 kHz)
   │  uorb_wifi_recorder → wifi_recorder → TCP 19000
   ▼
PC：3ch 转单声道 ch1/ch2 平均 → 能量 VAD（自适应底噪）
   │  完整语句 → Vosk 离线中文模型（小模型 42 MB）
   ▼
文本 → 唤醒词匹配（“小爱同学 / 你好小爱 / 小爱小爱 / 本地助手”）
   │  去掉唤醒词得到命令
   ▼
本地命令路由（时间/日期/音量/复述/自我介绍）+ 可选 OpenAI 兼容 LLM
   ▼
Windows SAPI 本地语音合成（Huihui 等 zh-CN 声音）→ 16 kHz 单声道 WAV
   ▼
HTTP（PC 起临时 HTTP 服务）→ 音箱内置 curl 下载到 /data/local_wav.wav
   ▼
aivsproxy lplayer 1 → LocalPlayer → 系统媒体播放与音量 → 音箱扬声器
```

## 1. 前置条件

1. 音箱已打补丁 3（`telnetd` 开机启动）和补丁 4（永久释放任务槽、封堵 OTA），见 [patches.md](patches.md)。
2. PC 与音箱在同一局域网，防火墙允许：
   - 入站 TCP 19000（音频流回调，可用 `--tcp-port` 改）；
   - 入站 TCP 18080（HTTP 文件服务，可用 `--http-port` 改；端口被占用时脚本会自动换空闲端口）。
3. Python 依赖：

```bash
pip install -r requirements.txt -r requirements-voice.txt
# 或使用 uv 临时环境：
# uv run --no-project --with vosk python scripts/l05c_voice_assistant.py ...
```

4. 下载 Vosk 离线中文小模型（约 42 MB，解压约 66 MB，仓库不附带）：

```bash
mkdir -p models
curl -L -o models/vosk-model-small-cn-0.22.zip \
  https://alphacephei.com/vosk/models/vosk-model-small-cn-0.22.zip
python -c "import zipfile; zipfile.ZipFile('models/vosk-model-small-cn-0.22.zip').extractall('models')"
# 默认模型路径：models/vosk-model-small-cn-0.22
```

5. TTS 使用 Windows 自带的 `System.Speech`（SAPI）。中文系统通常已安装 `Microsoft Huihui Desktop`（zh-CN）。可用以下 PowerShell 查看自己的声音：

```powershell
Add-Type -AssemblyName System.Speech
(New-Object System.Speech.Synthesis.SpeechSynthesizer).GetInstalledVoices() |
  ForEach-Object { $_.VoiceInfo.Name + ' | ' + $_.VoiceInfo.Culture }
```

## 2. 快速开始

```bash
uv run --no-project --with vosk python scripts/l05c_voice_assistant.py \
  --speaker-ip 192.168.1.50 \
  --pc-ip 192.168.1.100 \
  --wake 本地助手 \
  --volume 10
```

- `--pc-ip` 可省略，脚本会像 `l05c_capture.py` 一样优先选择与音箱同网段的本地 IPv4。
- `--wake 本地助手` 把唤醒词改成不触发小爱云端识别的自定义短语；可重复多次指定。不指定时默认支持：`小爱同学`、`你好小爱`、`小爱小爱`、`本地助手`。
- **注意云端冲突**：`mico_aivs` 仍在运行。如果直接说“小爱同学”，音箱自身会唤醒并联系小米云端，可能出现本地与云端同时应答。想完全由本地接管时，建议使用 `本地助手`、`小爱小爱` 等非默认唤醒词。
- `--volume N` 在启动时通过 `aivsproxy volume N` 设置系统媒体音量（0–100）。不传则保持设备当前音量。夜间测试建议 `--volume 3`～`5`；语音命令“把音量调到 5”“声音小一点”也会调节。
- `--backend mstc` 可切换到 `MSTC_WAVPlay` 播放后端（见下文）。

说“本地助手，现在几点了”“本地助手，今天几号”“本地助手，把音量调到 10”“本地助手，重复一遍你好世界”即可测试基本回路；说完后约 2–4 秒会听到本地合成语音的回复。

## 3. 播放路径（本次新探明的两条）

### 3.1 `aivsproxy lplayer`（默认后端，推荐）

固件内置的 `aivsproxy`（工厂/离线调试代理）提供命令：

```text
aivsproxy volume <0~100>   # 修改系统媒体音量
aivsproxy lplayer 1        # 播放固定文件 /data/local_wav.wav
aivsproxy lplayer 0        # 停止本地播放
```

逆向依据：

- `aivsproxy` 内置 app 入口 VA `0x2C1BEF74`，命令表在 VA `0x2C5AC8E0`，共 11 项；
- `lplayer` 处理函数 VA `0x2C1BED9C`：`atoi(argv[2]) != 0` 时发命令号 `0xA`，否则发 `0xB`；
- `mico_aivs` 的 `doExecute` 分发函数在 `0x2C2532BC`，通过 `tbb` 跳转表（`0x2C2532FE`）查表：命令 `0xA` → `0x2C253388` 调用 `LocalPlayer` 单例（`0x2C255290`），命令 `0xB` → `0x2C253394` 调用停止/清理方法；
- `LocalPlayer`（类名就在字符串 `miai::lp` / `LocalPlayer` 附近）直接使用固定路径 **`/data/local_wav.wav`**（字符串 VA `0x2C5D982E`），底层是 `nx::media::MediaPlayer`（FFmpeg/libavformat 解码，支持常见音频容器），并接入 `AppFocus` 焦点与系统媒体音量。

因此脚本先把 SAPI 生成的 16 kHz 单声道 WAV 通过 HTTP 上传覆盖 `/data/local_wav.wav`，再发 `aivsproxy lplayer 1`，等待音频时长后发 `aivsproxy lplayer 0`。

> 安全说明：该路径走的是固件正常的媒体播放器/焦点管理，不直接操作 `/dev/audio/pcm0c`，不会重蹈 `nxrecorder` 导致 HardFault 的覆辙。

### 3.2 `MSTC_WAVPlay`（备用后端，`--backend mstc`）

工厂测试内置 app `MSTC_WAVPlay <file_path>`（VA `0x2C15E788`）实际是 NxPlayer 的包装：

- 内部依次执行 `device /dev/audio/pcm0p` 与 `playraw <file> 1 16 48000`；
- 因此文件必须是 **48 kHz、单声道、16-bit signed little-endian 原始 PCM（无 WAV 头）**；
- 本项目实测传入 48 kHz 单声道 raw 时，`MSTC_WAVPlay` 会阻塞播放整个文件时长（6.1 秒文件实测 6.26 秒返回）并打印 `MSTC_R_Succ`；
- 脚本的 `mstc` 后端会自动把 16 kHz WAV 线性重采样为 48 kHz raw 再上传；
- 注意：本机遇到过全静音/极短 raw 文件下 NxPlayer 的 `playthread` 不返回的情况（正常语音文件 6.1 秒实测 6.26 秒返回）；脚本已处理超时并清理残留的 `MSTC_WAVPlay`/`playthread` 任务，日常仍建议使用默认的 `lplayer` 后端。

## 4. 上传方式

固件内置 `curl`，脚本在 PC 上为 `--out-dir`（默认 `backup/assistant_out`）启动临时 HTTP 服务，然后通过 telnet 执行：

```text
curl -s -o /data/local_wav.wav http://<PC-IP>:<HTTP-PORT>/last_reply.wav
ls -l /data/local_wav.wav
```

脚本会核对返回的文件大小与本机一致。短句 TTS（16 kHz WAV 约 30–60 KB）下载通常 1–3 秒。

## 5. 命令与调试参数

| 参数 | 说明 |
| --- | --- |
| `--speaker-ip` | 音箱 IP（必填） |
| `--pc-ip` | 音箱回调/下载使用的 PC 局域网 IP（默认自动探测同网段地址） |
| `--tcp-port` / `--http-port` | 音频流端口（默认 19000）/ HTTP 文件端口（默认 18080） |
| `--vosk-model` | Vosk 模型目录（默认 `models/vosk-model-small-cn-0.22`） |
| `--wake` | 唤醒词，可重复；默认四个 |
| `--backend` | `lplayer`（默认）或 `mstc` |
| `--volume` | 启动时设置系统媒体音量 0–100（不传则不修改） |
| `--voice` / `--rate` | SAPI 声音名 / 语速（-10..10） |
| `--threshold` | VAD 能量阈值下限（默认 45；底噪高时可调大，小声说话可调小到 30–40） |
| `--silence-ms` / `--min-speech-ms` / `--max-utterance-s` | 静音收尾时长（650 ms）/ 最短语音（180 ms）/ 最长一句（15 s） |
| `--followup-s` | 只说唤醒词后等待后续命令的秒数（默认 6 s） |
| `--ack` | 只检测到唤醒词时可选播放的应答（如 `--ack 我在`；默认不说话） |
| `--llm-url` / `--llm-model` / `--llm-api-key` | 可选 OpenAI 兼容 `/v1/chat/completions` 接口（例如本机 Ollama、LM Studio、llama.cpp server）；请求失败会回退到简单本地回复 |
| `--run-seconds` | 运行指定秒数后自动停止并清理（0 = 一直运行） |
| `--no-play` | 只做 ASR/回复/TTS 合成，不上传也不播放 |
| `--transcribe-file` | 离线转写一个 16 kHz 单声道 WAV 并退出（用于调试模型/唤醒词） |
| `--text-command` | 跳过麦克风，直接执行一条文本命令并退出；配合 `--no-play` 可完全离线测试回复与 TTS |

示例：

```bash
# 1) 只测试离线识别与唤醒词
uv run --no-project --with vosk python scripts/l05c_voice_assistant.py \
  --speaker-ip 192.168.1.50 --transcribe-file backup/asr_tests/wake_xiaoai.wav

# 2) 不发声测试文本命令 + TTS 合成
uv run --no-project --with vosk python scripts/l05c_voice_assistant.py \
  --speaker-ip 192.168.1.50 --text-command "现在几点了" --no-play

# 3) 不发声测试实时采集链路 8 秒（会启动/停止 wifi_recorder 并清理任务）
uv run --no-project --with vosk python scripts/l05c_voice_assistant.py \
  --speaker-ip 192.168.1.50 --run-seconds 8 --no-play

# 4) 接入本机 Ollama（OpenAI 兼容接口）
uv run --no-project --with vosk python scripts/l05c_voice_assistant.py \
  --speaker-ip 192.168.1.50 --wake 本地助手 --llm-url http://127.0.0.1:11434/v1/chat/completions \
  --llm-model qwen2.5:0.5b
```

生成的中间文件：

- 识别到的语句：`backup/assistant_utterances/utt_*.wav`（`--no-save-utterances` 可关闭）；
- 最近一次回复 TTS：`backup/assistant_out/last_reply.wav`（`mstc` 后端还有 `reply_48k.raw`）；
- 音箱端 `/data/local_wav.wav` 保留最近一次上传的回复 WAV。

## 6. 本地命令路由

无需 LLM 即可离线工作：

- 时间：“现在几点 / 几点了 / 时间” → “现在是晚上十二点三十二分”；
- 日期：“今天几号 / 星期几 / 日期” → “今天是十二月二十二日，星期二”；
- 音量：“把音量调到 30 / 声音小一点 / 声音大一点” → 调用 `aivsproxy volume` 并回复；
- 复述：“重复一遍…… / 复述…… / 学我说……” → 原样回读，用于测试 TTS；
- 自我介绍：“你是谁 / 叫什么 / 什么助手”；
- 停止：“别说了 / 安静 / 停止播放” → 调用 `aivsproxy lplayer 0`；
- 其他内容：若配置了 `--llm-url` 则请求本地大模型，否则回显“我听到你说：……”以确认链路通畅。

## 7. 资源与任务槽

连续抓流时 `wifi_recorder` + `uorb_wifi_recorder` 占用 3 个任务槽。打完补丁 4 后静态占用约 124/128；脚本启动时会检查空闲槽位，若少于 6 个会先停掉统计服务（如果还存在）并停止 `mico_memory_monitor` / `mico_memory_manager` 释放 2 个槽位，保证下载 TTS（`curl`）和播放控制（`aivsproxy`）的内置 app 能正常启动。退出时脚本会停止 `uorb_wifi_recorder` 并按相同 GROUP 清理 `wifi_recorder` 主任务与发送线程。

## 8. 已知限制与注意

- **云端共存**：本方案不修改 `mico_aivs` 行为，小爱自身的唤醒/云端回答仍然存在；请使用自定义唤醒词规避云端抢答，或后续研究在局域网侧静音云端语音服务（不要贸然使用未经确认的 mic 静音命令，可能同时切断 uORB 采集）。
- **Vosk 小模型准确率**：对安静环境近距离说话效果较好；同音字（如“小爱”常识别成“小艾”）脚本已做归一化。识别结果不理想时先试 `--transcribe-file` 检查采集音量/底噪，再调 `--threshold`，并尽量缩短唤醒词后的句子。
- **没有内置本地 LLM**：可用 `--llm-url` 接入任意 OpenAI 兼容服务；模型本身不在本仓库内。
- **TTS 平台**：SAPI 仅 Windows 自带；Linux/macOS 用户可把 `sapi_tts()` 替换为 `espeak-ng`、`piper` 等本地 TTS，并保持输出 16 kHz 单声道 WAV。
- **音量状态**：`aivsproxy volume` 修改的是系统媒体音量；不同固件/重启后是否保持以设备为准，夜间测试请在命令行用 `--volume` 明确指定。
- **不要使用 `nxrecorder` 直接操作 `/dev/audio/pcm0c`**，会导致 HardFault 自动重启；本方案的所有音频输入/输出都走固件已有的 uORB/媒体服务路径。
- **安全提醒**：telnetd 仍是无鉴权 root Shell，只应在可信局域网使用。
