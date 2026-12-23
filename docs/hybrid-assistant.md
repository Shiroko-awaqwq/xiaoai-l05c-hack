# 混合语音助手：保留小米云日常问答 + 前缀“请”/AI 模式走 DeepSeek（流式 + 联网 + HA 智能家居 + 派发 Claude）

在已打补丁 3/4（开机 `telnetd`、封堵 OTA、永久省 3 个任务槽）的 L05C 上，
`scripts/l05c_hybrid_assistant.py` 在常开 PC 上运行，把**日常问答继续交给原厂小米云**，
只在需要时切到 DeepSeek，并且用纯本地底层控制完成打断和回放，避免 MiGPT 那种
`MiNA.pause()` / `player_stop` 云端打断带来的延迟和割裂感。

DeepSeek 回复采用 SSE 流式接收并按句分块朗读；可调用 `web_search` / `fetch_url` 工具联网；
还可以在口头明确说“把任务派发给 agent”时，把任务作为跨会话消息注入本机正在运行的
Claude Desktop Code 会话，并把 Claude 的最终文字回复用音箱读出来。

v0.2.0 起还加入了全链路延迟埋点（request_id + 阶段耗时 + P50/P95）、播放中语音打断/停止、
连续追问上下文、联网工具按需路由、LLM 长连接复用/流式取消、Home Assistant 执行后状态校验，
以及 Claude 任务的 `task_id` 隔离。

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
| 实时/不确定问题（天气、新闻、价格等） | 自动启用 `web_search` / `fetch_url` 工具；知识类问题不附带联网工具，减少模型绕路和延迟 |
| 助手正在朗读时说“小爱同学，停一下 / 别说了 / 安静 / stop” | 立即停止当前 TTS 播放并清空待播队列，取消正在生成的回复；保留对话历史与上下文 |
| 助手刚回答完，接着说“那它呢 / 为什么 / 再详细一点”（可带唤醒词） | 在 `llm.followup_window_s`（默认 45 秒）内识别为连续追问，继续走 DeepSeek，无需再说“请” |
| 播放过程中直接说新的“小爱同学 + 指令” | 播放中的云 ASR 轮询会检测到新唤醒，立即执行本地打断并把新指令排入队列处理，不吞指令 |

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
- 流式回复（`llm.stream=true`）：DeepSeek SSE 的文本增量按 `。！？；…` 或达到切块上限切块，
  每块立即调用 HA 播放文本，读完一块再发下一块，首字响应更快；工具调用轮次不朗读过程解说。
  首块默认在 16 字或软标点（逗号/顿号/冒号）处提前切分（`llm.stream_first_chunk_chars`），
  后续块仍按 `llm.stream_chunk_chars`（默认 36）。HTTP 客户端默认复用长连接（`llm.reuse_connection`），
  连接失败自动重试一次，SSE 解析会跳过注释/坏行并在 `[DONE]` 停止。音频被中断/取消时会关闭并丢弃
  被污染的流连接，避免下一条请求读到残留数据。
- 延迟埋点：每条语音请求分配 `request_id`，使用 `time.monotonic()` 记录
  `audio_received → vad_started → vad_finished → asr_started → asr_finished → intent_finished →
  llm_started → first_token_received → first_sentence_ready → tts_started → first_audio_ready →
  playback_started → playback_finished`。日志输出 `[asr] rid=...` 与单行 JSON `[latency] {...}`；
  每 `latency.summary_every` 条（默认 10）输出 `[latency-summary]`（P50/P95/min/max/mean），并原子写入
  `latency.file`（默认 `data/latency_metrics.json`），供 `--latency-report` 离线读取。
- VAD 断句：末尾静音默认 `vad_silence_ms=480`（旧版硬编码 650），最短语音 `vad_min_speech_ms=240`；
  噪声底噪自适应、日志打印激励 RMS 与延迟阶段。Vosk 结果与云端 ASR 最终文本仍会去重。
- 播放打断与停止：`StreamingSpeaker` 带 `playback_epoch`，每次停止/打断递增 epoch 并取消当前流式生成、
  清空未播分句；播放等待期间仍按 `barge_in_poll` 轮询云 ASR 日志，发现新的云唤醒会立即本地打断
  并保存 `pending_barge_utterance` 到下一轮处理；历史与 `conversation_until` 不会被清除。
  说“停一下/停止播放/别说了/不要说了/安静/stop”等会走 `stop_playback` 静默收尾并恢复音量。
- 连续对话：DeepSeek 或 agent 回答结束后设置 `conversation_until = now + llm.followup_window_s`；
  含“那/它/这个/继续/为什么/怎么才能/再详细/呢”等追问线索（`FOLLOWUP_CUE_RE`）或已有唤醒词的
  短句会继续交给 DeepSeek；明确的小米云查询会清除该窗口。对话历史写入状态文件并限制轮数。
- 联网路由（`web.enabled=true`）：给 DeepSeek 提供 OpenAI 兼容 `tools`，包括 `web_search(query,max_results)`
  与 `fetch_url(url)`。`web.auto_route=true` 时仅在实时/事实易变/新闻/天气/价格/网址等
  `STRONG_WEB_NEED_RE` 命中时附带联网工具；纯知识、计算、闲聊问题不提供联网工具（HA 工具仍可用），
  避免模型多走一轮工具调用。搜索默认直连 Bing HTML，失败时走 `web.proxy` 配置的本地代理（如
  `http://127.0.0.1:7897`），再尝试 DuckDuckGo HTML；`fetch_url` 只允许 `http/https`，会剥离 HTML 标签、
  去除脚本/样式并截断到 `fetch_max_chars` 字。
- Home Assistant 智能家居控制（`ha_control.enabled`，配置了 `ha` 地址/token 时默认开启）：
  DeepSeek 可以调用 `ha_list_entities(query,domain,limit)` 搜索实体和当前状态，再调用
  `ha_call_service(domain,service,entity_id,service_data)` 控制允许的设备（灯、开关、风扇、空调、电视、
  场景、input_boolean、加湿器等）。例如“小爱同学，请把 Shiroko的空调温度调到 26 度”、
  “小爱同学，空调现在多少度”“小爱同学，打开客厅的灯”，或 AI 模式下“把电视声音调小一点”。
  常见智能家居查询/控制句会直接本地接管，不必等小爱云端回复“没有发现设备”；同时云端返回“没有发现可以操作的”
  等失败话术时仍会兜底转给 DeepSeek。默认对锁、警报、摄像头、脚本、shell 等危险域拒绝控制；
  支持 `entity_aliases` 给设备起语音别名，`trigger_patterns` 可覆盖直连接管的正则列表。
  服务调用后会做状态校验（`ha_control.verify_timeout_s`，默认 1.2 秒）：根据服务类型构造状态谓词
  （开关/温度/模式/风速/湿度/媒体音量/百分比等），先检查 POST 返回状态，再轮询 `/api/states`；
  只有确认状态变化才回复“已执行…”，无法确认时回复“已提交…但暂未确认设备状态变化”，
  避免“明明失败却说成功”。场景等无法校验的服务保持已提交语义。
- 本地空调快路径（不调用模型）：如果 `entity_aliases` 里配置了“空调”指向本地 `climate.*` 实体，简单空调句
  （“查询一下空调现在多少度”“空调什么模式”“空调开着吗”“关闭空调/关空调”“打开空调/开空调”
  “把空调温度调到 26 度”“空调切换到制热/除湿/送风/自动模式”）会直接读取 HA 状态或调用
  `climate.turn_on/turn_off/set_temperature/set_hvac_mode` 并朗读结果，全程不经过 DeepSeek、没有模型延迟。
  温度范围按实体的 `min_temp`/`max_temp` 校验；其他设备、带“549”等其他人设备或复杂表述仍交给模型。
- 派发 Claude：口令解析兼容 Vosk 常见误识别（例如 `agent` 被识别成“的已经”“的一针”“俐珍”“例真”、“派发”被识别成“开发/派法/位置”等），
  以及“小爱同鞋/童鞋/同雪”这类唤醒词误识别；
  并会剥掉多余的“帮我/看一下/整理”等前缀之前的噪声。发出语音任务后先朗读确认语（`agent.ack`），
  等待目标会话在转录里出现最终 `end_turn` 回复（默认最多 300 秒，超时读 `agent.timeout_reply`）。
  每次派发生成唯一 `task_id`（8 位十六进制）写入标记 `【来自小爱音箱的语音任务】[任务 <id>]`；
  `pending_agent` 记录 `task_id` / `marker_seen_count`，只从匹配该标记的新 user 记录后累计回复，
  忽略迟到/旧任务记录；已有待处理任务时拒绝重复派发；超时清理 pending。

## 2. 架构

```text
L05C 麦克风 3ch PCM → wifi_recorder / uorb_wifi_recorder → TCP 19000 → PC
  → 3ch 转单声道（ch1/ch2 平均）→ 能量 VAD（默认阈值 60，随底噪自适应，尾静音 480ms，日志含 rms 诊断）→ 流式 Vosk 中文 ASR
  → 同一条 latency trace（request_id）贯穿 VAD/ASR/意图/LLM/TTS/播放阶段
  → 同时轮询音箱 /tmp/aivs/instruction.log 的云 ASR RecognizeResult 最终文本作为兜底
    （云 ASR 有波束成形/AGC，对较轻柔的真人语音识别远好于原始麦克风 Vosk）
  → 播放期间继续轮询云 ASR（barge-in）：新唤醒立即递增 playback_epoch、停止播放并排队新指令
  → 识别到“小爱同学请…” / 身份问题 / “进入AI模式” / 派发 agent / AI 模式内的唤醒词时：
      ① 同一 telnet 会话立即执行 aivsproxy volume 0（静音）
      ② 同一会话执行 aivsproxy soundBoxCtl 24 &（后台“退出小爱”，约 60ms 返回）
  → 恢复媒体音量到配置值（默认 5）
  → 整句 Vosk 结果 →
      ├─ 简单空调查询/控制（本地快路径）：直接读 HA 状态或调用 climate 服务并朗读，不经过 DeepSeek
      ├─ 普通“请”/AI 模式：DeepSeek chat/completions（stream=true, deepseek-flash）
      │     → 需要时 model 调用 web_search / fetch_url（最多 web.max_tool_rounds 轮）
      │     → 智能家居控制：ha_list_entities 搜索实体 → ha_call_service 调 HA REST API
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
- **不要为打断另开 telnet 会话**。打完 256 任务槽补丁后稳态仍有约 130 个空闲槽
  （`ps` 约 123 行，`free ≈ 133`）；但每个 telnet 会话/后台 app 仍各占槽位，建议复用助手单会话，
  避免多开 telnet 干扰采集或让 `telnetd` 过载。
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
- `vad_threshold`：VAD 能量下限，默认 `60`；`vad_noise_margin` 默认 `18`。
  `vad_silence_ms`（默认 480）为语音结束后判定断句的尾部静音；`vad_min_speech_ms`（默认 240）过滤瞬时噪声。
  实测音箱麦克风空闲底噪 RMS 中位数约 24、99 分位约 64，
  云端 TTS 回放可达数千；但真人在房间里的说话声可能只有几十到两百，之前默认 `120` 会漏掉真人命令。
  当前阈值取 `max(vad_threshold, noise_floor*1.8, noise_floor+vad_noise_margin)`；
  `vad_noise_margin` 默认 `18`，本地 Vosk 漏触发较多时可降到 `35` 阈值并保持该余量，每次识别日志会打印 `rms=平均/峰值`
  便于按实际环境微调；如果环境噪声频繁触发空识别可适当调高。
- `llm`：DeepSeek OpenAI 兼容接口，`base_url` 为 `https://api.deepseek.com`，
  `model` 为 `deepseek-flash`，`thinking` 为 `disabled`；`api_key` 填 DeepSeek 平台 Key。
  `stream`（默认 `true`）开启 SSE 流式分句朗读，`stream_chunk_chars` 控制后续块切块上限（默认 36），
  `stream_first_chunk_chars` 控制首块提前切分字数（默认 16）；`reuse_connection`（默认 `true`）复用 HTTP(S) 长连接，
  `followup_window_s`（默认 45）为回答后的连续追问窗口。客户端会读取 `llm.proxy` 或系统代理并在访问本机地址时绕过代理。
- `web`：联网工具配置。`enabled` 开关；`auto_route`（默认 `true`）按问题类型决定是否附带联网工具；
  `proxy` 为可选的本地 HTTP 代理（如 `http://127.0.0.1:7897`，DDG 与备用搜索需要）；`max_results` 每次搜索条数；
  `max_tool_rounds` 模型工具循环上限（默认 3）；`fetch_max_chars` 抓取正文最大字数；`timeout` 网络超时秒数。
- `agent`：Claude Code 派发配置。`enabled` 开关；`session_id` 固定目标会话（推荐，避免切会话/改名后派错），
  `cwd` 为按工作目录筛选的备选；`node_path` 留空则自动查找 Node.js；`timeout_s` 等待回复超时（默认 300）；
  `ack` / `timeout_reply` 是派发成功和超时时的朗读文本。需要本机安装 Node.js。
- `ha`：Home Assistant 地址、长期访问令牌（在 HA 个人资料页创建）、`notify_entity`（播放文本实体，
  可在 HA 开发者工具里按“播放文本”搜索对应 `notify.*` 实体）。
- `ha_control`：Home Assistant 智能家居语音控制。`enabled`（配置了 `ha.url`/`ha.token` 时默认 `true`）；
  `timeout` HA REST 超时秒数（默认 10）；`cache_ttl_s` `/api/states` 缓存秒数（默认 15）；
  `verify_timeout_s` 服务调用后的状态确认等待秒数（默认 1.2，设为 0 可关闭轮询校验）；
  `max_tool_rounds` 模型工具循环上限（与 `web.max_tool_rounds` 取较大值，默认 4）；
  `allow_domains` 允许控制的域，默认 `light/switch/fan/climate/media_player/scene/input_boolean/humidifier`；
  `deny_domains` 强制拒绝的域，默认包含 `lock/alarm_control_panel/camera/vacuum/automation/script/
  shell_command/rest_command/notify/command_line/telegram/button/remote/number/select/text` 等；
  `allowed_entities` 可填实体白名单（为空则不限，只要域在允许列表）；`allowed_services` 可按域覆盖
  允许的服务列表（不填用内置安全列表）；`entity_aliases` 把中文别名映射到 entity_id，例如
  `{"客厅空调": "climate.living_room", "客厅灯": "light.living_room"}`；`trigger_patterns` 可选，
  覆盖“查询/打开/关闭/调到 + 空调/灯/电视/加湿器/湿度”等无需“请”也直接走本地助手的正则列表。
  默认安全策略下，锁、警报器、车库/摄像头、脚本等不会被大模型控制；如需放开必须显式修改配置。
  语音控制示例：“小爱同学，请把 Shiroko的空调温度调到 26 度”“小爱同学，请把客厅灯关掉”，
  或在 AI 模式下直接说“空调现在多少度”“把电视音量调到 20”。模型会先搜索实体、确认 entity_id 再执行；
  同名设备有多个时会先询问，找不到或不允许时会如实说明。若 `entity_aliases` 配置了“空调”，
  简单空调句会走不调用模型的本地快路径（见上）；配置示例：
  `"entity_aliases": {"空调": "climate.211106241781973_climate"}`。
- `bot` / `master` / `room` / `system_template`：仿 MiGPT 的人格模板，支持
  `{{botName}} {{botProfile}} {{masterName}} {{masterProfile}} {{roomName}} {{roomIntroduction}} {{time}} {{shortTermMemory}} {{longTermMemory}}`。
- `cloud_failure_patterns`：云端回答不可用时 `event.log` 中 TTS 文本或麦克风回采到的失败话术的正则列表
  （包含“没有发现可以操作的”“暂不支持该功能”等）；命中后优先尝试本地空调查询/控制快路径，否则走 DeepSeek 兜底。
  云端 ASR 把“空调”误识别成“酷狗/空掉/空条”等常见同音词时会在路由前自动纠正（日志 `[asr-fix]`）。
- `audio_preprocess`：麦克风原始流预处理。`enabled` 开关；`highpass_hz`（默认 80 Hz）去除低频隆隆声；
  `notch_hz` / `notch_q`（默认 3430 Hz / 10）压掉实测固定干扰；`vosk_gain`（默认 6）用于补偿原始 ADC 电平偏低，
  超幅部分限幅到 ±30000。VAD 阈值仍按滤波后的原始电平计算。
- `cloud_asr_poll_s` / `cloud_asr_idle_poll_s`：轮询 `instruction.log` 云 ASR 结果的间隔。
  说话/唤醒监听中按 `cloud_asr_poll_s`（默认 0.5 秒）轮询，空闲时降到 `cloud_asr_idle_poll_s`（默认 3 秒），
  减少长时间运行对音箱 NSH 的占用；`cloud_asr_poll_s` 设 `0` 可完全关闭兜底。
- `cloud_asr_primary`：设为 `true` 时优先使用小米云端 ASR 的最终文本做命令识别：本地 Vosk 命中“请/智能家居/
  AI 模式/派发”等触发后不再立刻打断云端，而是等 `instruction.log` 的云端最终结果（自动纠错后路由）；默认最多等
  `cloud_asr_primary_timeout_s`（6 秒），超时才回退本地 Vosk 文本。说话/VAD 活动期间仍按 `cloud_asr_poll_s=0.5`
  及时读取云端结果；空闲轮询建议保持 `cloud_asr_idle_poll_s` 2–3 秒，避免频繁 `cat` 占用音箱任务槽。
  云端识别期间会先用 `aivsproxy volume 0` 静音，避免小米云端自己的回答刚播半句被本地退出打断；
  识别为普通小米云问答时再恢复音量交给云端回答，识别为本地/DeepSeek 指令时静音退出并由助手播报。
  本地打断后的“重同步”只跳过被打断的旧对话，TTS 播放期间新唤醒的对话会被保留并继续路由，不会吞掉下一条指令。
  音量恢复失败会重连 telnet 重试；若云端已开始回答但未解析到最终文本，或静音超过 `cloud_asr_mute_timeout_s`
  （默认 8 秒），看门狗会自动恢复音量，避免音箱长期锁在静音状态。
  telnet 断开时会自动把控制台置空并在主循环重连（每 2 秒尝试一次）；轮询/云端处理异常会被隔离，
  不会让助手进程退出，并在异常后强制恢复音量。本地 Vosk 超时兜底也会先走本地 HA 直连，再回退 DeepSeek，
  且与迟到的云端最终结果去重，避免同一条指令执行两次。
- `cloud_reply_timeout_s` / `cloud_timeout_prompt`：联网云端问答等待 TTS 文本的超时秒数（默认 15，当前本机设为 10）；
  若超时仍未拿到云端回复且没有命中失败话术，`cloud_timeout_prompt=true` 时助手会播报“我没听清，请再说一遍”，
  避免识别跑偏后完全沉默（日志 `[cloud-route] timeout`）。
- `cloud_listen_timeout_s`：云唤醒后若停在“听取语音”状态超过该秒数且没有新识别文本、最终识别后云回答也没有开始
  （既无 `StartAnswer` 也无 `Finish`，默认 10 秒），助手会发送一次 `aivsproxy soundBoxCtl 24 &` 退出卡住的云对话，
  让表情/灯效回到待机。也可以在 PC 上创建 `data/exit_dialog.request` 手动触发一次退出（走现有单 telnet 会话），
  创建 `data/diag.request` 会把 `/tmp/aivs` 文件列表和日志摘要写入运行日志，创建 `data/mic_dump.request`
  会把当前 10 秒原始三通道 PCM 保存到 `logs/mic_dump_*.raw` 便于排查卡住状态和对比麦克风预处理效果。
- `latency`：延迟监控。`enabled` 开关；`summary_every` 每多少条请求输出一次 P50/P95 汇总（默认 10）；
  `max_samples` 内存中保留用于统计的最大样本数（默认 500，滚动覆盖）；`file` 原子写入的延迟报告路径
  （默认 `data/latency_metrics.json`，相对配置所在目录解析）。
- `audio_stall_timeout_s`：音频流停顿检测秒数（默认 15）。若流曾经收到数据后超过该时间没有新 PCM，
  助手退出并由常驻包装脚本重启；若连接后从未收到任何字节，只打印一次警告而不循环重启
  （实测音箱麦克风流水线偶发卡死时，重新拉起 `wifi_recorder` 也无法恢复，需要重启音箱）。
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
--test-llm "你好"         # 只测试 DeepSeek 人格回复（也会走联网/HA 工具循环，可用来测只读查询）
--show-system             # 打印渲染后的系统提示词
--fresh-state             # 忽略已保存的 ai_mode / 历史
--volume 0                # 静音测试（结束时请恢复配置音量 5）
--no-speak                # 不调用 HA TTS，仅走识别/模型路径
--run-seconds 12          # 运行固定秒数后自动清理退出
--latency-report          # 不启动助手，打印 data/latency_metrics.json 的 P50/P95 摘要
```

延迟日志示例（节选）：

```json
{"request_id":"bb0254166718","source":"vosk","status":"ok","stages_ms":{"audio_received":0.0,"vad_started":0.0,"vad_finished":0.0,"asr_started":0.0,"asr_finished":0.0},"vad_latency_ms":516.0,"asr_latency_ms":null,"intent_latency_ms":null,"llm_first_token_ms":null,"tts_first_audio_ms":null,"first_playback_latency_ms":null,"total_reply_ms":516.0}
```

如需读取其他配置里的延迟文件：`--config config/hybrid_config.json --latency-report`。

启动时会加载 Vosk（PC 上约 5–7 秒）、检查/回收任务槽、拉起 `wifi_recorder` 和
`uorb_wifi_recorder`、等待音箱回连 TCP 19000，并把媒体音量设为配置值。退出时停止录音、
恢复音量并清理 `wifi_recorder` 残留任务。

### 常驻与开机自启（Windows 常开 PC）

`scripts/run_hybrid_service.ps1`（示例，路径按实际情况替换）：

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

### 自动化测试（v0.2.0 起）

仓库 `tests/` 下共有 44 个 unittest 用例，不依赖真实音箱/HA/DeepSeek/Node：

```bash
python -m compileall -q scripts tests
python -m unittest discover -s tests -q
```

- `test_hybrid_state_machine.py`：云 ASR 静音/恢复、重同步不吞新指令、看门狗、Vosk 超时兜底直连 HA 与去重。
- `test_latency.py`：百分位、P50/P95 汇总、阶段标记与报告文件。
- `test_llm_client.py`：本地 HTTP 服务的连接复用、SSE 增量、取消后丢弃脏连接、HTTP 错误。
- `test_voice_pipeline.py`：VAD 断句/噪声/短语音过滤、StreamingSpeaker 首块与取消、播放打断轮询、停止意图、
  追问/联网路由、流式 LLM 分块/取消/部分失败、音频预处理与队列丢弃。
- `test_ha_agent.py`：HA 状态校验（成功/未确认/危险域拒绝/直连空调校验）、Claude 任务标记隔离/完成/超时。
- `test_concurrency.py`：音频生产者-消费者有界队列、2000 条延迟样本滚动统计、5000 帧 VAD 空闲无累积、
  连续两条云指令均被处理、音频停顿不空转重启。

### 静音端到端测试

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
- **环境噪声误触发**：适当调大 `vad_threshold`（如 80–100）或 `vad_noise_margin`（如 22–28），
  结合日志里的 `rms=平均/峰值` 判断；太低会频繁产生空 Vosk 识别段，太高会漏掉较轻柔的真人语音。
- **真人的命令没进日志**：先确认 `[asr]`/`[latency]` 行是否出现（音频流正常时会周期性产生）；完全没有出现且日志提示
  `connected but no PCM data received`，说明音箱侧麦克风流水线卡死，重启音箱后恢复。看到 `[asr]` 但 `raw=''`
  说明声音低于 VAD 阈值或 Vosk 未识别，按实际 `rms` 调低 `vad_threshold`（如 35–45）或 `vad_noise_margin`（如 15–18）。
  Vosk 对短唤醒词或小声可能漏词；云端 ASR 结果会经 `[asr-fix]` 纠正常见误识别后继续走本地快路径。
- **延迟排查**：用 `--latency-report` 查看 P50/P95；在日志里按 `rid` 搜索同一请求的 `[latency]` 全阶段时间线。
  `first_playback_latency_ms` 包含 VAD + ASR 等待，`llm_first_token_ms` / `tts_first_audio_ms` 可区分模型慢还是 TTS 慢。
- **`aivsproxy micset off` 不可用**：关闭麦克风同时会让 `wifi_recorder` 流异常，不能用来静音云端。
- **不要依赖 HA `media_player` 状态判断是否在播放**：小米 Home 集成里该实体状态会滞后。
- **派发提示“没连上 Claude 会话”/没有反应**：确认 Claude Desktop 正在运行、目标会话不是“空闲关闭”状态，
  `~/.claude/sessions` 里有存活会话描述和 `<pid>.*.key`；确认 `agent.session_id` 没写错；
  检查是否找得到 Node.js（`agent.node_path`）。若目标会话权限模式不是 bypass，Claude Code 会把跨会话消息
  挂起等待人工确认，需切换到 bypass permissions 或允许该持有消息。
- **Vosk 把 `agent` 识别错**：已内置“的已经/的一针/俐珍/例真/丽珍/克劳德”等别名；仍失败时可直接说
  “请把任务转交给 Claude，……”或改用打字触发同一逻辑。
