# 无串口控制与 128 任务槽问题（`command not found` / `pthread_create failed: 16`）

> 后续进展：2026-12-23 已通过补丁把任务表上限从 128 扩到 256，并修复了同时出现的 procfs `/proc` 128 项 PID 缓存断言崩溃；详见 [task-slots-and-builtin-apps.md](task-slots-and-builtin-apps.md)。本文保留当时在 128 槽限制下的排查与运行时回收方案作为背景。

## 1. 目标与安全警告

用户希望日常使用完全摆脱串口线（不可能一直焊着 CH340）。补丁 3 让设备开机自动启动 `telnetd`，重启后约 12 秒即可通过局域网访问 NuttShell `ap>` root Shell。

> ⚠️ **安全警告**：该 telnetd 是固件自带的，**没有任何认证**。局域网内任何设备都能连 23 端口获得 root 控制。请确保它只在可信内网可达，不要在路由器上做公网端口转发；有条件时放入隔离 IoT VLAN 或限制源 IP。不使用时可以恢复 `0x668000` 块或把 rcS 行改回注释。

## 2. 现象：telnet 下 shell 能用，但内置程序全挂

telnet 连上后提示符是 `ap>`，部分命令正常：

```text
ap> echo hi
hi
ap> ps
(输出 128 行任务列表...)
ap> set PATH /bin
ap> env
... PATH=/bin ...
```

但所有**内置 app**（`hello`、`getprop`、`setprop`、`wifi_recorder`、`uorb_wifi_recorder`、`source /etc/init.d/rcS` 里的 `&` 行等）都会失败：

```text
ap> hello
nsh: hello: command not found

ap> hello &
nsh: hello: pthread_create failed: 16

ap> uorb_wifi_recorder type wifi
nsh: uorb_wifi_recorder: command not found

ap> sleep 1 &
nsh: sleep: pthread_create failed: 16
```

关键对比：

- `help` 能列出 `Builtin Apps:`（说明内置 app 表可见）；
- `ls -l /bin/hello` 显示 `---x--x--x 0 /bin/hello`（binfs 挂载正常）；
- **串口 Shell 里同样的 `hello` 能正常输出 `Hello, World!!`**，背景 `sleep 2 &`、`wifi_recorder ... &` 也都能跑。

说明问题不是缺权限、不是 PATH、也不是二进制不存在，而是 **telnet 会话上下文里创建任务/线程失败**。

## 3. 根因定位

### 3.1 `ps` 恰好 128 行

在 telnet 里执行 `ps` 并数行数：

```text
rows = 128
unique pids = 128
```

NuttX 的 `CONFIG_MAX_TASKS` 是 **128**。这 128 行里包含大量 BES 常驻线程、小米服务线程（约 121 个）、以及我们加入的：

- `Telnet daemon`
- `telnet_io`（Kthread）
- `Telnet session`（每个 telnet 连接一个 Task）
- 之前测试残留的 `wifi_recorder` 任务及其发送 pthread（同一个 GROUP）

基础系统长期占用约 124 个任务槽，task 表已经满了。

### 3.2 错误码 16 是 `EBUSY`，来自任务表满

为了确认，我们利用 NSH **shell 内建命令 `mb`**（即使任务表满也能工作）直接读取运行中的 RAM 代码：

```text
ap> mb 212034 40
  0x212034 = 0x2d
  0x212035 = 0xe9
  ...
```

`mb` 按字节打印十六进制内存。把读回的字节保存后，用 capstone 以 Thumb 反汇编（基址 `0x00212034`）。结合静态分析可知：

- NSH 背景任务/线程创建调用的是 flash thunk `0x2C4DB688` → 跳转到运行在 RAM 的地址 **`0x00212034`**（`pthread_create` 实现；注意**运行中的 RAM 代码与 flash 镜像同偏移的字节不同**，必须以 `mb` 读到的为准）。
- `pthread_create`（`0x00212034`）内部调用 `0x00214C6C` → `0x00214B28`。后者遍历一个 **128 项的 TCB 槽位表**：
  - 全局表基址 `0x3400FFEC`，每项 12 字节（`0xC`），共 `0x80` 项，到 `0x340105EC` 结束；
  - 从全局 next-id 指针（`0x3400FFE0`）递增取模 `0x80`，检查 `[table + idx*12]` 是否为 0（空闲）；
  - 遍历 128 次都没找到空闲槽 → 返回失败；
- `pthread_create` 在收到该失败后把返回值统一映射为 **`0x10`（16 = `EBUSY`）** 返回，所以 NSH 打印 `pthread_create failed: 16`。

### 3.3 为什么内置 app 报的是 `command not found`

反汇编 NSH 代码（VA `0x2C111E18` 起的解析执行主函数）可以看到：

1. 尝试执行内置 app：调用 `0x2C115954` → `0x2C1088E0`；
2. `0x2C1088E0` 先调用 `builtin_isavail`（`0x2C0E7A22`）在内置 app 表（count `0x2C5540E4`、base `0x2C5540E8`，16 字节/项）里查名字，然后设置 `posix_spawn` 属性并调用 `0x2C0E00B8`，失败时还会尝试直接按入口函数 spawn 的 fallback（thunk `0x2C4DC7A8`）；
3. 这些 spawn 都需要任务槽，表满时失败并返回错误，但该路径没有把错误信息打到终端；
4. NSH 接着回退到 **shell 内建命令表**（VA `0x2C557DE4`，62 项，16 字节/项 `{name, handler, min_args, max_args}`）查找；`hello` 等不在其中，于是调用默认 handler（`0x2C112A94`）打印：

```text
nsh: hello: command not found
```

也就是说：**`command not found` 是内置 spawn 失败的次生现象，不是真的找不到命令**。背景 `&` 路径先创建 pthread 包装线程，所以直接暴露 `pthread_create failed: 16`。

### 3.4 实验验证

1. 杀掉早期测试残留的 `wifi_recorder` 任务（`kill -9 <pid>`）后，`ps` 变为 127 行（1 个空闲槽）；
2. 立刻在 telnet 里执行：

```text
ap> hello
Hello, World!!
ap> getprop model
L05C
ap> echo hi &
hi
echo [14334:100]
```

全部成功，证明根因就是任务槽耗尽。

## 4. 解决方案：按需回收非关键任务槽

系统常驻服务占了绝大多数槽位，但其中一些对本地音频抓取没有必要。我们选择停掉小米的统计上报服务 `mico_statpoint` 组，共 3 个任务：

| PID 示例 | 任务名 | 类型 | 说明 |
| --- | --- | --- | --- |
| 90 | `mico_statpoint` | Task | 统计服务主任务 |
| 91 | `sp_nxreq` | pthread | 统计服务请求线程（GROUP 90） |
| 92 | `statpoint` | pthread | 统计服务线程（GROUP 90） |

实测 `kill -9 91`、`kill -9 92`、`kill -9 90` 后，`ps` 从 127 行（含当前 telnet session）降到 124 行，空闲槽从 1 增加到 4；`mediaserver`、`mico_aivs`、`mico_iot`、`miio_client` 等均正常运行，音箱功能与抓流不受影响。之后抓取所需资源：

- `wifi_recorder` 主任务（1 槽）
- `wifi_recorder` 的发送 pthread（1 槽，与主任务同 GROUP）
- `uorb_wifi_recorder` 任务/线程（1–2 槽）
- 背景 `&` 的临时 pthread（启动后退出）

4 个空闲槽足够完成 `wifi_recorder` + `uorb_wifi_recorder` 启动、抓取与停止清理。

### 自动回收脚本

`scripts/l05c_telnet.py --reclaim-slots` 与 `scripts/l05c_capture.py` 已经自动化：

- 用 `ps` 统计行数，计算 `free = 128 - used`；
- 如果 `free < 5`，按任务名从 `ps` 输出中匹配 `mico_statpoint`、`sp_nxreq`、`statpoint`，逐个 `kill -9`；
- 如果仍 `free < 4`，再退而停止 `mico_memory_monitor` / `mico_memory_manager` 释放额外槽位（兜底）；
- 抓取前还会清理残留的 `wifi_recorder` 主任务及其同 GROUP 的发送线程、残留 `uorb_wifi_recorder`。

> 这些 kill 是**运行时**操作，重启后 `mico_statpoint` 会随 rcS 再次启动，需要重新执行。脚本每次运行会自动处理。若想永久移除，可使用补丁 4 `scripts/xiaoai_patch_hardening.py`：它把 rcS 中 `    mico_statpoint &\n`（`0x66A061` 起，'m' 在 `0x66A065`）注释为 `    #ico_statpoint &\n`，开机不再启动统计服务，永久省下 3 个槽位（本项目最终设备已打上该补丁；脚本里的运行时 kill 逻辑仍保留作为未打补丁设备/兜底）。

## 5. 重启后的时序坑

- 发送 `reboot` 后，实测 **约 12.8 秒** telnet 端口（23）就能重新连上并给出 `ap>`；
- 但此时启动脚本还在陆续拉起系统服务：曾观察到刚连上时 `ps` 只有 **112 行（free=16）**，几秒内服务线程快速创建，很快就涨到 128 行满；
- 如果在这段“爬坡期”就启动 `wifi_recorder &`，可能在执行 `pthread_create` 的瞬间恰好表满，报 `pthread_create failed: 16`，并且 PC 端 `wifi_recorder` 连接也建立不起来；
- 解决：**等 30–40 秒让任务数稳定**。`scripts/l05c_capture.py` 会轮询 `ps`，直到 `used >= 120` 且连续两次（间隔 2 秒）不变才开始；在已运行的设备上只多花约 3 秒。

## 6. 其他相关细节

- **`uorb_wifi_recorder` 的属性是运行时的**：重启后 `getprop uorb_wifi_recorder.unlock` 为空，需要重新 `setprop uorb_wifi_recorder.unlock true` 和 `setprop uorb_wifi_recorder.type wifi`（脚本自动完成）。
- **`kill` 语法**：该 NSH 的 `kill` 必须带信号参数（如 `kill -9 <pid>`），`kill <pid>` 会报缺参数/用法错误；`kill -9` 不存在的 pid 会提示 `nsh: kill: no such task: <pid>`。
- **kill 主任务与 pthread**：只杀 `wifi_recorder` 主任务后，同组 pthread 可能残留；先杀同 GROUP 的线程再杀主任务最干净。判断方法：`ps` 每行前两列是 `PID GROUP`，线程行的 GROUP 等于主任务 PID。
- **telnetd 的输出**：提示符带 ANSI 序列（`ap> \x1b[K`），每次响应可能出现重复提示符；行尾是 `\r\n` 或 `\r`；脚本已做 drain 和提示符匹配处理。
- **为什么 `set PATH /bin` 没用**：PATH 只影响传统的可执行文件查找路径，内置 app 走的是内置表和 spawn 路径，不是 PATH 的问题。

## 7. 复现命令

```bash
# 查看任务槽使用；必要时自动回收
python scripts/l05c_telnet.py <speaker-ip> --reclaim-slots "ps" "getprop model" "hello"

# 交互式
python scripts/l05c_telnet.py <speaker-ip> -i
```

如果内置程序仍报错，先在 telnet 里手动确认：

```text
ap> ps
ap> kill -9 <mico_statpoint 组 PID>
ap> hello
```
