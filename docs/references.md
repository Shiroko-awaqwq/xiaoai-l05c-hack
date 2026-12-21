# 参考项目与致谢

本项目是站在上游开源社区的肩膀上完成的。以下项目/资料对我们理解 BES2300、UART 下载协议和小爱音箱改机提供了关键帮助：

## BES2300 / 小爱音箱改机

- **[fantomgs/bestool-py](https://github.com/fantomgs/bestool-py)**（MIT）
  - BES2300 UART 协议的 Python 实现；`payload/programmer2001.bin` 是加载到 BootROM 的 programmer 二进制来源（该 payload 版权归 BES，本仓库不附带，请从上游获取）。
  - 我们的 `scripts/xiaoai_dump.py` 在其协议基础上做了以下修正：写序号 8 位回绕、等待 BootROM 两阶段 SYNC、周期 resync、双基址探测与读回校验。
- **[Ralim/bestool](https://github.com/Ralim/bestool)**
  - Windows 版 BES2300 烧写工具；其 `Notes.md` 记录了 `0x50 SYNC`、`0x53 CODE_INFO`、`0x54 CODE`、`0x55 RUN`、`0x60 SECTOR_SIZE`、`0x61 ERASE_BURN_START`、`0x62 ERASE_BURN_DATA` 等命令的抓包分析，是理解 BES 刷写流程的起点。
- **[duhow/xiaoai-patch](https://github.com/duhow/xiaoai-patch)** 与 **[issue #19: Xiaoai Speaker Play - L05B](https://github.com/duhow/xiaoai-patch/issues/19)**
  - 小爱音箱 Play 系列（L05B 等）的登录绕过、固件分析与补丁思路参考。
- **[idootop/mi-gpt](https://github.com/idootop/mi-gpt)** 与 **[idootop/open-xiaoai](https://github.com/idootop/open-xiaoai)**
  - 本地 AI 语音接管 / 小爱音箱改造的社区灵感来源。我们在本项目开始时调研过这些一键方案，当时未覆盖 L05C（Play 增强版），因此选择了自行逆向 BES2300 + NuttX 的路线；其他型号用户可以优先查看这些项目的最新支持情况。

## 技术关键词

- BES2300 / best2001 SoC、BootROM SYNC、UART programmer
- NuttX RTOS（NSH Shell、binfs、builtin apps、uORB、任务槽 / TCB）
- 小爱音箱 Play 增强版 L05C（`MiAiSoundbox-L05C 1.68.2`）
- 3 通道 PCM（`media_pcm16_3ch`）、`wifi_recorder`、`uorb_wifi_recorder`

## 致谢声明

- 感谢上述项目的作者与社区贡献者公开协议分析、工具与踩坑记录，让后来者可以少走弯路。
- 本仓库中由本项目完成的脚本、文档与补丁经验同样以 MIT 许可证开放，欢迎自由使用、修改与再分发（请保留许可证与出处）。
- 本仓库**不包含**：
  - 小米固件镜像或完整 flash 转储（含个人设备凭据与厂商版权内容）；
  - `programmer2001.bin` 等 BES 版权二进制；
  - WCH CH340 驱动二进制。
- 如发现文档中的错误或适用于其他固件版本的补充，欢迎提交 Issue / PR。
