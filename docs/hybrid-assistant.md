# 混合语音助手：保留小米云日常问答 + 前缀“请”/AI 模式走 DeepSeek

在已打补丁 3/4（开机 `telnetd`、封堵 OTA、永久省 3 个任务槽）的 L05C 上，
`scripts/l05c_hybrid_assistant.py` 在常开 PC 上运行，把**日常问答继续交给原厂小米云**，
只在需要时切到 DeepSeek，并且用纯本地底层控制完成打断和回放，避免 MiGPT 那种
`MiNA.pause()` / `player_stop` 云端打断带来的延迟和割裂感。

## 1. 行为

| 说法 | 行为 |
| --- | --- |
| “小爱同学，现在几点” / “讲个笑话” | 完全不拦截，原厂小米云正常识别、回答 |
| “小爱同学，请帮我介绍一下你自己” | 单次 DeepSeek 回答，不进入持续模式；上下文保存 |
| “小爱同学，进入AI模式” | 之后每次“小爱同学 + 内容”都由 DeepSeek 回答，直到退出 |
| “小爱同学，退出AI模式” | 退出 AI 模式，恢复日常小米云问答 |
| 小米云回答不出来 | 监听 `/tmp/aivs/event.log` 里新出现的 TTS 文本，命中失败话术时把同一问题交给 DeepSeek 再回答 |

- 单次“请”和 AI 模式共用同一份对话历史（`data/hybrid_state.json`），重启后可恢复。
- 人格仿照 MiGPT 的 `bot / master / room / systemTemplate` 配置风格，在线 Miyu（未有/米悠）
  legacy 人设改写：名字 Miyu / 米悠，主人 Shiroko，略毒舌但靠谱，不用 emoji、不角色扮演。
- 可用 `--show-system` 查看渲染后的人格提示词，`--test-llm "你好"` 单独测模型。

## 2. 架构

```text
L05C 麦克风 3ch PCM → wifi_recorder / uorb_wifi_recorder → TCP 19000 → PC
  → 3ch 转单声道（ch1/ch2 平均）→ 能量 VAD（默认阈值 120）→ 流式 Vosk 中文 ASR
  → 识别到“小爱同学请…” / “进入AI模式” / AI 模式内的唤醒词时：
      ① 同一 telnet 会话立即执行 aivsproxy volume 0（静音）
      ② 同一会话执行 aivsproxy soundBoxCtl 24 &（后台“退出小爱”，约 60ms 返回）
  → 整句 Vosk 结果 → DeepSeek chat/completions（模型 deepseek-flash）
  → 恢复媒体音量到配置值（默认 5）
  → Home Assistant notify.send_message 调小米音箱“播放文本”实体
```

### 为什么用 `soundBoxCtl 24 &`

- `aivsproxy soundBoxCtl 24` 是本地“退出小爱”查询：telnet 会话本身要等约 8 秒才返回提示符，
  但云端对话暂停/退出立即生效，日志中可见 `playCtrl.cmd=Pause`、`mibrain_tts` abandon。
- NSH 支持行尾 `&` 后台执行；`aivsproxy soundBoxCtl 24 &` 约 0.06 秒就把 `ap>` 提示符还给
  主会话，所以声音采集循环不会被阻塞，同一会话还能马上恢复音量、读日志。
- **不要为打断另开 telnet 会话**。音箱 `MAX_TASKS=128`，稳态语音服务启动后仅剩约 6–8 个空闲槽；
  每个 telnet 会话/后台 app 都占槽位，多开几个就可能把任务表打满，导致新 telnet 会话拿不到 shell，
  甚至 `telnetd` 退出（只能断电重启）。
- 启动时脚本只回收两个确定安全的小任务组：`mico_memory_monitor`（含 manager 线程，2 槽）与
  `mico_ir_agent`（含 `ir_work`，2 槽），并在主循环每 30 秒复查/补回收一次。
  **不要 kill `mico_aivs` 组里的任何线程（如 `TrackHelper`）**：NuttX 下会连带整个语音服务进程组退出，
  云端语音和 TTS 都会失效，只能重启音箱。`mico_aivs`、`Mds*`、`dcm*`、`mible*` 等都不属于可回收目标。

### 为什么用 HA “播放文本”

小米账号绑定的音箱在 Home Assistant 的 Xiaomi Home 集成里存在 `notify` 动作实体
（如 `notify.xiaomi_cn_..._play_text_a_5_3`，友好名“智能音箱 播放文本”）。
`notify/send_message` 的 `message` 会被集成按 YAML 解析，所以脚本把文本先
`json.dumps(..., ensure_ascii=False)` 包成带引号的字符串，中文和标点不会被误解析。
相比 `aivsproxy lplayer` 上传 WAV，这条路径直接用音箱自带 TTS，无需 HTTP 服务，也没有临时文件。

## 3. 配置

复制示例并填入自己的凭据（**配置文件含 DeepSeek API Key 和 HA Token，不要提交到 git**）：

```bash
mkdir -p config
cp config/hybrid_config.example.json config/hybrid_config.json
```

关键字段：

- `speaker_ip` / `pc_ip` / `audio_port`：音箱 IP、PC 局域网 IP、音频流回调端口（默认 19000）。
- `volume`：正常对话/合成 reply 时恢复的媒体音量（夜测可临时 `--volume 0`）。
- `vosk_model`：Vosk 小中文模型目录（见 [local-voice-assistant.md](local-voice-assistant.md)）。
- `vad_threshold`：VAD 能量下限，默认 `120`。实测音箱麦克风空闲底噪 RMS 中位数约 24、99 分位约 64，
  语音语句 RMS 多在数百以上；太小（旧默认 45）会被环境噪声频繁触发。
- `llm`：DeepSeek OpenAI 兼容接口，`base_url` 为 `https://api.deepseek.com`，
  `model` 为 `deepseek-flash`，`thinking` 为 `disabled`；`api_key` 填 DeepSeek 平台 Key。
- `ha`：Home Assistant 地址、长期访问令牌（在 HA 个人资料页创建）、`notify_entity`（播放文本实体，
  可在 HA 开发者工具里按“播放文本”搜索对应 `notify.*` 实体）。
- `bot` / `master` / `room` / `system_template`：仿 MiGPT 的人格模板，支持
  `{{botName}} {{botProfile}} {{masterName}} {{masterProfile}} {{roomName}} {{roomIntroduction}} {{time}} {{shortTermMemory}} {{longTermMemory}}`。
- `cloud_failure_patterns`：云端回答不可用时 `event.log` 中 TTS 文本的正则列表；命中后走 DeepSeek 兜底。
- `interrupt`：`soundbox_exit_index` 默认 24（“退出小爱”），一般不用改。
- `state_file` / `log_file`：对话历史与运行日志路径，相对配置所在项目根目录解析。

## 4. 运行

```bash
# 依赖仅 vosk；模型路径在配置里
uv run --no-project --with vosk python scripts/l05c_hybrid_assistant.py \
  --config config/hybrid_config.json
```

常用调试参数：

```bash
--test-llm "你好"         # 只测试 DeepSeek 人格回复
--show-system             # 打印渲染后的系统提示词
--fresh-state             # 忽略已保存的 ai_mode / 历史
--volume 0                # 静音测试（结束时请恢复配置音量 5）
--no-speak                # 不调用 HA TTS，仅走识别/模型路径
--run-seconds 12          # 运行固定秒数后自动清理退出
```

启动时会加载 Vosk（PC 上约 5–7 秒）、检查/回收任务槽、拉起 `wifi_recorder` 和
`uorb_wifi_recorder`、等待音箱回连 TCP 19000，并把媒体音量设为配置值。退出时停止录音、
恢复音量并清理 `wifi_recorder` 残留任务。

### 常驻与开机自启（Windows 常开 PC）

在项目根目录写一个循环包装脚本 `scripts/run_hybrid_service.ps1`（示例，路径按实际情况替换）：

```powershell
$root = Split-Path -Parent $PSScriptRoot   # 若脚本放在 <项目>/scripts/ 下
$uv = (Get-Command uv).Source
$logDir = Join-Path $root 'logs'
New-Item -ItemType Directory -Force -Path $logDir | Out-Null
Set-Location $root
$env:PYTHONUTF8 = '1'
while ($true) {
  & $uv run --no-project --with vosk python `
      (Join-Path $root 'repo-public\scripts\l05c_hybrid_assistant.py') `
      --config (Join-Path $root 'config\hybrid_config.json') *>> `
      (Join-Path $logDir 'hybrid_service_console.log')
  Start-Sleep -Seconds 5
}
```

在当前用户 `shell:startup` 放一个快捷方式：
`powershell.exe -NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File "<路径>\scripts\run_hybrid_service.ps1"`。
无需管理员权限，登录即自动常驻；异常退出 5 秒后自动重启。

## 5. 静音端到端测试

不发声验证时用 `--volume 0`，并把测试音频直接喂进 `assistant.audio_q`（同时把
`assistant.stream.queue` 换成丢弃队列，避免真实环境噪声混入），检查：

1. `小爱同学请帮我介绍一下你自己`：出现 `[trigger:partial] please` → `[llm] ... reply=...` → `[ha-tts] sent`，最终 `[interrupt] media volume restored -> 0`。
2. `小爱同学进入为爱模式`：`[mode] entered AI mode`；`小爱同学现在几点` 仍走 `[llm-route] kind=ai_query`。
3. `小爱同学退出为爱模式`：`[mode] exited AI mode`。
4. 云端失败兜底：`trigger_cloud_fallback(...)` 或真实日志轮询命中失败 TTS 文本后同样调用 DeepSeek 与 HA TTS。
5. 结束日志应有 `[cleanup] wifi_recorder cleaned; leftover=0`，状态文件中历史按先后串联。

本机实测（2026-12-22）上述 4 段静音端到端测试全部通过，任务槽从空闲 5 平稳回落到 8，
清理后无 `wifi_recorder` 残留；随后恢复音量 5 并启动常驻服务。

## 6. 排错

- **telnet 连上但无提示符 / 音箱任务槽满**：不要继续开新会话；停止 PC 端助手，
  断电重启音箱恢复 `telnetd`。启动助手时它会自动回收内存监控和红外任务各 2 槽。
- **误杀语音服务**：不要 kill `mico_aivs` 组内线程；如已发生，`ps` 里会看不到 `mico_aivs/Mds*/dcm*`，
  音箱只能重启恢复。
- **打断没生效**：`aivsproxy soundBoxCtl 24` 前台执行会阻塞 ~8 秒；务必带 `&` 且只用一个 telnet 会话。
  可 `cat /tmp/aivs/event.log` 确认出现 `query:"退出小爱"` / `PlaybackState`。
- **环境噪声误触发**：调大 `vad_threshold`（如 150）；正常真人语音通常远高于此。
- **`aivsproxy micset off` 不可用**：关闭麦克风同时会让 `wifi_recorder` 流异常，不能用来静音云端。
- **不要依赖 HA `media_player` 状态判断是否在播放**：小米 Home 集成里该实体状态会滞后。
