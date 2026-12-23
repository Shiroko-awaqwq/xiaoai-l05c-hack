# 四个持久补丁：登录绕过、禁用 OTA、开机 telnetd、任务槽与 OTA 残余路径加固

所有补丁都只修改 32 KiB 的 flash 块，脚本在写入前会核对设备当前块与本地参考镜像，写入后双基址读回逐字节校验。补丁按以下顺序叠加：

```text
原始 1.68.2 备份
  └─ xiaoai_patch_login.py        → flash 0x1153CA: 00 f0 bf f8 → 00 20 00 bf
       └─ xiaoai_patch_ota_disable.py → flash 0x66A07A: 'm' → '#'
            └─ xiaoai_patch_telnetd.py → flash 0x66A076..0x66A084: "    #ico_ota &\n" → "    telnetd & \n"
                 └─ xiaoai_patch_hardening.py
                      ├─ flash 0x66A065: 'm' → '#'  ("    mico_statpoint &\n" 变注释，永久省 3 个任务槽)
                      └─ flash 0x16B1A8: 7f b5 00 23 → 00 20 70 47  (upgrade_proxy_send_check_start 直接 return 0)
```

> 如果设备已在上一个补丁状态且对应块已经写入，脚本是幂等的（检测到已打补丁会提示并退出，不重复擦写）。
>
> 后续还有两个不在上述 32 KiB UART 流程中的离线补丁：把任务槽上限扩到 256（含 procfs 修复）和向内置 app 表注入自定义程序，见 [task-slots-and-builtin-apps.md](task-slots-and-builtin-apps.md)。

## 1. 持久绕过 NSH 登录检查

### 现象与目标

原始固件在串口控制台启动 NuttX Shell 前会进入登录验证流程（NuttX `nsh_session` 的登录检查）。我们希望每次开机都直接进入 `ap> ` Shell，无需输入凭据，而且掉电/重启后依然有效。

### 逆向定位

- `nsh_session` 函数运行地址：VA `0x2C1153B4`（flash 偏移 `0x1153B4`）。
- 在该函数中，flash 偏移 **`0x1153CA`** 处有一条跳转到登录检查子程序的 `bl` 指令：

```text
原始字节 (0x1153CA): 00 f0 bf f8   ; bl #0x2c11554c
补丁字节            : 00 20 00 bf   ; movs r0, #0 ; nop
```

把返回值寄存器 `r0` 强行置 0（表示“无需登录/验证通过”），并 NOP 掉后面的指令流，从而跳过登录检查，直接进入 Shell 提示符。

- 提示符字符串 `ap> ` 位于 VA `0x2C557784`。
- 该补丁作用于 flash 块 `[0x110000, 0x118000)`（32 KiB），脚本 `scripts/xiaoai_patch_login.py`：
  - 要求本地备份 `backup/flash_16mb.bin` 在 `0x1153CA` 处严格等于 `00 f0 bf f8`；
  - 构造 patch 后的块并写入设备；
  - 读回验证补丁 4 字节；
  - 生成本地参考镜像 `backup/flash_16mb_login.bin`（SHA-256 `de839da0cc37ce1b9ec1b1d22972050da15e22ed1d233e23f7bedd410697c7ab`）。

### 验证

写入后冷重启/重新上电，串口启动日志后直接出现 `ap> `，不再要求登录；多次 `reboot` 和一次 HardFault 自动重启后依然生效。

> 说明：该补丁同时影响所有调用 `nsh_session` 的 Shell 会话（包括后文 telnetd 会话），因此 telnetd 连接后也直接得到 `ap>` 提示符。

## 2. 持久关闭自动更新（`mico_ota`）

### rcS 在 flash 中的位置

L05C 的 `/etc/init.d/rcS` 位于 romfs 中，flash 偏移约 **`0x669D68`** 起（只读 romfs，启动时挂载为 `/etc`）。原始内容（节选，完整见下方）在正常启动分支末尾有：

```sh
if [ ! -d /data/factest ]; then
    mediaserver &
    mico_aivs &
    mico_alarm &
    mico_misc &
    micoams &
    micoplayer &
    mible_mesh_common_bt &
    mico_ir_agent &
bta &
mico_memory_monitor &
    mico_log &
    mico_statpoint &
    mico_ota &
fi
```

- `    mico_ota &\n` 这行从 flash 偏移 **`0x66A076`** 开始，长度 15 字节；
- 字母 `m` 位于偏移 **`0x66A07A`**。

### 补丁

`scripts/xiaoai_patch_ota_disable.py` 把 `0x66A07A` 的 `m`（`0x6D`）改成 `#`（`0x23`），该行变成：

```sh
    #ico_ota &
```

即变成 shell 注释。文件大小、换行和偏移完全不变，只改 1 个字节，作用于 32 KiB 块 `[0x668000, 0x670000)`。脚本要求备份中原始上下文是 `mico_ota &`，并且本地基准镜像包含登录补丁，生成的参考镜像 `backup/flash_16mb_login_otaoff.bin` SHA-256 为 `ff2d1885bafaebd7959f324dcc2b0d58c713cd9c19eb972bef1b48003621cbea`。

### `mico_ota` 行为分析（为什么禁用它是安全的）

通过内置 app 表与反汇编确认：

- `mico_ota` 主函数入口 VA `0x2C16B340`（在 builtin app 表中可查到）。
- 它是一个守护循环：大约每 60 秒醒来一次，打印 `[nx]: check ota`。
- 检查本地时间是否落在 **02:45–03:15** 窗口：逻辑形如 `((now + 28800) % 86400 - 9900) < 1800`（`28800` 为 UTC+8 偏移，`9900` 为 02:45 的秒数，`1800` 为 30 分钟）。
- 还经过一个按天判断的函数（VA 约 `0x16A99C`）和属性 `persist.ota.looptest`。
- 条件满足时调用 `0x16B1A8("mico_ota", 1)`（`upgrade_proxy_send_check_start`）去云端检查升级。

因此在 rcS 中注释掉 `mico_ota &` 后：开机 `ps` 中不再出现 `mico_ota`，`/data/ota_status` 不再增长，静默定时检查/自动更新路径被关闭。

### 残余的手动升级路径（已被补丁 4 封堵）

分析 `mico_aivs` 时发现：当用户在语音/App 侧确认升级提示（播放 `upgrade_now.opus` 之后），`mico_aivs` 在 VA 约 `0x251DBE` 也会调用 `0x16B1A8("ThreadUtil::handleMessage", 0)` 发起升级检查。两条路径（`mico_ota` 与 `mico_aivs`）最终都汇聚到 VA `0x2C16B1A8` 的 `upgrade_proxy_send_check_start`。

- ✅ 补丁 2 持久禁用 **静默自动更新守护进程**（最大的变数）；
- ✅ 补丁 4 直接把 `upgrade_proxy_send_check_start` 入口改为 `movs r0,#0; bx lr`（返回 0），使 `mico_ota` 和 `mico_aivs` 的所有调用都变成 no-op，**手动确认升级路径也一并封堵**，详见下文第 4 节。

### 验证

`reboot` 后通过串口/telnet 执行：

```text
ps                  # 列表中无 mico_ota；mediaserver / mico_aivs / miio_client 等正常
cat /etc/init.d/rcS # 正常分支末尾为 "    #ico_ota &"
```

## 3. 开机自动启动 `telnetd`（无串口 root Shell）

### 思路

L05C 固件**本来就自带** `telnetd` 内置 app，而且 rcS 的工厂测试分支（`if [ -d /data/factest ]`）中已经会执行 `telnetd &`；只是正常分支没有启动它。只要在正常分支里调用它，就无需添加任何新二进制。

### 补丁

在已禁用 OTA 的镜像上，原来那 15 字节行是：

```text
    #ico_ota &\n
```

把它替换成**等长的 15 字节**：

```text
    telnetd & \n
```

这样不会改变 romfs 布局或文件大小，只改 `0x66A076` 起 15 个字节（仍位于 32 KiB 块 `[0x668000, 0x670000)`）。补丁脚本 `scripts/xiaoai_patch_telnetd.py` 验证旧行、写入、双基址读回校验，然后**在 programmer 模式发送 SYS FLASH_BOOT**直接启动固件，无需手动断电。

生成的参考镜像 `backup/flash_16mb_login_otaoff_telnet.bin` SHA-256 为 `45540c7973b8181c0882f11e5faa737f1fff941c8b99621e907ace31d1904a47`。

### 补丁后的完整 rcS 文本（普通分支关键内容）

原始 rcS（`0x669D68` 起，节选到 `fi` 结束）：

```sh
set +e
set TZ Asia/Shanghai
uname -a > /dev/syslog
  mount -t tmpfs /tmp
mount -t binfs /bin
if [ ! -d /data/mico ]; then
mkdir /data/mico
fi
kvdbd &
usleep 10
  uorb start &
  usrsock &
if [ ! -d /data/factest ]; then
setprop persist.fluorided.disable 0
setprop persist.bta.disable 0
mico_fluorided &
bta -n
fi
if [ ! -d /data/factest ]; then
zblue 0
else
zblue
fi
set_model
ifup wlan0
if [ -d /data/factest ]; then
    setlogmask e &
    MSTC_KeyTestStart &
    telnetd &
else
    setlogmask i &
    miio_client -n 128 &
    mico_iot &
fi
if [ ! -d /data/factest ]; then
    mediaserver &
    mico_aivs &
    mico_alarm &
    mico_misc &
    micoams &
    micoplayer &
    mible_mesh_common_bt &
    mico_ir_agent &
bta &
mico_memory_monitor &
    mico_log &
    mico_statpoint &
    telnetd &
fi
```

上面的 `telnetd &` 行在原始固件中是 `    mico_ota &`；补丁 2 先将 `m` 改为 `#`（`    #ico_ota &`），补丁 3 再把整行 15 字节替换为 `    telnetd & ` + 换行（注意 `&` 后有一个空格再换行，补齐长度）。三行严格等长，romfs 大小不变。补丁 4 随后把上方的 `    mico_statpoint &` 改为 `    #ico_statpoint &`（同样只改一个字节）。

### 验证与安全提醒

- 重启后约 12 秒，`192.168.x.x:23` 即可连上 NuttShell `ap>`，无需登录。
- 这是**无认证的 root 权限 Shell**：能做 `reboot`、`kill`、`setprop`、读写 `/data` 等。请仅在内网使用，**不要在路由器做公网端口映射**，最好放在隔离 IoT VLAN 或用防火墙限制源 IP。不用时可用备份镜像恢复 `0x668000` 块。
- 如果只是想以后远程调试，也可以把 `telnetd &` 换回 `#ico_ota &`（或保留禁 OTA 的 `#ico_ota &`）来关闭 telnetd。

## 4. 持久释放任务槽并封堵手动 OTA 残余路径

这一补丁包含两个互相独立的加固修改，由 `scripts/xiaoai_patch_hardening.py` 一起写入，分别落在两个 32 KiB 块中：

### 4.1 注释 `mico_statpoint` 自启动，永久省下 3 个任务槽

- rcS 中 `    mico_statpoint &\n` 位于 flash **`0x66A061`**，其中字母 `m` 位于 **`0x66A065`**（块 `[0x668000, 0x670000)`）。
- 将 `0x66A065` 的 `m`（`0x6D`）改为 `#`（`0x23`）：

```text
原始字节 (0x66A065): 6d   ; "    mico_statpoint &\n"
补丁字节            : 23   ; "    #ico_statpoint &\n"
```

- 这行变成 shell 注释后，开机不再启动小米统计服务，`ps` 中不再出现同属一个 GROUP 的 3 个任务：`mico_statpoint`（Task）、`sp_nxreq`（pthread）、`statpoint`（pthread）。
- 之前只能每次重启后手动 `kill -9` 这 3 个任务来腾出槽位（见 [no-serial-telnet-and-task-slots.md](no-serial-telnet-and-task-slots.md)）；现在它们是永久不启动，`mediaserver`、`mico_aivs`、`miio_client` 等功能不受影响，纯 WiFi 抓流和内置 app 在开机后直接可用。
- 实测开机稳定后，带 telnet 会话时 `ps` 约 125 行（空闲 3 槽）；抓流脚本仍保留运行时清理逻辑作为兜底（例如必要时停止 `mico_memory_monitor` 组）。

### 4.2 让 `upgrade_proxy_send_check_start` 直接返回 0

- `upgrade_proxy_send_check_start` 函数入口 VA **`0x2C16B1A8`**，对应 flash 偏移 **`0x16B1A8`**（块 `[0x168000, 0x170000)`）。
- 扫描调用关系可见：
  - `mico_ota` 守护循环中有两处 `bl 0x2c16b1a8`（约 `0x16B3AA`、`0x16B408`）；
  - `mico_aivs` 在 `upgrade_now.opus` 播放后的 VA `0x251DBE` 处也有 `bl 0x2c16b1a8`；
  - 另有一处尾调用 `B.W 0x1B5C0C`。
- 把函数入口前 4 字节改为立即返回 0：

```text
原始字节 (0x16B1A8): 7f b5 00 23   ; push {r0-r6,lr} ; movs r3, #0
补丁字节            : 00 20 70 47   ; movs r0, #0 ; bx lr
```

- 调用方均能接受返回值 0（表示无需升级）或不使用返回值，因此等于把整个 OTA 检查起点从固件里“拔掉”：即使 `mico_ota` 或 `mico_aivs` 将来被其他路径拉起，也只会得到“检查未触发”的结果。
- 该函数体本身不再执行（入口第一字节就被替换），不要再指望从这条路径做任何升级操作；如需恢复，应同时写回两个块。

### 脚本、参考镜像与验证

- `scripts/xiaoai_patch_hardening.py` 默认以 `backup/flash_16mb_login_otaoff_telnet.bin` 为基准，生成参考镜像 `backup/flash_16mb_login_otaoff_telnet_hardened.bin`，其 SHA-256 为：

```text
6d5af7ebfa1f412c4d7c52bf415a7f748a437c9a335b5c986657202d917790e9
```

- 流程：核验两个旧字节 → 分别擦写 32 KiB 块 → 两个基址（`0x28000000` 与 `0x2C000000`）读回逐字节比较 → 在 programmer 模式发 `SYS FLASH_BOOT` 启动固件。
- 重启后通过纯 telnet 验证：
  - `ps` 中无 `mico_statpoint` / `sp_nxreq` / `statpoint` / `mico_ota`；`Telnet daemon` 与 `mico_aivs` 等正常；
  - `hello` 正常输出 `Hello, World!!`；
  - `l05c_capture.py --transport telnet --speaker-ip <ip> --seconds 3` 成功抓取约 96,000 B/s 的三通道 PCM，结束后无残留 `wifi_recorder` 任务。
- 说明：完整 16 MiB dump 的 SHA-256 会因 `/data` 分区在运行中持续变化而不同于本地参考镜像（本项目实测差异全部位于 `0x8EC000` 之后的动态数据区，代码与 romfs 区仅有上述两处补丁差异），属于正常现象；校验时应比较对应 32 KiB 块的字节或先屏蔽 `/data` 区。

## 5. 参考：L05C 内置 app 列表（`help` 输出）

通过 telnet/串口执行 `help` 可见（供其他研究者参考可用内置程序）：

```text
Builtin Apps:
  curl                  besphy                iperf
  mible_mesh_common_bt  MSTC_flash            MSTC_BMACRead
  MSTC_KeyTestStart     MSTC_WAVPlay          usrsock
  renew                 kvdbd                 spi
  aivsproxy             igmp                  MSTC_ExitFactory
  uorb_test_rpmsg       iperf2                nsh
  mico_ota              uorb_listener         MSTC_BMACWrite
  setlogmask            getprop               MSTC_RecordTestStart
  MSTC_WIFITestStop     ir_rx_test_raw        mico_misc
  uorb_wifi_recorder    zblue                 MSTC_SNRead
  set_model             MSTC_WIFITestStart    ir_rx_test
  wifi_recorder
```

> 注意：内置 app 表（`builtin_isavail` 使用的表）在 VA `0x2C5540E8`，表项 16 字节 `{name_ptr, priority, stacksize, main}`，数量在 `0x2C5540E4`（本机为 `0x5E` = 94 项，包含内部/隐藏项；`help` 只展示其中一部分）。`nsh`、`getprop`、`setprop` 等在不同上下文有不同入口：`getprop`/`setprop` 是内置 app，而 `ps`/`kill`/`echo`/`cat` 是 NSH shell 内建命令。这一点在后面的任务槽排查中非常关键。
