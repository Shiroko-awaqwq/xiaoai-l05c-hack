# 混合语音助手：保留小米云日常问答 + 前缀“请”/AI 模式走 DeepSeek（流式 + 联网 + 派发 Claude）

在已打补丁 3/4（开机 `telnetd`、封堵 OTA、永久省 3 个任务槽）的 L05C 上，
`scripts/l05c_hybrid_assistant.py` 在常开 PC 上运行，把**日常问答继续交给原厂小米云**，
只在需要时切到 DeepSeek，并且用纯本地底层控制完成打断和回放，避免 MiGPT 那种
`MiNA.pause()` / `player_stop` 云端打断带来的延迟和割裂感。

DeepSeek 回复采用 SSE 流式接收并按句分块朗读；可调用 `web_search` / `fetch_url` 工具联网；
还可以在口头明确说“把任务派发给 agent”时，把任务作为跨会话消息注入本机正在运行的
Claude Desktop Code 会话，并把 Claude 的最终文字回复用音箱读出来。

## 1. 行为

| 说法 | 行为 |
| --- | --- |
| “小爱同学，现在几点” / “讲个笑话” | 完全不拦截，原厂小米云正常识别、回答 |
| “小爱同学，请帮我介绍一下你自己” | 单次 DeepSeek 回答，不进入持续模式；上下文保存 |
| “小爱同学，进入AI模式” | 之后每次“小爱同学 + 内容”都由 DeepSeek 回答，直到退出 |
| “小爱同学，退出AI模式” | 退出 AI 模式，恢复日常小米云问答 |
| 小米云回答不出来 | 监听 `/tmp/aivs/event.log` 里新出现的 TTS 文本，命中失败话术时把同一问题交给 DeepSeek 再回答 |
| “小爱同学，请把任务派发给 agent，帮我查一下明天上海的天气” | 把“帮我查一下明天上海的天气”注入当前 Claude Desktop Code 会话；收到最终回复后分句朗读 |
| “小爱同学，请让 agent 帮我整理一下下载文件夹” | 同上（也支持“交给/转交给/让/找 Claude/克劳德”等说法） |
| 实时/不确定问题（天气、新闻、价格等） | DeepSeek 自动调用 `web_search`，必要时再 `fetch_url` 抓网页正文，再给出简短口语回答 |

- 单次“请”和 AI 模式共用同一份对话历史（`data/hybrid_state.json`），重启后可恢复。
- 人格仿照 MiGPT 的 `bot / master / room / systemTemplate` 配置风格，在线 Miyu（未有/米悠）
  legacy 人设改写：名字 Miyu / 米悠，主人 Shiroko，略毒舌但靠谱，不用 emoji、不角色扮演。
- 可用 `--show-system` 查看渲染后的人格提示词，`--test-llm "你好"` 单独测模型。
- 询问身份/主人（如“小爱同学，我叫什么名字”“你是谁”“你主人是谁”）即使没有“请”也会路由到 DeepSeek，
  由 Miyu 人设按 `{{masterName}}`（Shiroko）回答，不再交给不知道用户名字的小米云。
- 云 ASR 兜底：脚本在说话/唤醒监听中默认每 0.5 秒、空闲每 3 秒读取一次 `/tmp/aivs/instruction.log`，把新一轮对话的
  `RecognizeResult` 最终文本交给同一套命令分析（不要求文本里再出现唤醒词）。Vosk 用于边说边提前
  本地打断；云 ASR 最终文本用于补齐真人小声/Vosk 漏识别；如果最近 20 秒内本地 Vosk 已触发过近似命令，
  会跳过云 ASR 重复项，避免重复派发。
- 麦克风预处理（`audio_preprocess`）：L05C 的 `media_pcm16_3ch` 是未经 AGC 的原始 ADC 数据，实测语音 RMS 常只有
  60～160，且带有约 3.43 kHz 固定窄带干扰。脚本在降混前分别对 ch1/ch2 做 80 Hz 高通和 3.43 kHz 陷波，
  平均后再给 Vosk 输入乘一个固定增益（默认 6 倍并限幅到 ±30000）；VAD 仍使用滤波后的原始电平标定，
  避免阈值失真。设置 `enabled=false` 可恢复原始直通。
- 流式回复（`llm.stream=true`）：DeepSeek SSE 的文本增量按 `。！？；…` 或达到 `stream_chunk_chars` 个字切块，
  每块立即调用 HA 播放文本，读完一块再发下一块，首字响应更快；工具调用轮次不朗读过程解说。
- 联网（`web.enabled=true`）：给 DeepSeek 提供 OpenAI 兼容 `tools`，包括 `web_search(query,max_results)`
  与 `fetch_url(url)`。搜索默认直连 Bing HTML，失败时走 `web.proxy` 配置的本地代理（如
  `http://127.0.0.1:7897`），再尝试 DuckDuckGo HTML；`fetch_url` 只允许 `http/https`，会剥离 HTML 标签、
  去除脚本/样式并截断到 `fetch_max_chars` 字。
- 派发 Claude：口令解析兼容 Vosk 常见误识别（例如 `agent` 被识别成“的已经”“的一针”“俐珍”“例真”、“派发”被识别成“开发/派法/位置”等），
  以及“小爱同鞋/童鞋/同雪”这类唤醒词误识别；
  并会剥掉多余的“帮我/看一下/整理”等前缀之前的噪声。发出语音任务后先朗读确认语（`agent.ack`），
  等待目标会话在转录里出现最终 `end_turn` 回复（默认最多 300 秒，超时读 `agent.timeout_reply`）。

## 2. 架构

```text
L05C 麦克风 3ch PCM → wifi_recorder / uorb_wifi_recorder → TCP 19000 → PC
  → 3ch 转单声道（ch1/ch2 平均）→ 能量 VAD（默认阈值 60，随底噪自适应，日志含 rms 诊断）→ 流式 Vosk 中文 ASR
  → 同时轮询音箱 /tmp/aivs/instruction.log 的云 ASR RecognizeResult 最终文本作为兜底
    （云 ASR 有波束成形/AGC，对较轻柔的真人语音识别远好于原始麦克风 Vosk）
  → 识别到“小爱同学请…” / 身份问题 / “进入AI模式” / 派发 agent / AI 模式内的唤醒词时：
      ① 同一 telnet 会话立即执行 aivsproxy volume 0（静音）
      ② 同一会话执行 aivsproxy soundBoxCtl 24 &（后台“退出小爱”，约 60ms 返回）
  → 恢复媒体音量到配置值（默认 5）
  → 整句 Vosk 结果 →
      ├─ 普通“请”/AI 模式：DeepSeek chat/completions（stream=true, deepseek-flash）
      │     → 需要时 model 调用 web_search / fetch_url（最多 web.max_tool_rounds 轮）
      │     → 文本增量按句分块 → Home Assistant notify.send_message 调“播放文本”实体
      └─ “把任务派发给 agent”：发现活跃 Claude Code 会话的命名管道与 token
            → 发送 auth + 带 <cross-session-message from-mode="bypass"> 的 user 帧
            → 持续轮询会话 JSONL 转录，拿到最终 assistant 文本后分句朗读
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

### Claude Desktop Code 会话桥

- 会话发现：扫描 `~/.claude/sessions/*.json`，只接受进程存活、`kind=interactive` 或
  `entrypoint=claude-desktop-3p`、带 `messagingSocketPath` 且有对应 `<pid>.*.key`（含 `peerToken`）的会话；
  转录路径按会话 `sessionId` 在 `~/.claude/projects/` 下查找。配置 `agent.session_id` 优先固定目标；
  留空时优先同 `agent.cwd` 的会话，否则选 `updatedAt` 最新的。
- 注入方式：脚本调用 Node.js（`agent.node_path`、PATH 或常见安装路径）通过 stdin 传入
  `[pipe, token, content]`，Node 连接 Windows 命名管道 `\\.\pipe\LOCAL\cc-msg-*`，
  连续写入 `{"type":"auth","token":"..."}\n` 和 user 帧。user 帧的 `message.content` 包在
  `<cross-session-message from-mode="bypass">...</cross-session-message>` 中——Claude Code 会检查
  跨会话权限类一致性；不声明或声明成别的类时消息会被挂起（`peer_message_hold`，等待人工批准）。
  因此目标会话需要运行在 bypass permissions 权限类（当前 Desktop Code 会话即如此）。
- 回复捕获：发送前记录转录文件字节偏移，之后轮询新增行；先等包含 `【来自小爱音箱的语音任务】` 的
  user 记录出现，再累积后续 assistant 文本块，遇到 `stop_reason=="end_turn"` 即取为最终回复。
  回复经 `clean_for_tts` 后用 `StreamingSpeaker` 分句朗读，并作为一轮问答写入共享历史。
- 提示词要求 Claude 用不超过 150 字、无 Markdown/emoji 的中文直接总结结果，适合朗读。
- **安全提示**：这等于把“能对音箱说话”变成了“能让当前 Claude Code 会话按其权限执行任务”，
  请只在可信局域网使用；任务消息会在 Code 会话界面里以用户消息/跨会话消息形式出现。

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
- `vad_threshold`：VAD 能量下限，默认 `60`。实测音箱麦克风空闲底噪 RMS 中位数约 24、99 分位约 64，
  云端 TTS 回放可达数千；但真人在房间里的说话声可能只有几十到两百，之前默认 `120` 会漏掉真人命令。
  当前阈值取 `max(vad_threshold, noise_floor*1.8, noise_floor+35)`，每次识别日志会打印 `rms=平均/峰值`
  便于按实际环境微调；如果环境噪声频繁触发空识别可适当调高。
- `llm`：DeepSeek OpenAI 兼容接口，`base_url` 为 `https://api.deepseek.com`，
  `model` 为 `deepseek-flash`，`thinking` 为 `disabled`；`api_key` 填 DeepSeek 平台 Key。
  `stream`（默认 `true`）开启 SSE 流式分句朗读，`stream_chunk_chars` 控制无标点长句的切块上限（默认 36）。
- `web`：联网工具配置。`enabled` 开关；`proxy` 为可选的本地 HTTP 代理（如 `http://127.0.0.1:7897`，
  DDG 与备用搜索需要）；`max_results` 每次搜索条数；`max_tool_rounds` 模型工具循环上限（默认 3）；
  `fetch_max_chars` 抓取正文最大字数；`timeout` 网络超时秒数。
- `agent`：Claude Code 派发配置。`enabled` 开关；`session_id` 固定目标会话（推荐，避免切会话/改名后派错），
  `cwd` 为按工作目录筛选的备选；`node_path` 留空则自动查找 Node.js；`timeout_s` 等待回复超时（默认 300）；
  `ack` / `timeout_reply` 是派发成功和超时时的朗读文本。需要本机安装 Node.js。
- `ha`：Home Assistant 地址、长期访问令牌（在 HA 个人资料页创建）、`notify_entity`（播放文本实体，
  可在 HA 开发者工具里按“播放文本”搜索对应 `notify.*` 实体）。
- `bot` / `master` / `room` / `system_template`：仿 MiGPT 的人格模板，支持
  `{{botName}} {{botProfile}} {{masterName}} {{masterProfile}} {{roomName}} {{roomIntroduction}} {{time}} {{shortTermMemory}} {{longTermMemory}}`。
- `cloud_failure_patterns`：云端回答不可用时 `event.log` 中 TTS 文本的正则列表；命中后走 DeepSeek 兜底。
- `audio_preprocess`：麦克风原始流预处理。`enabled` 开关；`highpass_hz`（默认 80 Hz）去除低频隆隆声；
  `notch_hz` / `notch_q`（默认 3430 Hz / 10）压掉实测固定干扰；`vosk_gain`（默认 6）用于补偿原始 ADC 电平偏低，
  超幅部分限幅到 ±30000。VAD 阈值仍按滤波后的原始电平计算。
- `cloud_asr_poll_s` / `cloud_asr_idle_poll_s`：轮询 `instruction.log` 云 ASR 结果的间隔。
  说话/唤醒监听中按 `cloud_asr_poll_s`（默认 0.5 秒）轮询，空闲时降到 `cloud_asr_idle_poll_s`（默认 3 秒），
  减少长时间运行对音箱 NSH 的占用；`cloud_asr_poll_s` 设 `0` 可完全关闭兜底。
- `cloud_listen_timeout_s`：云唤醒后若停在“听取语音”状态超过该秒数且没有新识别文本、最终识别后云回答也没有开始
  （既无 `StartAnswer` 也无 `Finish`，默认 10 秒），助手会发送一次 `aivsproxy soundBoxCtl 24 &` 退出卡住的云对话，
  让表情/灯效回到待机。也可以在 PC 上创建 `data/exit_dialog.request` 手动触发一次退出（走现有单 telnet 会话），
  创建 `data/diag.request` 会把 `/tmp/aivs` 文件列表和日志摘要写入运行日志，创建 `data/mic_dump.request`
  会把当前 10 秒原始三通道 PCM 保存到 `logs/mic_dump_*.raw` 便于排查卡住状态和对比麦克风预处理效果。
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

新增功能可无音箱静音验证：

- 流式 + 联网：`assistant.answer_llm_stream("现在杭州天气怎么样？请联网查一下")`（`--no-speak`）
  日志应出现 `[llm-tool] web_search` / `fetch_url`、多条 `[tts:stream]` 分句和最终 `[llm] ... reply=...`。
- 派发消息格式：`send_to_claude_session(cfg, target, "【来自小爱音箱的语音任务】...")` 应向目标
  Code 会话注入带 `from-mode="bypass"` 的跨会话消息，在其 JSONL 转录中出现 user 记录；用临时独立
  Claude CLI 会话验证可避免打断当前会话。
- 派发回复轮询：脚本会从注入偏移开始追踪转录，直到 assistant `end_turn` 后结束 pending 并写入历史。

## 6. 排错

- **telnet 连上但无提示符 / 音箱任务槽满**：不要继续开新会话；停止 PC 端助手，
  断电重启音箱恢复 `telnetd`。启动助手时它会自动回收内存监控和红外任务各 2 槽。
- **误杀语音服务**：不要 kill `mico_aivs` 组内线程；如已发生，`ps` 里会看不到 `mico_aivs/Mds*/dcm*`，
  音箱只能重启恢复。
- **打断没生效**：`aivsproxy soundBoxCtl 24` 前台执行会阻塞 ~8 秒；务必带 `&` 且只用一个 telnet 会话。
  可 `cat /tmp/aivs/event.log` 确认出现 `query:"退出小爱"` / `PlaybackState`。
- **环境噪声误触发**：适当调大 `vad_threshold`（如 80–100），结合日志里的 `rms=平均/峰值` 判断；
  太低会频繁产生空 Vosk 识别段，太高会漏掉较轻柔的真人语音。
- **真人的命令没进日志**：查看 `[asr]` 行是否出现；完全没有出现说明说话音量低于当前 VAD 阈值，
  按实际 `rms` 调低 `vad_threshold`。Vosk 对短唤醒词或小声可能漏词，尽量靠近音箱清楚说。
- **`aivsproxy micset off` 不可用**：关闭麦克风同时会让 `wifi_recorder` 流异常，不能用来静音云端。
- **不要依赖 HA `media_player` 状态判断是否在播放**：小米 Home 集成里该实体状态会滞后。
- **派发提示“没连上 Claude 会话”/没有反应**：确认 Claude Desktop 正在运行、目标会话不是“空闲关闭”状态，
  `~/.claude/sessions` 里有存活会话描述和 `<pid>.*.key`；确认 `agent.session_id` 没写错；
  检查是否找得到 Node.js（`agent.node_path`）。若目标会话权限模式不是 bypass，Claude Code 会把跨会话消息
  挂起等待人工确认，需切换到 bypass permissions 或允许该持有消息。
- **Vosk 把 `agent` 识别错**：已内置“的已经/的一针/俐珍/例真/丽珍/克劳德”等别名；仍失败时可直接说
  “请把任务转交给 Claude，……”或改用打字触发同一逻辑。
