# 常见故障排查与救砖

## A. 串口 / 刷写阶段

| 现象 | 可能原因 | 解决办法 |
| --- | --- | --- |
| 打不开 `COM5` / 找不到串口 | 驱动未装、线松动、被其他串口助手占用 | 装 WCH CH341SER 驱动；换 USB 口；关闭占用串口的软件（串口一次只能一个进程打开） |
| 脚本一直 `Waiting for BootROM SYNC` | 音箱没断电重启、TX/RX 接反、未共地、电平不对 | 先给音箱断电，运行脚本后再上电；检查 CH340 RX↔TX0、TX↔RX0、GND↔地；确认 3.3V TTL |
| 启动日志乱码 | 波特率不对或接触不良 | 确认 921600 8N1；检查地线；缩短杜邦线 |
| `COM5` 能连但收发无响应 | CH340 供电/电平跳线错误 | 跳到 3.3V；不要由 CH340 给主板上电 |
| `Cannot determine flash read base` | programmer 没加载成功或读基址异常 | 看日志里是否有 CODE_INFO/CODE/RUN 成功；确认 payload 路径正确；断电重试 |
| `BULK_READ timeout` / 读取中断 | 串口干扰或 programmer 超时 | 脚本会自动重试与 resync；用 `--offset <已读字节> --resume` 续传（需保留未完成的输出文件） |
| Windows 控制台报 `UnicodeEncodeError: 'gbk'` 等 | 启动日志含非 UTF-8 字节 | 设置 `PYTHONIOENCODING=utf-8`，或重定向到文件 |
| `ModuleNotFoundError: serial` / `No module named pyserial` | 当前 Python 环境没装 pyserial | `pip install -r requirements.txt`；使用 `uv` 时加 `--with pyserial` |

## B. 写入与启动

| 现象 | 可能原因 | 解决办法 |
| --- | --- | --- |
| `Device block does not match ... aborting` | 设备 flash 与本地参考镜像不一致（版本不同/已经打过其他补丁/备份不对应） | **不要强行跳过**；重新 dump 当前 flash 确认版本与已有补丁状态；按补丁顺序构建正确的参考镜像；确认是 1.68.2 |
| `original patch bytes not found in backup` | 备份不是本固件版本或已被改过 | 用原始未修改的备份；核对 SHA-256 |
| ERASE/BURN 无 ACK 或报错 | 串口中断、地址/CRC 不对、programmer 状态异常 | 检查日志中 0x61/0x62 帧；断电重来；确认 programmer 仍在运行 |
| 写入后 readback mismatch | 写入过程中断/干扰/块异常 | 不要反复盲写；重新读取该块确认；恢复原始块或重新写入；必要时用备份整块恢复 |
| 补丁后设备卡住，串口不停输出 `BE 50 ... 00 00 01` | 先发了 `SYS REBOOT` 再在 bootloader 发 FLASH_BOOT，进入了 BootROM SYNC 循环（**不是变砖**） | **救砖**：重新运行脚本握手（收到 SYNC 阶段 2 `0x02`）→ 加载 programmer → 在 programmer 模式下发送 `SYS FLASH_BOOT`（`BE 00 seq 01 F3 cs`）；或者直接断电重新上电冷启动 |
| 重启后仍需登录 / 没有 `ap>` | 登录补丁没写入成功、写错偏移、不是 1.68.2 | 串口重新 dump `0x110000` 块检查 `0x1153CA` 是否为 `00 20 00 bf` |
| 设备启动异常/反复重启 | 写入了错误块或 flash 内容被破坏 | 使用 BootROM + programmer 重新写入原始 16 MiB 备份中对应的 32 KiB 块（或完整恢复）；不要慌，BootROM 通常总是可进的 |
| 设备断电后无串口输出 | 供电问题或 CH340 接线松脱 | 检查 12V 适配器、焊点、GND |

> 任何救砖操作的前提：你保留了原始 16 MiB 备份 `backup/flash_16mb.bin`，且知道如何用 BootROM SYNC + programmer 进行块写入。补丁脚本全部采用“读当前块 → 与本地参考比对 → 写 32 KiB → 双基址读回”的保守流程，务必保留这个习惯。

## C. telnet 与无串口控制

| 现象 | 可能原因 | 解决办法 |
| --- | --- | --- |
| 连接 23 端口被拒绝 / 超时 | 还没启动完成、IP 变了、telnetd 补丁没生效 | 重启后等约 12 秒再试；在路由/串口确认设备 IP；检查 rcS 中是否为 `    telnetd & `；等 30–40 秒服务稳定 |
| telnet 能连，但 `hello` 报 `command not found` | 任务槽满（内置 app spawn 失败后回退 shell 命令表） | 运行 `python scripts/l05c_telnet.py <ip> --reclaim-slots "hello"`；或手动 `kill -9` 掉 `mico_statpoint` / `sp_nxreq` / `statpoint` |
| 助手报 `Vosk model not found` / `No module named vosk` | 未安装语音依赖或未下载模型 | `uv run --no-project --with vosk python ...`；按 [local-voice-assistant.md](local-voice-assistant.md) 下载模型到 `models/vosk-model-small-cn-0.22` |
| 助手听不到/总是误触发 | VAD 阈值与当前环境底噪不匹配 | 先用 `--transcribe-file` 检查采集到的 WAV；安静环境底噪约 15–25，阈值默认 45，可调 `--threshold`；夜间/小音量可加 `--volume 5` |
| 说“小爱同学”时本地和云端同时回答 | 小爱云端 `mico_aivs` 仍在监听同一个唤醒词 | 使用 `--wake 本地助手`（或“你好小爱”“小爱小爱”）等不触发云端的唤醒词 |
| 助手回复没有声音或音量不对 | `aivsproxy lplayer` 播放的是 `/data/local_wav.wav`；媒体音量可能被调低 | 确认上传文件大小一致；先发 `aivsproxy volume 20` 再试；也可改 `--backend mstc` 使用 `MSTC_WAVPlay` |
| `nsh: xxx: pthread_create failed: 16` | 同上，128 任务槽已满（EBUSY=16） | 同上；若是刚重启，等 30–40 秒让服务启动完再操作 |
| `kill <pid>` 提示用法错误 | 该 NSH 的 kill 需要显式信号 | 用 `kill -9 <pid>` |
| `kill: no such task: <pid>` | 任务已退出或 PID 填错 | 用 `ps` 重新确认 PID |
| 重启后 `uorb_wifi_recorder` 不工作 | `unlock`/`type` 属性运行时丢失 | 重新 `setprop uorb_wifi_recorder.unlock true`、`setprop uorb_wifi_recorder.type wifi` |
| `source /etc/init.d/rcS` 输出一堆 `pthread_create failed: 16` | 任务槽满 + rcS 内大量 `&` 后台任务 | 不要靠 source rcS 来启动服务；先释放槽位；开机时 rcS 由 init 正常执行 |
| 执行 `sleep 1 &` 也报 pthread_create failed: 16 | 任务槽满，与具体命令无关 | 释放槽位 |

## D. 音频抓取

| 现象 | 可能原因 | 解决办法 |
| --- | --- | --- |
| `no connection from speaker within 10s` | 回调 IP 选错（VPN/Tailscale/多网卡）；Windows 防火墙拦截入站 19000；音箱和 PC 不在互通网络；`wifi_recorder` 没启动成功 | 加 `--pc-ip <PC局域网IP>`；放行 Windows 防火墙 TCP 19000；先 `--reclaim-slots` 再试；检查日志中 `wifi_recorder [pid:100]` 是否真的启动 |
| 连上了但没有 PCM 数据 / 数据为空 | 没设 `uorb_wifi_recorder.unlock=true`；`uorb_wifi_recorder` 启动失败；任务槽不足 | 确认脚本日志中两个 app 都打印了 `[pid:100]`；手动 `getprop uorb_wifi_recorder.unlock` 应为 `true`；先回收槽位 |
| 抓到的全是底噪 | 测试时环境安静/没说话 | 看每秒 RMS；说话时 ch1/ch2 RMS 会明显上升；用 WAV 播放确认 |
| 抓取时长比 `--seconds` 短一点 | 连接建立到开始计时/数据到达有短暂延迟 | 正常现象；需要精确时长可适当加大 `--seconds` 或按原始字节数截取 |
| 抓完后 `ps` 里还有 `wifi_recorder` 或 `pt-0x...` | 清理时 PID 匹配错误或只杀了主任务 | 用 `scripts/l05c_telnet.py` 查 `ps`，按 GROUP 找到线程并 `kill -9`；脚本已修复 `uorb_` 前缀误匹配问题 |
| `nxrecorder` 录音后设备重启 | 直接操作 `/dev/audio/pcm0c` 触发 HardFault | 不要用 `nxrecorder`/`recordraw` 直接操作硬件 PCM 设备；改用 `wifi_recorder` + `uorb_wifi_recorder`；设备一般会自动看门狗重启回 Shell |

## E. 环境与工具

| 现象 | 解决办法 |
| --- | --- |
| `uv run --no-project` 下缺 pyserial | `uv run --no-project --with pyserial python scripts/xxx.py ...` |
| PowerShell 中 `$_` / 引号被 bash 吃掉 | 使用项目脚本参数，避免复杂内联 PowerShell；或写成 `.ps1` 文件 |
| 终端 GBK 编码报错 | `$env:PYTHONIOENCODING="utf-8"`（PowerShell）或 `export PYTHONIOENCODING=utf-8` |
| 端口 19000 被占用 | 换 `--tcp-port 19001`（脚本会同时传给音箱端 `wifi_recorder`） |
| 脚本找不到 `tools/bestool-py/payload/programmer2001.bin` | 按 README 克隆 `fantomgs/bestool-py` 到 `tools/bestool-py`，或用 `--blob` 指定实际路径 |

## F. 如何读出设备当前状态做判断

- 查看版本/型号：`cat /proc/version`、`getprop model`
- 查看 rcS 实际内容：`cat /etc/init.d/rcS`
- 查看任务：`ps`（统计行数判断 128 上限）
- 查看/设置属性：`getprop <name>`、`setprop <name> <value>`
- 读取内存字节（shell 内建，任务满时也可用）：`mb <hex-addr> <hex-count>`，例如 `mb 212034 40`
- 查看 flash 块：通过串口脚本读回（`xiaoai_patch_*.py` 在写前都会做这一步并打印）
