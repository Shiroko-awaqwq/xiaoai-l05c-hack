# XiaoAI L05C 项目全面升级报告（v0.2.0）

- 项目：`Shiroko-awaqwq/xiaoai-l05c-hack`
- 升级日期：2026-12-24
- 基线提交：`fb9bb39`（Add local AC fast path and cloud ASR primary recognition）
- 发布标签：`v0.2.0`
- 发布标题：`XiaoAI L05C v0.2.0 - Low Latency AI Voice Assistant`
- 公开 Release：https://github.com/Shiroko-awaqwq/xiaoai-l05c-hack/releases/tag/v0.2.0
- Release 附件：`xiaoai-l05c-v0.2.0.zip`（源码/文档/测试/示例配置，不含固件、模型、日志、备份或任何凭据）

---

## 1. 升级前项目状态

升级前仓库停留在 `fb9bb39`，核心混合助手 `scripts/l05c_hybrid_assistant.py` 约 3,376 行，已具备：

- L05C 补丁/刷写/根 shell 工具链：UART flash dump、登录绕过、禁 OTA、telnetd、任务槽 256、内置 app 注入；
- 纯 WiFi 三通道 PCM 抓流（`l05c_capture.py`）、本地 Vosk 语音助手、混合助手；
- 混合助手保留小米云日常问答，支持“请”/AI 模式走 DeepSeek、SSE 分句朗读、`web_search`/`fetch_url`、HA 播放文本 TTS、HA 智能家居工具与本地空调快路径、Claude Desktop Code 派发；
- 此前修复：云端 ASR 重同步不吞新对话、静音看门狗/音量恢复、轮询异常隔离、Vosk 兜底直连 HA、`tests/test_hybrid_state_machine.py` 7 个单元测试。

存在的主要不足：

1. **无延迟可观测性**：没有 request_id 与阶段耗时，无法得到 P50/P95，也无法判断瓶颈在 VAD、ASR、LLM 还是 TTS。
2. **等待偏长**：VAD 尾静音硬编码 650ms；流式回复首块必须等到句号或满 36 字；LLM 每次请求新建 urllib opener/连接。
3. **打断/停止不完整**：播放期间缺少 epoch 取消与队列清理；没有“停一下/别说了”等停止意图；播放中新的云唤醒可能未被及时排队。
4. **无连续对话**：回答后追问“那它呢/为什么”必须重新说“请”，否则走小米云。
5. **联网工具无差别附带**：知识类问题也提供 web 工具，容易多走工具轮次。
6. **HA 执行结果不校验**：服务 POST 返回成功就播报“已执行”，设备状态未变化时存在误报。
7. **Claude 派发缺少任务隔离**：旧任务转录可能被误累计到新任务，缺少忙碌保护与唯一任务标记。
8. **音频流可靠性不足**：无丢弃帧统计/停顿检测，抓流监听端内存无上限；实测还发现音箱麦克风流水线偶发卡死后助手只能沉默等待。

---

## 2. 本次升级修改清单

| 文件 | 变更 | 目的 |
| --- | --- | --- |
| `scripts/l05c_latency.py`（新增） | `RequestTrace`、`LatencyTracker`、`percentile`/`summarize`、原子写报告 | 统一阶段定义、P50/P95 汇总与报告读写 |
| `scripts/l05c_llm_client.py`（新增） | 基于 `http.client` 的 Keep-Alive/SSE/代理/重试/取消客户端 | 降低重复握手，提升流式健壮性与取消可靠性 |
| `scripts/l05c_hybrid_assistant.py` | 13 阶段延迟打点、`[latency]`/`[latency-summary]`/`--latency-report`、VAD 参数化 480/240、首块 16 字流式切分、`playback_epoch` 打断/停止、`wait_playback` 轮询、连续追问窗口、联网按需路由、LLM 客户端接入、HA 状态校验、Claude `task_id` 隔离、音频停顿分类处理 | 功能、延迟、稳定性与准确性综合升级 |
| `scripts/l05c_capture.py` | 监听端最大字节上限与接收计数 | 防止异常长时间抓流无限占用内存 |
| `config/hybrid_config.example.json` | 新增 `vad_silence_ms`、`vad_min_speech_ms`、`llm.stream_first_chunk_chars`、`llm.reuse_connection`、`llm.followup_window_s`、`web.auto_route`、`ha_control.verify_timeout_s`、`latency.*`、`audio_stall_timeout_s` | 新行为可配置，且旧配置可缺省运行 |
| `tests/`（新增 5 个文件，原有 1 个扩展） | 44 个 unittest 用例 | 状态机、延迟、LLM 客户端、语音流水线、HA/Claude、并发/soak |
| `README.md`、`docs/hybrid-assistant.md`、`scripts/README.md` | 更新功能表、目录、快速开始、配置字段、测试与排错 | 公开文档与新代码一致 |
| `CHANGELOG.md`、`DEVELOPMENT_STATUS.md`、`DEVICE-TEST-MATRIX.md`、`PROJECT_UPGRADE_REPORT.md`（新增） | 版本记录、状态、验证矩阵、升级报告 | 发布与验收资料 |

未修改：固件/Flash/NuttX 补丁脚本、私有配置 `config/hybrid_config.json`、凭据、模型文件与日志。

---

## 3. 确认修复与可能仍存在的问题

### 3.1 已确认修复（有代码定位与自动化测试）

| 问题 | 修复 | 验证 |
| --- | --- | --- |
| 无延迟观测 | `RequestTrace`/`LatencyTracker` + 阶段打点 + `--latency-report` | `test_latency.py`、真机日志出现 `[latency]` |
| VAD 650ms 尾静音固定等待 | 可配置，默认 480ms；最短语音 240ms | VAD 边界单测；真机启动日志确认 `silence_ms=480 min_speech_ms=240` |
| 流式首块慢 | 首块 16 字或软标点提前切分 | `test_voice_pipeline.py` 首块断言 |
| LLM 每次新建连接、取消后连接脏 | Keep-Alive 复用、失败重试一次、取消丢弃连接 | `test_llm_client.py`（2 请求/1 连接、keep-alive 头、取消） |
| 播放中打断/停止不完整 | epoch 取消、清空队列、取消生成、轮询云 ASR、`stop_playback` 意图、pending barge 队列 | `test_voice_pipeline.py`、`test_hybrid_state_machine.py` 部分路径 |
| 回答后无法自然追问 | `followup_window_s=45` + 追问线索正则 + 上下文保留 | `test_voice_pipeline.py` 追问路由 |
| 知识问题也附带联网工具 | `web.auto_route` + `STRONG_WEB_NEED_RE` | `test_voice_pipeline.py` `needs_web_tools` |
| HA 未确认就报“已执行” | 按服务构造状态谓词，POST 返回状态 + 轮询 `/api/states` 校验 | `test_ha_agent.py` |
| Claude 任务串记录 | 唯一 `task_id`、标记计数、忙碌拒绝、超时清理、迟到忽略 | `test_ha_agent.py` |
| 音频队列满静默丢失/无停顿检测 | `dropped_frames` 节流日志；停顿分类处理；监听端字节上限 | `test_concurrency.py`、`test_voice_pipeline.py` |

### 3.2 真机过程中发现的限制（未由软件彻底修复）

- **音箱侧麦克风流水线卡死**：本次在重启助手后观察到 TCP 已连接但 `total=0 bytes`，重拉 `wifi_recorder` 也无效；通过 telnet `reboot` 重启音箱后，`l05c_capture.py` 5 秒抓到 434,612 字节（96,000 B/s）并恢复正常。助手已改为：
  - 曾收到数据后停顿超过 `audio_stall_timeout_s` → 退出交给包装脚本重启；
  - 从未收到 PCM → 只打印一次警告（`connected but no PCM data received`），不再每 15 秒循环重启和反复加载 Vosk。
  真正恢复仍可能需要重启音箱。
- **新进程内存启动瞬时偏高、随后回落**：旧进程长时间空闲采样 WS 65.2–79.4 MB / 2 线程；升级后新进程刚启动时 WS 153.1 MB / 6 线程（Private 约 1,174 MB），场景/资源加载完成后约 2.5 分钟回落至 WS 78.6 MB / 3 线程，稳态与旧版接近。尚未做 ≥30 分钟长时间观察，不能排除缓慢增长，需真机复测。

### 3.3 尚未在真机验证（不伪造结果）

- 真人语音的 DeepSeek 全链路延迟（VAD/ASR/首 token/首句/TTS 首音/播放）与 P50/P95 实测值；
- 真实播放中打断、停止词、连续追问；
- HA 真实设备写入与状态校验（本次未触发任何执行器/门锁动作）；
- Claude Code 跨会话真实派发；
- 真实代理下 DeepSeek/Web Search 连接耗时；
- ≥30 分钟连续运行的内存/线程/延迟稳定性。

---

## 4. 性能与资源对照表

> 说明：以下只填写有实际数据或可从代码/单元测试确认的指标；未测量的项目明确标注“未测量”，不把理论值当作真机实测。

| 指标 | 升级前 | 升级后 | 测量方式 | 结论 |
| --- | --- | --- | --- | --- |
| VAD 尾部静音等待 | 硬编码 650 ms（单测中默认 650） | 默认 480 ms，可通过 `vad_silence_ms` 调整 | 代码默认值 + VAD 单元测试端点边界 | 同条件下理论减少约 170 ms 断句延迟；**真机人声 A/B 未测量** |
| VAD 最短语音 | 240 ms | 240 ms（可配置） | 代码/单测 | 行为保持，可调 |
| 流式首块切分 | 句号/问号等边界，否则满 36 字 | 首块 16 字或软标点提前切分，后续 36 字 | 代码 + `test_voice_pipeline.py` | 首句更早进入 TTS；**首音毫秒数未测量** |
| LLM HTTP 连接 | 每次请求新建 urllib opener/连接 | 默认 Keep-Alive 复用，连接失败重试一次 | `test_llm_client.py` 本地 HTTP：2 次请求 `connections_opened=1`、`server.connections=1` | 复用路径已验证；**真实 DeepSeek 延迟未测量** |
| 延迟可观测性 | 无 request_id、无阶段耗时、无 P50/P95 | 13 阶段 monotonic 打点、`[latency]` JSON、每 10 条 P50/P95 摘要、报告文件、CLI | 单测 + 真机日志：10 条 VAD 空识别样本 `vad_latency_ms` P50=297ms / P95=781ms / min=94ms / max=781ms；另有 516ms、125ms 单条样本 | 已具备按真实语音采集基线能力；**真实人声端到端 P50/P95 未测量** |
| 音频队列丢弃 | 静默 `pass`，不可观测 | `dropped_frames` 计数 + 首次/每 250 帧日志 | 并发单测：100 帧有界队列 `received+remaining+dropped=100` | 可观测性提升 |
| 抓流监听内存上限 | 无上限追加 chunks | 按采集秒数计算 `max_bytes` 上限 | 代码审查 + 抓流真机 5 秒成功 | 防止无限增长；未做超长抓流对比 |
| 进程资源（真机） | 空闲 WS 65.2–79.4 MB，2 线程（旧代码，已运行数十分钟） | 启动瞬时 WS 153.1 MB / 6 线程；约 2.5 分钟空闲后 WS 78.6 MB / 3 线程 | PowerShell `Get-Process` 多次采样 | 启动峰值更高，稳态接近旧版；**长时间 ≥30 分钟未测量** |
| 自动化测试 | 7 个状态机用例 | 44 个用例，6 个测试文件 | `unittest discover` | 覆盖显著扩大，全部通过 |

其他未测量指标：真实 ASR 耗时、DeepSeek 首 token、TTS 首音、播放完成耗时、HA 状态校验耗时、端到端唤醒到出声延迟（需真机验收后填入）。

---

## 5. 测试结果

执行环境：Windows 11 IoT Enterprise LTSC 2024，CPython 3.12.16（uv 环境），2026-12-24。

```text
python -m compileall -q scripts tests
→ 退出码 0，无错误

python -m unittest discover -s tests -q
→ Ran 44 tests in 1.683s
→ OK

ruff / pyright
→ 当前环境未安装，未执行（不伪造通过）
```

用例分布：

- `test_hybrid_state_machine.py`：7
- `test_latency.py`：3
- `test_llm_client.py`：5
- `test_voice_pipeline.py`：17
- `test_ha_agent.py`：7
- `test_concurrency.py`：5

真机验证记录：

1. 旧代码停止后新代码首次启动时遇到 `[audio] stream stalled for >15s; restarting`、`total=0 bytes`，定位为音箱侧麦克风流卡死；重启音箱后恢复。
2. `l05c_capture.py --seconds 5`：434,612 字节 / 72,435 帧 / 4.53s / 96,000 B/s；ch0 rms=0.7，ch1 rms=29.8，ch2 rms=30.8。
3. 新代码启动日志：`[audio] connected`、`[volume] media volume -> 35`、`silence_ms=480 min_speech_ms=240`、`hybrid listener ready`、`[slots] used=123 free=133`。
4. 运行日志产生 `[asr] rid=bb0254166718`、`c5c001364f4d`、`2287fae1fb57` 等与对应 `[latency]` JSON（`vad_latency_ms` 样本 516.0 / 94.0 / 297.0 ms；均为 VAD 触发的空识别样本，不代表真人语音延迟）。
5. 进程内存短时观测：启动瞬时 WS 153.1 MB / 6 线程，约 2.5–4 分钟后空闲稳定在 WS 78.6–79.0 MB / 3 线程。
6. 运行满 10 条请求后日志自动输出 `[latency-summary]`：`vad_latency_ms` P50=297.0ms、P95=781.0ms、min=94.0ms、max=781.0ms、mean=396.9ms（VAD 空识别样本，非真实人声端到端延迟）。

---

## 6. GitHub Release 结果

- 公开仓库：https://github.com/Shiroko-awaqwq/xiaoai-l05c-hack
- 发布标签：`v0.2.0`（此前无已有 tag，采用 SemVer 新标签，不覆盖历史）
- Release 标题：`XiaoAI L05C v0.2.0 - Low Latency AI Voice Assistant`
- Release 页面：https://github.com/Shiroko-awaqwq/xiaoai-l05c-hack/releases/tag/v0.2.0
- 附件：`xiaoai-l05c-v0.2.0.zip`
- 附件内容：`README.md`、`CHANGELOG.md`、`DEVELOPMENT_STATUS.md`、`DEVICE-TEST-MATRIX.md`、`PROJECT_UPGRADE_REPORT.md`、`LICENSE`（MIT）、`requirements*.txt`、`config/hybrid_config.example.json`、`docs/`、`scripts/`、`tests/`。
- 明确排除：私有配置、API Key/Token、固件与 flash 转储、Vosk 模型、日志、数据状态、备份、`__pycache__`、`*.bin/*.raw/*.wav`。
- 发布说明包含章节：Highlights、Performance、Improvements、Bug Fixes、Features、Installation、Compatibility、Known Issues、Upgrade Guide。
- 未执行 force push，未改写远端历史；提交与推送仅包含公开源码/文档/测试。

> 注：本报告随发布提交一起进入仓库；Release 创建与附件上传后已通过 GitHub API 核验标签、Release 状态（公开非草稿）与附件可下载性。

---

## 7. 真机验收清单

按 `DEVICE-TEST-MATRIX.md` 第 2 节逐条确认；建议顺序：

1. [ ] 启动服务，确认日志有 `silence_ms=480 min_speech_ms=240`、`[audio] connected`、`hybrid listener ready`、无连续 `stalled` 重启。
2. [ ] “小爱同学，现在几点”仍走小米云。
3. [ ] “小爱同学，请帮我介绍一下你自己”走 DeepSeek 流式朗读，日志有 `rid` 与 `[latency]`。
4. [ ] 长回答播放中：“小爱同学，停一下”立即停止；“小爱同学，关闭空调/空调多少度”打断并执行新指令。
5. [ ] 回答后 45 秒内“那它呢/为什么/再详细一点”继续追问。
6. [ ] 知识题不触发联网工具；天气/新闻题触发 `[llm-tool] web_search`/`fetch_url`。
7. [ ] HA 只读查询正常；经人工确认后测试一次开关/调温，确认回复与状态一致。
8. [ ] “请把任务派发给 agent，……”成功派发并读回结果；并发派发被拒绝。
9. [ ] 连续运行 ≥30 分钟，执行 `--latency-report` 记录 P50/P95，复查内存/线程与日志错误。
10. [ ] 若日志出现 `connected but no PCM data received`，重启音箱后恢复并记录。

验收时请把实测延迟（`--latency-report` 输出）、HA 实际状态与异常日志补充到 Issue/后续报告，不要以理论值代替真机结果。
