# Changelog

本项目遵循 [Semantic Versioning](https://semver.org/)。由于这是本地设备研究工具而不是可安装库，版本号用于标识公开 Release 与配置/行为的兼容性变化。

## [v0.2.0] - 2026-12-24

### Highlights

- 新增全链路语音延迟监控：每条请求带 `request_id`，`time.monotonic()` 记录 13 个阶段，日志输出 `[latency]` JSON 与每 10 条的 P50/P95 `[latency-summary]`，报告写入 `data/latency_metrics.json`，支持 `--latency-report` 离线查看。
- 降低端到端等待：VAD 尾静音默认 650ms → 480ms；流式回复首块在 16 字或软标点处提前切分；DeepSeek HTTP 客户端改为长连接复用、失败重试一次、SSE 健壮解析与取消时丢弃脏连接。
- 新增播放中语音打断/停止：播放期间继续轮询云 ASR，检测到新唤醒立即停止播放、清空 TTS 队列、取消当前生成并排队处理新指令；支持“停一下/别说了/安静/stop”等停止指令。
- 新增连续追问上下文：DeepSeek/agent 回答后默认 45 秒内，含“那/它/为什么/继续/再详细”等线索的追问自动继续走 DeepSeek。
- Home Assistant 服务调用后校验实际状态变化，确认后才回复“已执行”，未确认时如实回复“已提交但暂未确认设备状态变化”。
- Claude Code 派发增加唯一 `task_id` 标记隔离、忙碌拒绝、超时清理与迟到记录忽略。
- 新增 44 个 unittest 自动化测试，覆盖状态机、延迟、LLM 客户端、语音流水线、HA/Claude、并发与轻量 soak。

### Performance

- VAD 尾静音判定默认 480ms（旧版 650ms），同条件下理论减少约 170ms 断句等待；已通过单元测试验证端点边界，尚未做真机人声 A/B 计时。
- 流式 TTS 首块上限 `llm.stream_first_chunk_chars=16`，无需等满 36 字或句号即可开始首段播报。
- DeepSeek 请求复用 Keep-Alive 连接（`llm.reuse_connection=true`），减少重复 TLS 握手；本地集成测试验证连接复用与流式读取。
- 延迟统计新增 P50/P95，可据实测量结果继续调优；目前真实语音各阶段性能基线尚未完整采集（见 `PROJECT_UPGRADE_REPORT.md`）。

### Improvements

- 新增 `scripts/l05c_latency.py`：`RequestTrace`、`LatencyTracker`、百分位/汇总函数、原子写入与报告读取。
- 新增 `scripts/l05c_llm_client.py`：基于 `http.client` 的 OpenAI 兼容客户端，支持 HTTPS 代理 CONNECT、本机地址绕过代理、连接复用、超时/错误封装与 SSE 解析。
- 联网工具按需路由（`web.auto_route=true`）：实时/新闻/天气/价格/URL 类问题才附带 `web_search`/`fetch_url`，纯知识问题不附带联网工具（HA 工具仍可用）。
- HA 校验支持开关、温度、模式、风速、湿度、媒体音量/静音、百分比等服务类型；`ha_control.verify_timeout_s` 默认 1.2 秒。
- `VAD` 参数可配置：`vad_silence_ms` / `vad_min_speech_ms`，日志打印生效值。
- 音频流增加 `dropped_frames` 与队列满节流日志；`l05c_capture.py` 监听端增加最大字节数保护，避免异常长时间抓取无限占用内存。
- 音频停顿检测区分“曾收到数据后停顿”（退出由包装脚本重启）与“从未收到 PCM”（只警告一次，避免 15 秒循环重启与反复加载 Vosk）。
- 更新 `config/hybrid_config.example.json`、`README.md`、`docs/hybrid-assistant.md`、`scripts/README.md`，新增状态/测试矩阵/升级报告文档。

### Bug Fixes

- 修复播放中无法可靠打断的问题：`StreamingSpeaker` 与播放等待加入 `playback_epoch` 取消机制，清空队列并取消上游生成，同时保留历史上下文。
- 修复流式 LLM 取消/异常后连接可能残留脏数据的问题：区分可复用与需丢弃的连接。
- 修复 Claude 派发可能把旧任务转录内容误认为当前任务回复/串任务的问题：使用唯一 `task_id` 标记与匹配计数，并拒绝并发重复派发。
- 修复 HA 调用返回成功但设备状态未变化时仍播报“已执行”的问题：改为状态校验后再确认。
- 修复高并发/慢消费条件下音频队列满时缺少可观测性的问题，增加丢弃计数与日志。
- 修复 Vosk 超时兜底可能绕过本地 HA 直连的问题（继承上一提交回归测试并保持覆盖）。
- 修复 `l05c_capture.py` 接收线程内存无上限增长风险。
- 保留并覆盖此前修复：云端 ASR 重同步不吞新对话、静音看门狗/音量恢复、后台轮询异常隔离、任务槽安全回收。

### Features

- 语音停止/打断（`STOP_PLAYBACK_RE`，`stop_playback` 意图）。
- 连续对话追问（`llm.followup_window_s`、`_should_llm_followup`）。
- 延迟报告 CLI：`--latency-report`。
- 新配置键：`vad_silence_ms`、`vad_min_speech_ms`、`llm.stream_first_chunk_chars`、`llm.reuse_connection`、`llm.followup_window_s`、`web.auto_route`、`ha_control.verify_timeout_s`、`latency.*`、`audio_stall_timeout_s`；旧配置缺省时使用默认值，无需迁移。

### Tests

```bash
python -m compileall -q scripts tests        # OK
python -m unittest discover -s tests -q      # Ran 44 tests ... OK
```

- 环境：Windows 11 IoT Enterprise LTSC 2024，CPython 3.12.16（uv）。
- `ruff` / `pyright` 当前环境未安装，未执行；以 `compileall` + 全量 unittest 替代。

### Installation

1. 获取 Release 附件 `xiaoai-l05c-v0.2.0.zip`（仅源码/文档/测试/示例配置，不含固件、模型、凭据、日志）。
2. 解压后按 `README.md` 安装依赖；混合助手只需 `vosk`（`uv run --no-project --with vosk ...`）。
3. 复制 `config/hybrid_config.example.json` 为 `config/hybrid_config.json` 并填入自己的音箱/PC IP、模型路径、DeepSeek Key、HA URL/Token；不要提交私有配置。

### Compatibility

- 设备：Xiaomi Xiaoai Speaker Play Enhanced L05C，固件 `1.68.2`（NuttX 1.68.2），16 MiB flash；需已完成本项目补丁 3/4（telnetd + 任务槽/OTA 加固），任务槽补丁 256 推荐。
- 主机：Windows 10/11（常驻脚本示例为 PowerShell）；Python 3.9+，实测 CPython 3.12.16；本地语音/混合助手需要 `vosk` 和 Vosk 中文小模型 `vosk-model-small-cn-0.22`。
- 配置向后兼容：新增字段均可省略，使用默认值。
- 协议：小米云依赖音箱原厂 `mico_aivs` 与 `/tmp/aivs/instruction.log`；HA 依赖 REST API 与 `notify.*` 播放文本实体；Claude 派发依赖 Claude Desktop Code 跨会话命名管道与 bypass 权限类。

### Known Issues

- 本版本在真机上仅验证了启动、音频采集恢复（重启音箱后 5 秒采集 434,612 字节 / 72,435 帧 / 96,000 B/s）、VAD/ASR/延迟日志输出；真实人声的打断、停止、连续追问、HA 写入、DeepSeek 真实网络延迟与 Claude 派发仍需按 `DEVICE-TEST-MATRIX.md` 逐项验收。
- 观察到一个固件侧问题：音箱 `wifi_recorder` TCP 连接建立后可能不再输出 PCM（重启助手无效，重启音箱后恢复）。助手现在只记录一次警告，不循环重启；若持续无数据请重启音箱。
- 升级后新进程启动瞬时采样约 153 MB WS / 6 线程，空闲约 2.5 分钟后回落到 78.6 MB WS / 3 线程；旧进程长时间空闲约 65–79 MB / 2 线程，稳态水平接近，但仍需观察长时间运行是否增长。
- 真实 DeepSeek 请求经代理的端到端延迟尚未测量；真机仅采集到 10 条 VAD 空识别样本的 `[latency-summary]`（P50=297ms / P95=781ms），不代表真实人声端到端延迟。`Web Search` 实时性与 HA 状态校验时延仅通过本地 mock/单测验证。
- 固件/Flash/NuttX 补丁代码本版本未改动，也未在真机重新刷写验证。

### Upgrade Guide

- 从 `fb9bb39` 或更早版本升级：
  1. `git pull` / 解压新 Release 覆盖代码与文档；
  2. 对比 `config/hybrid_config.example.json`，按需把新配置项合并到自己的 `config/hybrid_config.json`（不改也能运行）；
  3. 重启常驻助手（停止旧 `run_hybrid_service.ps1` 与其子进程后重新启动）；
  4. 观察日志出现 `silence_ms=480 min_speech_ms=240`、`[assistant] hybrid listener ready`、`[asr] rid=...`、`[latency] {...}`；
  5. 按 `DEVICE-TEST-MATRIX.md` 做真机语音验收；若日志提示 `connected but no PCM data received`，重启音箱。
- 无需重新刷写音箱固件；不需要删除已有对话状态 `data/hybrid_state.json`（如需干净测试可备份后删除或使用 `--fresh-state`）。
