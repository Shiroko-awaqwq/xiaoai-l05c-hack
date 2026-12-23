# 设备测试矩阵（v0.2.0）

> 图例：✅ 本次已执行并通过；🟡 本次已执行但为有限/模拟验证；⬜ 本次未在真机复测（需人工验收）；🛑 不适用/未改动。
> 所有“真机”指 Xiaomi Xiaoai Speaker Play Enhanced L05C（固件 1.68.2，NuttX 1.68.2），主机为 Windows 11 + CPython 3.12.16。

## 1. 本次实际执行的验证

| 项目 | 方式 | 结果/证据 | 状态 |
| --- | --- | --- | --- |
| 全量单元测试 | 本地 unittest（不依赖设备/网络凭据） | `Ran 44 tests ... OK`（约 1.6–1.7s） | ✅ |
| Python 语法/字节码 | `python -m compileall -q scripts tests` | 无错误 | ✅ |
| 示例配置 JSON | 解析 `config/hybrid_config.example.json` | 合法 JSON | ✅ |
| CLI `--latency-report` | 指向示例配置（无报告文件） | 输出 `{"error": "no latency report", ...}`，不崩溃 | ✅ |
| 真机麦克风抓流 | `l05c_capture.py --seconds 5`（重启音箱后） | 434,612 字节 / 72,435 帧 / 4.53s / 96,000 B/s；ch0 rms=0.7，ch1 rms=29.8，ch2 rms=30.8 | ✅ |
| 真机助手启动 | 常驻包装启动新代码 | `[audio] connected`、`[volume] media volume -> 35`、`[audio-prep] ... silence_ms=480 min_speech_ms=240`、`hybrid listener ready`、`[slots] used=123 free=133` | ✅ |
| 真机 VAD/Vosk/延迟日志 | 助手运行期间自动产生 | `[asr] rid=bb0254166718 (1.62s rms=25/53) raw=''` + 单行 `[latency] {...}`（`vad_latency_ms=516.0`）；后续还产生 `vad_latency_ms=94.0/297.0/125.0` 等样本 | ✅ |
| 真机 P50/P95 自动汇总 | 满 10 条请求后日志 | `[latency-summary] {"requests":10,...,"vad_latency_ms":{"p50":297.0,"p95":781.0,"min":94.0,"max":781.0,"mean":396.9}}`（均为 VAD 空识别样本，非真实人声端到端） | ✅ |
| 真机进程内存/线程 | 启动后、约 2.5 分钟、约 4 分钟采样 | 启动瞬时 WS ~153 MB / 6 线程；空闲后稳定在 WS 78.6–79.0 MB / 3 线程（旧进程长时间空闲 65–79 MB / 2 线程） | 🟡 短时观测，长时待测 |
| 真机异常复现与恢复 | 重启助手后 15 秒无 PCM → 重启音箱后恢复 | 新代码检测到 `total=0 bytes`；重启音箱后抓流与助手均恢复 | ✅（记录固件侧限制） |
| 并发：音频生产者/消费者 | `test_concurrency.py` | 100 帧、有界队列 4，接收+剩余+丢弃=100 | 🟡 单元 |
| 并发/soak：延迟统计 | `test_concurrency.py` | 2000 条样本，`max_samples=25`，文件 requests=2000，<5s | 🟡 单元 |
| 并发/soak：VAD 空闲 | `test_concurrency.py` | 5000 帧空闲，不误触发、不累积 frames/preroll | 🟡 单元 |
| 连续两条云指令 | `test_concurrency.py` | 两条均被直连处理、音量恢复 5、无吞指令 | 🟡 单元 |
| 音频停顿分类 | `test_concurrency.py` | 无数据→`no_data` 不重启；有数据后停顿→`restart` | 🟡 单元 |
| 状态机/静音测试 | `test_hybrid_state_machine.py`（7 项） | 云 ASR 静音/恢复、重同步、看门狗、Vosk 兜底 | 🟡 单元 |
| 延迟模块 | `test_latency.py`（3 项） | 百分位、汇总、阶段与文件写入 | 🟡 单元 |
| LLM HTTP 客户端 | `test_llm_client.py`（5 项，本地 HTTP 服务） | Keep-Alive 复用、SSE、取消丢脏连接、HTTP 错误 | 🟡 本地集成 |
| 语音流水线 | `test_voice_pipeline.py`（17 项） | VAD 边界/噪声/短语音、首块/取消、打断轮询、追问/联网路由、流式取消/部分失败、音频预处理 | 🟡 单元 |
| HA 与 Claude 逻辑 | `test_ha_agent.py`（7 项，mock） | HA 校验成功/未确认/危险域拒绝/直连空调；agent 标记隔离/完成/超时 | 🟡 单元 |

## 2. 真机功能验收清单（需人工在音箱旁确认）

| # | 测试步骤 | 预期 | 本次状态 |
| --- | --- | --- | --- |
| 1 | 对音箱说“小爱同学，现在几点” | 走原厂小米云回答，日志无本地拦截 | ⬜ |
| 2 | 说“小爱同学，请帮我介绍一下你自己” | 日志出现 `[asr] rid=`、`[latency]`、`[llm]`、`[ha-tts] sent`；音箱朗读 DeepSeek 回复，音量恢复 5 | ⬜ |
| 3 | 说“小爱同学，进入AI模式”，再问一个普通问题 | 进入 AI 模式，问题走 DeepSeek；说“退出AI模式”恢复云端 | ⬜ |
| 4 | 让助手长回答，播放中说“小爱同学，停一下” | 播放立即停止，音量恢复，历史保留 | ⬜ |
| 5 | 播放 DeepSeek 长回答时直接说“小爱同学，关闭空调”（或只读查询“空调现在多少度”） | 当前播放被打断，新指令被排队执行，不吞指令 | ⬜ |
| 6 | 回答结束后 45 秒内说“那它呢 / 为什么 / 再详细一点” | 自动继续走 DeepSeek，无需“请” | ⬜ |
| 7 | 问知识题与实时题各一条（如“光速是多少” vs “今天天气怎么样”） | 知识题不带联网工具；实时题出现 `[llm-tool] web_search`/`fetch_url` | ⬜ |
| 8 | 只读查询“小爱同学，查询一下空调现在多少度” | 本地快路径或 HA 查询成功，朗读温湿度/状态 | ⬜ |
| 9 | 经确认后做一次 HA 开关/调温（如“关闭空调”） | 服务调用成功，日志/回复为“已执行…”；若状态未变化则回复“已提交…暂未确认” | ⬜（未擅自触发执行器） |
| 10 | 说“小爱同学，请把任务派发给 agent，帮我查一下明天上海的天气” | 朗读确认语，目标 Claude 会话收到带任务标记的消息，最终回复被朗读 | ⬜ |
| 11 | 连续运行 ≥30 分钟，偶尔说话/打断 | 日志有 `[latency-summary]` P50/P95；进程不崩、线程数稳定、内存无明显持续增长 | ⬜ |
| 12 | 人为断开/重连或让音频流异常（可选） | 曾收流后停顿→进程退出并重启；从未收流→只警告一次；必要时重启音箱恢复 | ⬜ |
| 13 | 查看 `--latency-report` 输出 | 显示 requests 与 P50/P95 指标 | ⬜ |

## 3. 保留但本版本未改动/未复测的功能

| 功能 | 状态 | 说明 |
| --- | --- | --- |
| UART dump / flash 补丁 1–4 / task256 补丁 / 内置 app 注入 | 🛑 未改动 | 本版本未触碰固件、Flash 或 NuttX 补丁代码；沿用既有文档与历史验证 |
| `l05c_voice_assistant.py` 本地语音助手 | 🛑 未改动 | 保留原功能与文档 |
| `l05c_capture.py` | 🟡 已改+真机抓流 | 增加监听最大字节保护；真机 5 秒抓流通过 |
| 原有混合助手云端兜底 / 直连空调 / 播放文本 TTS | ✅ 代码保留 + 单元覆盖 | 真机语音链路待第 2 节人工复测 |

## 4. 测试命令

```powershell
python -m compileall -q scripts tests
python -m unittest discover -s tests -q
python scripts/l05c_hybrid_assistant.py --config config/hybrid_config.json --latency-report
```
