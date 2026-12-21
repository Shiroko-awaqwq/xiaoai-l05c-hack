# 实时音频抓取：内置 `wifi_recorder` + `uorb_wifi_recorder`

## 1. 链路总览

L05C 固件里已经带了完整的录音与网络发送能力，不需要往音箱里安装任何新程序：

```text
麦克风/音频前端
   │  uORB topic: media_pcm16_3ch
   ▼
uorb_wifi_recorder（内置 app）
   │  每次填满 0xC00 = 3072 字节缓冲
   │  512 frames × 3 channels × 2 bytes (s16le @ 16 kHz)
   ▼
wifi_recorder（内置 app，TCP 客户端）
   │  把缓冲拆成 0x5B4 = 1460 字节的块排队发送
   ▼  TCP（音箱主动连接 PC，默认 19000）
PC 监听脚本（l05c_capture.py / l05c_stream_listener.py）
   │  原始字节流 → 分析 → .raw / .stereo.wav / .mono.wav
```

## 2. 固件内置 app 的行为（逆向结果）

### `wifi_recorder`

- 命令格式：`wifi_recorder <pc-ip> <port> [server_count]`。
- 作为 TCP 客户端主动连接 PC 指定端口（`server_count` 可选，支持多个连接/服务端）。
- 启动后会创建发送 pthread（与主任务同一个 GROUP）；主任务和线程会一直运行直到被 `kill -9`。
- 在 telnet/serial 的 NSH 中应使用后台方式启动：`wifi_recorder <pc-ip> <port> &`，它会打印 `wifi_recorder [pid:100]`；拿到主任务 PID 后，清理时要连同同 GROUP 的发送线程一起杀。

### `uorb_wifi_recorder`

- 订阅 uORB topic `media_pcm16_3ch`，持续读取三通道 PCM。
- 每次凑满 `0xC00`（3072 字节 = 512 帧 × 3ch × s16）后发送：
  - **wifi 模式**：调用内部发送函数（约 `0x2C12E76C(channel=0, buf, 0xC00)`），把数据拆成 `0x5B4`（1460）字节的队列块，经 `wifi_recorder` 的 TCP 连接发出；
  - **file 模式**：追加写入 `/data/uorb_3ch_raw.pcm`，写满 1400 个 chunk（4,300,800 字节）后退出（本项目曾用此模式确认空闲时音频流也持续存在）。
- 使用前需要满足：
  - 属性 `uorb_wifi_recorder.unlock=true`（否则可能直接退出/不工作）；
  - 属性 `uorb_wifi_recorder.type wifi`，或者执行子命令 `uorb_wifi_recorder type wifi`；
  - 这些属性是**运行时属性**，重启后丢失，需要在每次抓取前通过 `setprop` 设置。
- 常用命令：
  - `setprop uorb_wifi_recorder.unlock true`
  - `setprop uorb_wifi_recorder.type wifi`
  - `uorb_wifi_recorder type wifi`（设置模式，立即返回）
  - `uorb_wifi_recorder start &`（开始按当前模式工作；前台运行会阻塞 Shell）
  - `uorb_wifi_recorder stop`（停止，内置 app 前景执行）
- 在任务槽紧张时，这些内置 app 命令可能因无法创建任务而失败，见 [no-serial-telnet-and-task-slots.md](no-serial-telnet-and-task-slots.md)。

## 3. 音频格式

| 属性 | 值 |
| --- | --- |
| 采样率 | 16,000 Hz |
| 位深 / 编码 | 16-bit signed little-endian (`s16le`) |
| 通道数 | 3 通道交织（每帧 6 字节） |
| 通道内容 | ch0：参考通道（几乎恒为 0 / ±2，可能用于回声参考）；ch1、ch2：两个麦克风 |
| 双麦相关性 | 实测 ch1/ch2 相关系数约 0.906（出厂校准/延时略有差异） |
| 数据速率 | 96,000 字节/秒（16000 × 6），实测 `rate=96001 B/s` |
| 空闲状态 | 持续出流（不会因为没人说话而停止发数据） |

一次实测的抓取统计（3 秒左右，环境底噪）：

```text
[capture] bytes=305588 frames=50931 duration=3.18s rate=96001B/s
[capture] ch0: rms=0.7 peak=1
[capture] ch1: rms=22.6 peak=117
[capture] ch2: rms=27.6 peak=123
```

抓取文件说明：

- `.raw`：原始 3ch s16le 交织字节流（可用 Audacity/ffmpeg 以 3 声道 16k s16le 导入）。
- `.stereo.wav`：仅 ch1/ch2 组成的双声道 WAV（最接近普通立体声录音）。
- `.mono.wav`：ch1/ch2 平均后的单声道 WAV，适合直接播放或送入 VAD/ASR。

## 4. 一键抓取脚本

### 依赖与网络

- PC 需要能被音箱访问：监听脚本绑定 `0.0.0.0:<tcp-port>`，Windows 防火墙要允许入站 TCP 19000（首次运行可允许 Python 通过防火墙，或手动加规则）。
- PC 与音箱需在可互通的网络（同局域网 / 路由可达）。多网卡或开了 Tailscale/VPN 的机器，脚本会优先选取与音箱同网段的本地 IPv4 作为回调 IP；若自动结果不对，用 `--pc-ip <PC局域网IP>` 显式指定。
- 音箱端只需已启用 telnetd（补丁 3）并且知道 IP；串口不需要。

### 用法

```bash
# 纯 WiFi（默认 transport=telnet）
python scripts/l05c_capture.py --transport telnet \
  --speaker-ip 192.168.1.50 \
  --seconds 10 \
  --out-prefix capture_voice

# 也可显式指定回调 IP 和端口
python scripts/l05c_capture.py --transport telnet --speaker-ip 192.168.1.50 \
  --pc-ip 192.168.1.100 --tcp-port 19000 --seconds 30 --out-prefix capture_voice

# 串口备用控制通道
python scripts/l05c_capture.py --transport serial --port-serial COM5 \
  --speaker-ip 192.168.1.50 --pc-ip 192.168.1.100 --seconds 10 --out-prefix capture_voice
```

脚本流程（`scripts/l05c_capture.py`）：

1. 启动 PC TCP 监听器（默认 10 秒内等待音箱连接）。
2. 通过 telnet 连接 `ap>`，轮询 `ps` 等任务数稳定（`used >= 120` 且连续两次不变，避免开机爬坡期）。
3. 清理残留 `wifi_recorder`/`uorb_wifi_recorder` 主任务与线程；若空闲任务槽 < 5，停止 `mico_statpoint` 组；仍不足则停止 `mico_memory_monitor` 组（打过补丁 4 后 `mico_statpoint` 已不再自启，脚本会自动按需兜底释放其他槽位）。
4. `setprop uorb_wifi_recorder.unlock true`、`setprop uorb_wifi_recorder.type wifi`。
5. 执行 `uorb_wifi_recorder type wifi`，然后后台启动 `wifi_recorder <pc-ip> <tcp-port> &` 和 `uorb_wifi_recorder start &`。
6. 等待音箱 TCP 连入，采集 `--seconds` 秒原始数据。
7. 停止 `uorb_wifi_recorder`，查询 `ps` 找到 `wifi_recorder` 主任务 PID 及其同 GROUP 的发送线程，依次 `kill -9` 清理。
8. 保存 raw / stereo WAV / mono WAV，并打印各通道 RMS、峰值和每秒 ch1/ch2 RMS（用于快速判断有没有说话声/音量是否正常）。

### 独立监听器（调试用）

不需要 telnet 控制时，可以只开监听：

```bash
python scripts/l05c_stream_listener.py --bind 0.0.0.0 --port 19000 --seconds 10 --out live_pcm.raw
```

然后在另一个终端通过 telnet/串口手动启动设备端两个 app（记得先设好 props 和释放槽位）。

## 5. 手动步骤（便于理解/排错）

通过 telnet（先 `python scripts/l05c_telnet.py <ip> -i` 或任意 telnet 客户端）执行：

```text
ap> kill -9 <按 ps 找到的 mico_statpoint 组 PID，如 91 92 90>
ap> setprop uorb_wifi_recorder.unlock true
ap> setprop uorb_wifi_recorder.type wifi
ap> uorb_wifi_recorder type wifi
```

先在 PC 上运行监听器：

```bash
python scripts/l05c_stream_listener.py --port 19000 --seconds 10 --out test.raw
```

再在 telnet 里：

```text
ap> wifi_recorder <PC-IP> 19000 &
wifi_recorder [1234:100]
ap> uorb_wifi_recorder start &
uorb_wifi_recorder [1280:100]
```

采集结束后：

```text
ap> uorb_wifi_recorder stop
ap> ps
ap> kill -9 <wifi_recorder 同 GROUP 线程 PID>
ap> kill -9 <wifi_recorder 主任务 PID>
```

## 6. 已踩过的坑（请勿重复）

| 操作 | 结果 | 说明 |
| --- | --- | --- |
| `nxrecorder` → `device /dev/audio/pcm0c` → `recordraw /data/rec_test.pcm 2 16 16000 4` | `arm_hardfault: Hard Fault escalation`，设备随后看门狗自动重启 | **不要用 `nxrecorder`/`recordraw` 直接操作 `/dev/audio/pcm0c`**，会崩溃；当前固件的音频前端由 mediaserver 等占用，直接录音设备操作非常危险 |
| `mediatool ccreate ...` | 失败，返回 EINVAL (`-22`) | 该工具在本固件上不可用/参数不匹配 |
| `uorb_listener media_pcm16_3ch -n 1` | 2 秒内没有任何消息返回 | 监听器方式不可靠；改用 `uorb_wifi_recorder` 订阅 |
| `uorb_wifi_recorder start` 前台执行 | Shell 阻塞不返回 | 用 `start &` 后台运行，或另开会话停止 |
| 重启后直接抓取 | `uorb_wifi_recorder` 不发送/退出 | `unlock`/`type` 属性是运行时的，重启丢失；脚本每次 `setprop` |
| 开机后立刻操作 | `pthread_create failed: 16` 或 `command not found` | 任务槽满/启动爬坡；等 30–40 秒并回收任务槽（脚本已处理） |
| 仅杀 `wifi_recorder` 主任务 | `ps` 里仍残留 `pt-0x...` 发送线程 | 同 GROUP 的 pthread 要单独 `kill -9`；脚本已按 GROUP 清理 |
| `uorb_wifi_recorder` 未设 `unlock=true` | 启动了但不工作/立即退出 | 必须先 `setprop uorb_wifi_recorder.unlock true` |
| 多网卡 / Tailscale 主机自动选 IP | 回调 IP 选成 VPN 地址，音箱连不回来 | 脚本优先选同网段 IPv4；仍不对就 `--pc-ip` 指定局域网地址 |
| 录音文件里有声音但 RMS 很低 | 大概率是底噪（环境安静/没说话） | 看每秒 RMS：安静时约 20–30，说话时会明显升高；也可直接听 WAV 确认 |

## 7. 本地语音接管闭环（已实现的后续方向）

麦克风音频流（音箱 → PC）打通后，本项目已在其上实现了 `scripts/l05c_voice_assistant.py`，详见 [local-voice-assistant.md](local-voice-assistant.md)：

1. **VAD / 唤醒词**：能量 VAD（自适应底噪）切分语句，Vosk 离线中文模型识别文本后匹配唤醒词（默认 `小爱同学` / `你好小爱` / `小爱小爱` / `本地助手`；建议用非默认唤醒词避免同时触发小爱云端）；
2. **本地 ASR**：Vosk `vosk-model-small-cn-0.22`（约 42 MB，离线 CPU 运行）；
3. **本地命令 / LLM**：内置时间、日期、音量、复述等本地命令；可用 `--llm-url` 接入任意 OpenAI 兼容本地大模型服务（默认不附带模型）；
4. **TTS 播放回音箱**：已打通两条纯网络路径：
   - **`aivsproxy lplayer`（默认）**：Windows SAPI 生成 16 kHz WAV → HTTP + 内置 `curl` 上传到 `/data/local_wav.wav` → `aivsproxy lplayer 1` 由 `mico_aivs` 的 `LocalPlayer` 播放（`lplayer 0` 停止），使用正常媒体焦点/音量，`aivsproxy volume 0~100` 可调音量；
   - **`MSTC_WAVPlay`（备用）**：工厂内置 app 封装 NxPlayer `device /dev/audio/pcm0p` + `playraw <file> 1 16 48000`，要求 48 kHz 单声道 s16le 裸 PCM，`--backend mstc` 会自动转换。
   - 注意：**仍然不要用 `nxrecorder` 直接操作 `/dev/audio/pcm0c`**，会 HardFault；
5. **云端共存**：`mico_aivs`、`miio_client` 仍会运行；本地助手目前通过自定义唤醒词与之共存，如何在局域网侧静音/停用云端语音抢占同时保留本地麦克风流仍值得继续研究；
6. **音频质量**：ch1/ch2 双麦存在轻微延时差与增益差，目前简单平均为单声道；更精细的对齐/降噪/AEC 可继续提升 ASR 准确率。

欢迎有相关经验的贡献者继续完善这一部分。
