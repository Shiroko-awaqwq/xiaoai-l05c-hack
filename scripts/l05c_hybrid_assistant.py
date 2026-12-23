#!/usr/bin/env python3
"""Hybrid Xiaoai L05C assistant (keeps Xiaomi cloud for normal daily Q&A).

Behaviour:
  * Normal "小爱同学，现在几点" style queries stay on the stock Xiaomi cloud path.
  * "小爱同学，请……" runs one DeepSeek turn, then returns to normal cloud mode.
  * "小爱同学，进入AI模式" switches every later query to DeepSeek until
    "小爱同学，退出AI模式".  One-off "请" turns and AI-mode turns share one
    conversation history.
  * If the Xiaomi cloud reply is a "can't answer" fallback phrase, the same
    user query is sent to DeepSeek and the answer is spoken afterwards.
  * Local interruption never calls MiNA.player_stop / cloud pause.  It uses
    aivsproxy volume 0 + soundBoxCtl 24 ("退出小爱") on the speaker's local
    telnet console, then speaks via Xiaomi's native MIoT play-text action
    through Home Assistant (notify.send_message).

Run on the always-on Windows PC (needs vosk):
  uv run --no-project --with vosk python repo-public/scripts/l05c_hybrid_assistant.py \
      --config config/hybrid_config.json
"""
from __future__ import annotations

import argparse
import array
import collections
import difflib
import html
import json
import math
import os
import queue
import re
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
# When copied to xiaoai-l05c/scripts, l05c_telnet.py lives in repo-public/scripts.
for _candidate in (SCRIPT_DIR.parent / "repo-public" / "scripts",):
    if _candidate.is_dir() and str(_candidate) not in sys.path:
        sys.path.insert(0, str(_candidate))

from l05c_telnet import MAX_TASKS, TelnetConsole, ps_rows
from l05c_latency import LatencyTracker, load_report as load_latency_report
from l05c_llm_client import LLMClient, LLMHTTPError, iter_sse_json

try:
    import vosk
except ImportError:  # pragma: no cover
    vosk = None

FRAME_SAMPLES = 320          # 20 ms at 16 kHz
FRAME_BYTES = FRAME_SAMPLES * 2
SAMPLE_RATE = 16000
PUNCT_RE = re.compile(r"[\s，。！？、,.!?;；:：\"'“”‘’()（）\[\]【】<>《》~～·…\-—]+")
MODE_ENTER_RE = re.compile(r"^(?:进入|开启|打开|切换到?)(?:ai|为爱|爱|艾|a爱|人工智能)?(?:模式|状态)")
MODE_EXIT_RE = re.compile(r"^(?:退出|关闭|离开|结束)(?:ai|为爱|爱|艾|a爱|人工智能)?(?:模式|状态)")
STOP_PLAYBACK_RE = re.compile(
    r"^(?:停一下|停下来|停止播放|停止|停下|别说了|不要说了|别讲了|安静|闭嘴|够了|stop)(?:吧|啊|呀)?$",
    re.I,
)
STRONG_WEB_NEED_RE = re.compile(
    r"(?:今天|明天|后天|现在|实时|最新|最近|新闻|天气|气温|下雨|台风|汇率|股价|股票|基金|金价|"
    r"油价|比分|赛程|比赛|价格|多少钱|版本|更新|发布|上市|官网|下载|搜索|搜一下|查一下|帮我查|"
    r"查查|联网|网上|热搜|票房|航班|火车|限行|疫情|选举|政策)"
)
FOLLOWUP_CUE_RE = re.compile(
    r"(?:^那|它|他|她|这个|那个|这种|继续|还有|然后|再说|展开|举个例子|相比|对比|为什么|怎么才能|怎么做|如何|再详细|更详细|具体|呢$)",
)
IDENTITY_QUERY_RE = re.compile(
    r"^(?:请问)?(?:"
    r"你(?:知道|记得|认不认识|认识)?(?:我(?:叫|是)?(?:什么|谁|啥|的名字)?|我的名字|我是谁)"
    r"|我(?:叫|是)(?:什么|谁|啥)|我叫什么(?:名字)?|我是谁"
    r"|你(?:叫|是)(?:什么|谁)|你是谁|你的名字(?:是)?什么|你叫什么名字"
    r"|你(?:的)?主人(?:是|叫)?(?:什么|谁)|谁(?:是)?你的主人"
    r"|你(?:该)?叫我什么|你记得我吗"
    r")"
)
EMOJI_RE = re.compile(
    "[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F\u200D]+")
_META_PREFIX = re.compile(r"^\[\d\d/\d\d/\d\d \d\d:\d\d:\d\d \]\s*")
URL_RE = re.compile(r"https?://\S+")

AGENT_MARKER = "【来自小爱音箱的语音任务】"
AGENT_DEFAULT_PATTERNS = [
    r"(?:把)?任务(?:派发|开发|派法|派方|拍发|分配|安排|交|转交|转|发)(?:给|到|位置)?",
    r"(?:派发|开发|转交|转发|交|转|发)给?(?:agent|claude|克劳德|智能体|助手|的已经|的一针|俐珍|例真|丽珍|一针|已经)",
    r"(?:让|找|叫|问|呼叫)(?:agent|claude|克劳德|俐珍|例真|丽珍|一针)",
    r"(?:发给|告诉|通知)(?:agent|claude|克劳德|智能体)",
    r"(?:dispatch|send|delegate|assign)(?:to)?(?:the)?agent",
    r"(?:agent|claude)(?:帮我|帮忙|处理|执行|来做)",
]
AGENT_JUNK_RE = re.compile(
    r"^(?:的?(?:已经|一针|俐珍|例真|丽珍|李真|位置)|(?:agent|claude|克劳德|智能体|助手))"
)
AGENT_TASK_START_RE = re.compile(
    r"(?:帮我|帮忙|看一下|看看|看下|查一下|查查|查下|查|整理|处理|打开|关闭|关掉|启动|停止|"
    r"重启|检查|把|去|做|写|计算|告诉|找|搜|下载|安装|创建|删除|修改|总结|分析|翻译|"
    r"读一下|读|发一下|问一下|执行|运行|看看|清理|规划|安排|请)"
)

LLM_TOOL_SPECS = [
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": "Search the web for up-to-date or uncertain information (news, weather, prices, facts, releases, etc.).",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Search query"},
                    "max_results": {"type": "integer", "description": "Maximum results, 1-8", "default": 5},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "fetch_url",
            "description": "Download a web page (http/https) and return its readable text.",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "Page URL to read"},
                },
                "required": ["url"],
            },
        },
    },
]

HA_TOOL_SPECS = [
    {
        "type": "function",
        "function": {
            "name": "ha_list_entities",
            "description": (
                "Search Home Assistant entities by name/query or domain and return their current states. "
                "Call this before controlling a device if you are not sure about the exact entity_id."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Device name or keyword, e.g. 客厅灯 / 空调 / 电视"},
                    "domain": {"type": "string", "description": "Optional Home Assistant domain, e.g. light, switch, climate, media_player"},
                    "limit": {"type": "integer", "description": "Maximum results, 1-30", "default": 10},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "ha_call_service",
            "description": (
                "Call an allowed Home Assistant service to control smart-home devices, "
                "e.g. light.turn_off, switch.toggle, climate.set_temperature, media_player.volume_set. "
                "Use an exact entity_id returned by ha_list_entities; never invent entity IDs."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "domain": {"type": "string", "description": "Service domain, e.g. light, switch, climate, media_player"},
                    "service": {"type": "string", "description": "Service name, e.g. turn_on, turn_off, toggle, set_temperature"},
                    "entity_id": {"type": "string", "description": "Target entity_id, e.g. light.living_room (one entity per call)"},
                    "service_data": {
                        "type": "object",
                        "description": "Optional service data, e.g. {\"temperature\": 26} or {\"brightness_pct\": 50}",
                    },
                },
                "required": ["domain", "service", "entity_id"],
            },
        },
    },
]

# Safe-by-default allowlist for voice smart-home control.  Dangerous domains
# (locks, alarm panels, cameras, arbitrary scripts/shells) are denied unless
# the user explicitly opts into a wider policy in config.
HA_DEFAULT_ALLOW_DOMAINS = [
    "light", "switch", "fan", "climate", "media_player", "scene",
    "input_boolean", "humidifier",
]
HA_DEFAULT_DENY_DOMAINS = [
    "lock", "alarm_control_panel", "camera", "vacuum", "automation",
    "script", "shell_command", "rest_command", "notify", "command_line",
    "telegram", "button", "input_button", "remote", "number", "select", "text",
]
HA_DEFAULT_SERVICES = {
    "light": ["turn_on", "turn_off", "toggle"],
    "switch": ["turn_on", "turn_off", "toggle"],
    "fan": ["turn_on", "turn_off", "toggle", "set_percentage"],
    "input_boolean": ["turn_on", "turn_off", "toggle"],
    "humidifier": ["turn_on", "turn_off", "toggle", "set_humidity"],
    "climate": ["turn_on", "turn_off", "set_temperature", "set_hvac_mode", "set_fan_mode", "set_swing_mode"],
    "media_player": [
        "turn_on", "turn_off", "volume_set", "volume_mute",
        "media_play_pause", "media_next_track", "media_previous_track",
    ],
    "cover": ["open_cover", "close_cover", "stop_cover", "set_cover_position", "toggle"],
    "scene": ["turn_on"],
}
HA_ENTITY_ATTR_KEYS = (
    "current_temperature", "temperature", "hvac_action", "hvac_mode", "hvac_modes",
    "min_temp", "max_temp", "brightness", "color_mode", "color_temp_kelvin",
    "rgb_color", "percentage", "preset_mode", "humidity", "target_humidity",
    "current_position", "volume_level", "is_volume_muted", "source", "media_title",
    "app_name", "unit_of_measurement", "device_class",
)

# Natural smart-home commands that should be hijacked immediately instead of
# waiting for Xiaomi cloud to answer "device not found".  Applied to the
# normalized text after the wake word.
HA_DEFAULT_TRIGGER_PATTERNS = [
    r"(?:查询|查一下|查查|看一下|看看|问一下|告诉我).{0,12}(?:空调|加湿器|风扇|电视|灯|台灯|窗帘|场景|湿度|室温|室内温度|家里温度)",
    r"(?:空调|加湿器|风扇|电视|灯|台灯|窗帘|场景|湿度|室温|室内温度|家里温度).{0,12}(?:多少度|多少|几度|多少湿度|什么模式|状态|开着|开了|关着|关了|怎么样|温度|亮度|音量|湿度|开了没|关了吗|开着吗|开着没|几档)",
    r"(?:打开|关闭|关掉|开一下|关一下|开启|启动|停止|调高|调低|调到|调成|设为|设成|切换|切到).{0,14}(?:空调|加湿器|风扇|电视|灯|台灯|窗帘|场景|温度|制冷|制热|除湿|送风|亮度|音量|湿度)",
    r"(?:空调|加湿器|风扇|电视|灯|台灯|窗帘|场景).{0,10}(?:打开|关闭|关掉|开一下|关一下|开启|启动|停止|调高|调低|调到|调成|设为|设成|切到|切换)",
    r"(?:开灯|关灯|打开空调|关闭空调|关空调|开空调|空调温度|电视音量|客厅灯|卧室灯|加湿器)",
]

HA_AC_MODE_NAMES = {
    "cool": "制冷", "heat": "制热", "dry": "除湿",
    "fan_only": "送风", "auto": "自动", "off": "关闭",
}
HA_AC_MODE_KEYS = {
    "制冷": "cool", "制热": "heat", "除湿": "dry", "送风": "fan_only",
    "自动": "auto", "冷风": "cool", "热风": "heat",
}
HA_ASR_AC_CONFUSIONS = (
    "酷狗", "库狗", "苦狗", "酷够",
    "空掉", "空条", "空凋", "科调", "孔调", "控调", "空挑",
)

WEB_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

AGENT_SEND_JS = r"""
const net = require('net');
const fs = require('fs');
const crypto = require('crypto');
let input;
try { input = JSON.parse(fs.readFileSync(0, 'utf8')); } catch (e) { console.error('bad input'); process.exit(2); }
const [pipe, token, content] = input;
let done = false;
function finish(code) {
  if (done) return;
  done = true;
  try { c.destroy(); } catch (e) {}
  process.exit(code);
}
const c = net.connect(pipe);
c.on('connect', () => {
  // Claude Code holds peer messages when the sender declares no permission
  // class; from-mode="bypass" matches this Desktop session's parity class.
  const wrapped = '<cross-session-message from-mode="bypass">\n' + content + '\n</cross-session-message>';
  const userFrame = {
    msgV: 1,
    msg_id: crypto.randomUUID(),
    type: 'user',
    message: { role: 'user', content: wrapped },
    priority: 'next',
  };
  const data = JSON.stringify({ type: 'auth', token }) + '\n' +
    JSON.stringify(userFrame) + '\n';
  c.end(data, () => setTimeout(() => finish(0), 120));
});
c.on('error', (e) => { console.error(e.message); finish(1); });
c.on('finish', () => setTimeout(() => finish(0), 120));
setTimeout(() => finish(0), 1500);
"""

_LOG_FILE = None
_LOG_LOCK = threading.Lock()


def setup_log_file(path):
    global _LOG_FILE
    if not path:
        return
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    _LOG_FILE = open(path, "a", encoding="utf-8", buffering=1)


def log(*args):
    line = " ".join(str(a) for a in args)
    ts = datetime.now().strftime("%H:%M:%S")
    with _LOG_LOCK:
        print(f"[{ts}] {line}", flush=True)
        if _LOG_FILE:
            try:
                _LOG_FILE.write(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {line}\n")
            except OSError:
                pass


def normalize_match(text):
    t = PUNCT_RE.sub("", text or "")
    t = t.replace("小艾", "小爱").replace("晓爱", "小爱")
    for variant in ("小爱同鞋", "小爱童鞋", "小爱同雪", "小爱同邪", "小爱同学"):
        if variant != "小爱同学":
            t = t.replace(variant, "小爱同学")
    return t.lower()


def frame_rms(frame):
    samples = struct.unpack(f"<{len(frame) // 2}h", frame)
    return math.sqrt(sum(x * x for x in samples) / max(1, len(samples)))


def clean_for_tts(text):
    """Turn a model answer into one plain spoken paragraph without markdown."""
    t = (text or "").strip()
    t = re.sub(r"```.*?```", " ", t, flags=re.S)
    t = t.replace("**", "").replace("__", "").replace("`", "")
    t = re.sub(r"^\s*#{1,6}\s*", "", t, flags=re.M)
    t = re.sub(r"^\s*[-*•]\s+", "", t, flags=re.M)
    t = URL_RE.sub("", t)
    t = EMOJI_RE.sub("", t)
    t = re.sub(r"\s+", " ", t)
    t = re.sub(r"[（）()\[\]{}【】]", "，", t)
    t = re.sub(r"[，,]{2,}", "，", t)
    return t.strip(" ，,")


def load_json_file(path, default=None):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def default_config_path():
    candidates = [
        SCRIPT_DIR.parent / "config" / "hybrid_config.json",
        SCRIPT_DIR.parent.parent / "config" / "hybrid_config.json",
        Path.cwd() / "config" / "hybrid_config.json",
    ]
    for p in candidates:
        if p.is_file():
            return p
    return candidates[0]


def load_config(path):
    p = Path(path).resolve()
    cfg = load_json_file(str(p))
    if not cfg:
        raise RuntimeError(f"config not found or invalid: {p}")
    root = p.parent.parent  # <project>/config/<file> -> <project>
    for key in ("vosk_model", "state_file", "log_file"):
        val = cfg.get(key)
        if val and not os.path.isabs(val):
            cfg[key] = str(root / val)
    cfg["_config_path"] = str(p)
    return cfg


# ---------------------------------------------------------------------------
# Audio input
# ---------------------------------------------------------------------------

class _Biquad:
    """Tiny direct-form-I biquad used for per-channel mic conditioning."""

    __slots__ = ("b0", "b1", "b2", "a1", "a2", "x1", "x2", "y1", "y2")

    def __init__(self, coeffs):
        self.b0, self.b1, self.b2, self.a1, self.a2 = coeffs
        self.x1 = self.x2 = self.y1 = self.y2 = 0.0

    def process(self, x):
        y = (self.b0 * x + self.b1 * self.x1 + self.b2 * self.x2
             - self.a1 * self.y1 - self.a2 * self.y2)
        self.x2 = self.x1
        self.x1 = x
        self.y2 = self.y1
        self.y1 = y
        return y


class AudioPreprocessor:
    """Condition the L05C's very-low-level raw dual-mic PCM before ASR.

    The uORB ``media_pcm16_3ch`` stream is pre-AGC raw ADC data: real speech
    often sits at RMS 50-160 with a fixed ~3.43 kHz whine and low-frequency
    rumble.  Removing those artifacts and applying a conservative fixed gain
    before Vosk improves recognition without changing the VAD level scale.
    """

    def __init__(self, cfg=None):
        cfg = cfg or {}
        self.enabled = bool(cfg.get("enabled", True))
        self.vosk_gain = float(cfg.get("vosk_gain", 6.0)) if self.enabled else 1.0
        fs = float(SAMPLE_RATE)
        hp_fc = float(cfg.get("highpass_hz", 80.0))
        notch_fc = float(cfg.get("notch_hz", 3430.0))
        notch_q = float(cfg.get("notch_q", 10.0))
        if self.enabled:
            w0 = 2.0 * math.pi * hp_fc / fs
            c = math.cos(w0)
            alpha = math.sin(w0) / (2.0 * 0.70710678)
            a0 = 1.0 + alpha
            hp = ((1.0 + c) / 2.0 / a0, -(1.0 + c) / a0, (1.0 + c) / 2.0 / a0,
                  -2.0 * c / a0, (1.0 - alpha) / a0)
            w0 = 2.0 * math.pi * notch_fc / fs
            c = math.cos(w0)
            alpha = math.sin(w0) / (2.0 * max(0.1, notch_q))
            a0 = 1.0 + alpha
            notch = (1.0 / a0, -2.0 * c / a0, 1.0 / a0,
                     -2.0 * c / a0, (1.0 - alpha) / a0)
            # ch1: high-pass + notch; ch2: high-pass + notch (independent states).
            self.hp1 = _Biquad(hp)
            self.notch1 = _Biquad(notch)
            self.hp2 = _Biquad(hp)
            self.notch2 = _Biquad(notch)

    def process_interleaved(self, arr, nframes):
        if not self.enabled:
            return array.array("h", ((arr[3 * i + 1] + arr[3 * i + 2]) // 2
                                     for i in range(nframes)))
        out = array.array("h", [0]) * nframes
        hp1, notch1, hp2, notch2 = self.hp1, self.notch1, self.hp2, self.notch2
        for i in range(nframes):
            p = 3 * i
            y1 = notch1.process(hp1.process(arr[p + 1]))
            y2 = notch2.process(hp2.process(arr[p + 2]))
            v = int((y1 + y2) * 0.5)
            if v > 32767:
                v = 32767
            elif v < -32768:
                v = -32768
            out[i] = v
        return out


class AudioStream(threading.Thread):
    """Read 3ch s16le 16k PCM from the speaker TCP connection and emit mono frames."""

    def __init__(self, conn, frame_queue, stop_event, preprocess=None):
        super().__init__(daemon=True)
        self.conn = conn
        self.queue = frame_queue
        self.stop_event = stop_event
        self.preprocess = preprocess
        self.error = None
        self.bytes_total = 0
        self.dropped_frames = 0
        self.last_data_ts = time.monotonic()
        self.stall_timeout_s = 15.0
        self.dump_lock = threading.Lock()
        self.dump_fp = None
        self.dump_path = None
        self.dump_until = 0.0

    def start_dump(self, path, seconds=10.0):
        with self.dump_lock:
            if self.dump_fp is not None:
                try:
                    self.dump_fp.close()
                except OSError:
                    pass
            self.dump_fp = open(path, "wb")
            self.dump_path = path
            self.dump_until = time.time() + seconds
            log(f"[audio-dump] started {path} for {seconds:.1f}s")

    def _write_dump(self, data):
        with self.dump_lock:
            if self.dump_fp is None:
                return
            if time.time() <= self.dump_until:
                try:
                    self.dump_fp.write(data)
                except OSError as e:
                    log(f"[audio-dump] write failed: {e}")
            else:
                try:
                    self.dump_fp.close()
                except OSError:
                    pass
                self.dump_fp = None
                log(f"[audio-dump] saved {self.dump_path}")
                self.dump_path = None

    def run(self):
        buf = bytearray()
        pending = array.array("h")
        try:
            self.conn.settimeout(0.3)
            while not self.stop_event.is_set():
                try:
                    data = self.conn.recv(65536)
                except socket.timeout:
                    continue
                except OSError as e:
                    if not self.stop_event.is_set():
                        self.error = str(e)
                    break
                if not data:
                    self.error = "speaker closed audio stream"
                    break
                self.bytes_total += len(data)
                self.last_data_ts = time.monotonic()
                self._write_dump(data)
                buf.extend(data)
                nframes = len(buf) // 6
                if not nframes:
                    continue
                use = nframes * 6
                arr = array.array("h")
                arr.frombytes(bytes(buf[:use]))
                del buf[:use]
                if sys.byteorder != "little":
                    arr.byteswap()
                # ch0 is a near-zero reference channel; condition and average ch1/ch2.
                if self.preprocess is not None:
                    mono = self.preprocess.process_interleaved(arr, nframes)
                    for v in mono:
                        pending.append(v)
                else:
                    for i in range(nframes):
                        pending.append((arr[3 * i + 1] + arr[3 * i + 2]) // 2)
                while len(pending) >= FRAME_SAMPLES:
                    frame = pending[:FRAME_SAMPLES]
                    del pending[:FRAME_SAMPLES]
                    if sys.byteorder != "little":
                        frame.byteswap()
                    try:
                        self.queue.put_nowait(frame.tobytes())
                    except queue.Full:
                        self.dropped_frames += 1
                        if self.dropped_frames == 1 or self.dropped_frames % 250 == 0:
                            log(f"[audio] queue full; dropped_frames={self.dropped_frames}")
        finally:
            with self.dump_lock:
                if self.dump_fp is not None:
                    try:
                        self.dump_fp.close()
                    except OSError:
                        pass
                    log(f"[audio-dump] saved {self.dump_path}")
                    self.dump_fp = None
            log(f"[audio] stream reader stopped, total={self.bytes_total} bytes, error={self.error}")


# ---------------------------------------------------------------------------
# Streaming VAD + Vosk with partial trigger callback
# ---------------------------------------------------------------------------

class Utterance:
    __slots__ = ("pcm", "raw_text", "text", "duration", "trigger_kind",
                 "rms_avg", "rms_peak", "source", "vad_latency_s", "asr_latency_s")

    def __init__(self, pcm, raw_text, text, duration, trigger_kind=None,
                 rms_avg=0.0, rms_peak=0.0, source="vosk",
                 vad_latency_s=0.0, asr_latency_s=0.0):
        self.pcm = pcm
        self.raw_text = raw_text
        self.text = text
        self.duration = duration
        self.trigger_kind = trigger_kind
        self.rms_avg = rms_avg
        self.rms_peak = rms_peak
        self.source = source
        self.vad_latency_s = float(vad_latency_s or 0.0)
        self.asr_latency_s = float(asr_latency_s or 0.0)


class StreamingVAD:
    """Adaptive energy VAD + streaming Vosk partial/final recognition."""

    def __init__(self, model, on_partial=None, threshold=60.0,
                 min_speech_ms=240, silence_ms=650, max_utterance_s=15.0,
                 preroll_ms=350, vosk_gain=1.0, noise_margin=18.0):
        self.model = model
        self.on_partial = on_partial
        frame_ms = 20
        self.threshold = threshold
        self.noise_margin = float(noise_margin)
        self.vosk_gain = float(vosk_gain)
        self.min_speech_frames = max(1, min_speech_ms // frame_ms)
        self.silence_frames = max(1, silence_ms // frame_ms)
        self.max_frames = max(1, int(max_utterance_s * 1000 // frame_ms))
        self.preroll = collections.deque(maxlen=max(1, preroll_ms // frame_ms))
        self.noise_floor = 18.0
        self.in_speech = False
        self.last_speech_mono = time.monotonic()
        self.frames = []
        self.speech_frames = 0
        self.silence_count = 0
        self.rec = None
        self.final_segments = []
        self.last_partial = ""
        self.trigger_kind = None
        self.rms_peak = 0.0
        self.rms_sum = 0.0
        self.rms_count = 0
        self.last_speech_mono = time.monotonic()

    def threshold_now(self):
        # Keep just above the running room-noise floor; human speech through
        # the speaker mics can be much softer than the cloud TTS playback.
        return max(self.threshold, self.noise_floor * 1.8,
                   self.noise_floor + self.noise_margin)

    def reset_utterance(self):
        self.in_speech = False
        self.frames = []
        self.speech_frames = 0
        self.silence_count = 0
        self.rec = None
        self.final_segments = []
        self.last_partial = ""
        self.trigger_kind = None
        self.rms_peak = 0.0
        self.rms_sum = 0.0
        self.rms_count = 0

    def reset(self):
        self.reset_utterance()

    def _feed_rec(self, frame):
        if self.rec is None:
            return
        data = frame
        if self.vosk_gain != 1.0:
            samples = array.array("h")
            samples.frombytes(frame)
            if sys.byteorder != "little":
                samples.byteswap()
            boosted = array.array(
                "h",
                (max(-30000, min(30000, int(s * self.vosk_gain))) for s in samples),
            )
            if sys.byteorder != "little":
                boosted.byteswap()
            data = boosted.tobytes()
        if self.rec.AcceptWaveform(data):
            seg = json.loads(self.rec.Result()).get("text", "").strip()
            if seg:
                self.final_segments.append(seg)
        partial = json.loads(self.rec.PartialResult()).get("partial", "").strip()
        combined_raw = " ".join(self.final_segments + ([partial] if partial else []))
        combined = normalize_match(combined_raw)
        if combined and combined != self.last_partial:
            self.last_partial = combined
            if self.on_partial:
                try:
                    self.on_partial(combined)
                except Exception as e:
                    log(f"[vad] partial callback error: {e}")

    def feed(self, frame):
        rms = frame_rms(frame)
        is_speech = rms > self.threshold_now()
        if not self.in_speech:
            if is_speech:
                self.in_speech = True
                self.frames = list(self.preroll) + [frame]
                self.preroll.clear()
                self.speech_frames = 1
                self.silence_count = 0
                self.last_speech_mono = time.monotonic()
                self.rms_peak = rms
                self.rms_sum = rms
                self.rms_count = 1
                if self.model is not None and vosk is not None:
                    self.rec = vosk.KaldiRecognizer(self.model, SAMPLE_RATE)
                    for f in self.frames:
                        self._feed_rec(f)
            else:
                self.preroll.append(frame)
                self.noise_floor = 0.97 * self.noise_floor + 0.03 * max(5.0, min(rms, 100.0))
            return None

        self.frames.append(frame)
        self.rms_peak = max(self.rms_peak, rms)
        self.rms_sum += rms
        self.rms_count += 1
        if is_speech:
            self.speech_frames += 1
            self.silence_count = 0
            self.last_speech_mono = time.monotonic()
        else:
            self.silence_count += 1
            self.noise_floor = 0.99 * self.noise_floor + 0.01 * max(5.0, min(rms, 100.0))
        self._feed_rec(frame)

        if self.silence_count >= self.silence_frames or len(self.frames) >= self.max_frames:
            segments = list(self.final_segments)
            tail = ""
            if self.rec is not None:
                try:
                    tail = json.loads(self.rec.FinalResult()).get("text", "").strip()
                except Exception:
                    tail = ""
            if tail:
                segments.append(tail)
            raw_text = " ".join(segments).strip()
            pcm = b"".join(self.frames)
            vad_latency_s = max(0.0, time.monotonic() - self.last_speech_mono)
            res = Utterance(
                pcm=pcm,
                raw_text=raw_text,
                text=normalize_match(raw_text),
                duration=len(pcm) / (2.0 * SAMPLE_RATE),
                trigger_kind=self.trigger_kind,
                rms_avg=self.rms_sum / max(1, self.rms_count),
                rms_peak=self.rms_peak,
                vad_latency_s=vad_latency_s,
            )
            enough = self.speech_frames >= self.min_speech_frames
            self.reset_utterance()
            return res if enough else None
        return None


# ---------------------------------------------------------------------------
# Fast telnet + async local-exit worker
# ---------------------------------------------------------------------------

class FastTelnet:
    """Low-latency NSH telnet client (no 80 ms drain wait per command)."""

    def __init__(self, host, port=23, timeout=4.0):
        self.sock = socket.create_connection((host, int(port)), timeout=timeout)
        self.sock.settimeout(0.2)
        self._read_prompt(timeout)

    @staticmethod
    def _strip(data):
        return TelnetConsole.strip_iac(data)

    def _read_prompt(self, timeout=2.0, needle=None):
        end = time.time() + timeout
        buf = bytearray()
        while time.time() < end:
            try:
                d = self.sock.recv(65536)
            except socket.timeout:
                continue
            except OSError:
                break
            if not d:
                break
            buf.extend(d)
            text = self._strip(bytes(buf))
            if b"ap>" in text[-80:] and (needle is None or needle in text):
                self.sock.settimeout(0.01)
                try:
                    while True:
                        extra = self.sock.recv(65536)
                        if not extra:
                            break
                        buf.extend(extra)
                except (socket.timeout, OSError):
                    pass
                self.sock.settimeout(0.2)
                break
        return self._strip(bytes(buf))

    def _drain_brief(self):
        self.sock.settimeout(0.005)
        try:
            while True:
                d = self.sock.recv(65536)
                if not d:
                    break
        except (socket.timeout, OSError):
            pass
        self.sock.settimeout(0.2)

    def send(self, cmd, timeout=3.0):
        self._drain_brief()
        raw = cmd.encode("utf-8")
        self.sock.sendall(raw + b"\r\n")
        return self._read_prompt(timeout, needle=raw)

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Streaming TTS chunking
# ---------------------------------------------------------------------------

class StreamingSpeaker:
    """Split a streamed reply at sentence boundaries and speak each piece."""

    BOUNDARY_RE = re.compile(r"[。！？!?；;…\n]+")
    SOFT_RE = re.compile(r"[，,、：:]")

    def __init__(self, assistant, max_chars=36, first_chunk_chars=16):
        self.assistant = assistant
        self.max_chars = max(12, int(max_chars))
        self.first_chunk_chars = max(6, min(self.max_chars, int(first_chunk_chars)))
        self.buf = ""
        self.chunks = []
        self.spoke_any = False
        self.epoch = getattr(assistant, "playback_epoch", 0)

    def cancelled(self):
        fn = getattr(self.assistant, "is_playback_cancelled", None)
        return bool(fn(self.epoch)) if fn else False

    def feed(self, text):
        if not text or self.cancelled():
            return
        self.buf += text
        while True:
            if self.cancelled():
                self.buf = ""
                return
            limit = self.first_chunk_chars if not self.chunks else self.max_chars
            cut = 0
            m = self.BOUNDARY_RE.search(self.buf)
            if m and self.buf[:m.end()].strip():
                cut = m.end()
            elif len(self.buf) >= limit:
                m2 = self.SOFT_RE.search(self.buf[: limit + 12])
                cut = m2.end() if m2 else limit
            if not cut:
                break
            chunk = self.buf[:cut]
            self.buf = self.buf[cut:]
            self._emit(chunk)
            if self.cancelled():
                self.buf = ""
                return

    def flush(self):
        if self.cancelled():
            self.buf = ""
            return
        if self.buf.strip():
            chunk = self.buf
            self.buf = ""
            self._emit(chunk)

    def _emit(self, chunk):
        if self.cancelled():
            return
        text = clean_for_tts(chunk)
        if not text:
            return
        self.chunks.append(text)
        mark = getattr(self.assistant, "_trace_mark", None)
        if mark:
            mark("first_sentence_ready")
        ok = self.assistant.speak_stream_chunk(text)
        if ok is not False:
            self.spoke_any = True


# ---------------------------------------------------------------------------
# Web search / page fetch helpers (for DeepSeek tool calling)
# ---------------------------------------------------------------------------

class _BingParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.items = []
        self.in_algo = 0
        self.in_h2 = 0
        self.in_title = 0
        self.in_snippet = 0
        self.cur = None

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        a = dict(attrs)
        cls = a.get("class") or ""
        if tag == "li" and "b_algo" in cls.split():
            self.in_algo = 1
            self.cur = {"title": "", "url": "", "snippet": ""}
            self.in_h2 = 0
            self.in_title = 0
            self.in_snippet = 0
            return
        if not self.in_algo or self.cur is None:
            return
        if tag == "h2":
            self.in_h2 += 1
        elif tag == "a" and self.in_h2:
            if not self.cur["url"]:
                href = a.get("href", "")
                if href.startswith("/"):
                    href = "https://www.bing.com" + href
                self.cur["url"] = href
            self.in_title += 1
        elif tag == "p" and not self.in_snippet:
            self.in_snippet = 1

    def handle_endtag(self, tag):
        tag = tag.lower()
        if not self.in_algo:
            return
        if tag == "li":
            if self.cur and (self.cur["title"] or self.cur["url"]):
                self.items.append(self.cur)
            self.in_algo = 0
            self.cur = None
        elif tag == "h2":
            self.in_h2 = max(0, self.in_h2 - 1)
        elif tag == "a":
            self.in_title = max(0, self.in_title - 1)
        elif tag == "p":
            self.in_snippet = 0

    def handle_data(self, data):
        if not self.in_algo or self.cur is None:
            return
        if self.in_title:
            self.cur["title"] += data
        elif self.in_snippet:
            self.cur["snippet"] += data


class _TextExtractor(HTMLParser):
    SKIP = {"script", "style", "noscript", "svg", "header", "footer", "nav", "form", "iframe"}
    BLOCK = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6",
             "section", "article", "table", "ul", "ol", "blockquote", "pre"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.skip = 0

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag in self.SKIP:
            self.skip += 1
        elif not self.skip and tag in self.BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in self.SKIP:
            self.skip = max(0, self.skip - 1)
        elif not self.skip and tag in self.BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)

    def text(self):
        s = "".join(self.parts)
        s = re.sub(r"[ \t\r\f\v]+", " ", s)
        s = re.sub(r"\n\s*\n+", "\n", s)
        return s.strip()


def _strip_html(fragment):
    t = re.sub(r"<[^>]+>", " ", fragment or "")
    t = html.unescape(t)
    return re.sub(r"\s+", " ", t).strip()


def _parse_ddg_html(raw):
    items = []
    blocks = re.split(r'(?=<a[^>]+class="[^"]*result__a)', raw)
    for block in blocks:
        m = re.search(
            r'<a[^>]+class="[^"]*result__a[^"]*"[^>]*href="([^"]+)"[^>]*>(.*?)</a>',
            block, re.S | re.I)
        if not m:
            continue
        url = html.unescape(m.group(1)).strip()
        if url.startswith("//"):
            url = "https:" + url
        title = _strip_html(m.group(2))
        sm = re.search(r'class="[^"]*result__snippet[^"]*"[^>]*>(.*?)</(?:a|div)>',
                       block, re.S | re.I)
        snippet = _strip_html(sm.group(1)) if sm else ""
        if title or snippet:
            items.append({"title": title, "url": url, "snippet": snippet})
    return items


def _http_get(url, timeout=10.0, proxy=None, max_bytes=700000):
    if proxy:
        handler = urllib.request.ProxyHandler({"http": proxy, "https": proxy})
    else:
        handler = urllib.request.ProxyHandler({})  # force direct, ignore system proxy env
    opener = urllib.request.build_opener(handler)
    req = urllib.request.Request(url, headers={
        "User-Agent": WEB_UA,
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.6",
    })
    with opener.open(req, timeout=timeout) as resp:
        raw = resp.read(max_bytes + 1)[:max_bytes]
        return raw, resp.headers.get("Content-Type", ""), resp.headers.get_content_charset()


def _decode_web_bytes(raw, content_type="", charset=None):
    if not charset:
        m = re.search(rb'charset\s*=\s*["\']?([A-Za-z0-9_\-]+)', raw[:4096], re.I)
        if m:
            charset = m.group(1).decode("ascii", "ignore")
    for enc in (charset, "utf-8", "gb18030"):
        if not enc:
            continue
        try:
            return raw.decode(enc)
        except (LookupError, UnicodeDecodeError):
            pass
    return raw.decode("utf-8", "replace")


def _strip_tags(text):
    return re.sub(r"<[^>]+>", "", text or "").strip()


# ---------------------------------------------------------------------------
# Claude Code session bridge (inject a user message into the active Code session)
# ---------------------------------------------------------------------------

def _pid_alive(pid):
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if os.name == "nt":
        import ctypes
        kernel32 = ctypes.windll.kernel32
        h = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if h:
            kernel32.CloseHandle(h)
            return True
        return kernel32.GetLastError() == 5  # access denied still means process exists
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _encode_project_dir(cwd):
    return re.sub(r"[^A-Za-z0-9]", "-", cwd or "")


def _project_dir_for_cwd(cwd):
    return Path.home() / ".claude" / "projects" / _encode_project_dir(cwd)


def find_active_claude_session(cfg):
    """Find a live Claude Code Desktop session with a messaging pipe + token."""
    agent_cfg = cfg.get("agent") or {}
    sessions_dir = Path.home() / ".claude" / "sessions"
    projects_dir = Path.home() / ".claude" / "projects"
    candidates = []
    for jf in sessions_dir.glob("*.json"):
        try:
            d = json.loads(jf.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        sid = d.get("sessionId")
        pipe = d.get("messagingSocketPath")
        pid = d.get("pid")
        if not sid or not pipe or not pid or not _pid_alive(pid):
            continue
        if d.get("entrypoint") != "claude-desktop-3p" and d.get("kind") != "interactive":
            continue
        key_files = list(sessions_dir.glob(f"{pid}.*.key"))
        if not key_files:
            continue
        try:
            key = json.loads(key_files[0].read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        token = key.get("peerToken")
        if not token:
            continue
        transcript = _project_dir_for_cwd(d.get("cwd", "")) / f"{sid}.jsonl"
        if not transcript.is_file():
            matches = list(projects_dir.glob(f"*/{sid}.jsonl"))
            if not matches:
                continue
            transcript = matches[0]
        candidates.append({
            "session_id": sid,
            "pid": pid,
            "pipe": pipe,
            "token": token,
            "cwd": d.get("cwd", ""),
            "transcript": transcript,
            "updated_at": float(d.get("updatedAt") or d.get("startedAt") or 0),
            "status": d.get("status", ""),
            "name": d.get("name", ""),
        })
    if not candidates:
        return None
    preferred = (agent_cfg.get("session_id") or "").strip()
    if preferred:
        for c in candidates:
            if c["session_id"] == preferred:
                return c
    cwd_pref = (agent_cfg.get("cwd") or "").strip().lower()
    if cwd_pref:
        matching = [c for c in candidates if (c.get("cwd") or "").lower() == cwd_pref]
        if matching:
            candidates = matching
    candidates.sort(key=lambda c: c["updated_at"], reverse=True)
    return candidates[0]


def _find_node(cfg):
    p = (cfg.get("agent") or {}).get("node_path")
    if p and os.path.isfile(p):
        return p
    found = shutil.which("node")
    if found:
        return found
    for cand in (
        Path.home() / "AppData" / "Local" / "Programs" / "nodejs" / "node.exe",
        Path(r"C:\Program Files\nodejs\node.exe"),
    ):
        if cand.is_file():
            return str(cand)
    return None


def send_to_claude_session(cfg, target, content):
    node = _find_node(cfg)
    if not node:
        raise RuntimeError("Node.js not found (needed for Claude session messaging pipe)")
    payload = json.dumps([target["pipe"], target["token"], content], ensure_ascii=False)
    r = subprocess.run(
        [node, "-e", AGENT_SEND_JS],
        input=payload,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=6,
    )
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout or "node send failed").strip()[:200])


# ---------------------------------------------------------------------------
# Main assistant
# ---------------------------------------------------------------------------

class HybridAssistant:
    def __init__(self, args, cfg):
        self.args = args
        self.cfg = cfg
        ha_cfg = cfg.get("ha") or {}
        self.ha_control_cfg = cfg.get("ha_control") or {}
        self.ha_control_enabled = bool(self.ha_control_cfg.get(
            "enabled", bool(ha_cfg.get("url") and ha_cfg.get("token"))))
        self.ha_trigger_patterns = (self.ha_control_cfg.get("trigger_patterns")
                                    or HA_DEFAULT_TRIGGER_PATTERNS)
        self.ha_trigger_re = re.compile(
            "|".join(f"(?:{p})" for p in self.ha_trigger_patterns), re.I)
        self._ha_states_cache = None
        self._ha_states_ts = 0.0
        self.base_dir = Path(cfg["_config_path"]).resolve().parent.parent
        self.model = None
        self.wake_words = [normalize_match(w) for w in cfg.get("wake_words", ["小爱同学"]) if normalize_match(w)]
        self.ai_mode = False
        self.history = []
        self.state_path = cfg.get("state_file") or str(self.base_dir / "data" / "hybrid_state.json")
        self.console = None
        self.listener = None
        self.conn = None
        self.stream = None
        self.audio_q = queue.Queue(maxsize=2000)
        self.stop_event = threading.Event()
        self.target_volume = int(args.volume) if getattr(args, "volume", None) is not None else int(cfg.get("volume", 5))
        self.volume_current = self.target_volume
        self.cloud_suppressed = False
        self.volume_known = False
        self.followup_until = 0.0
        self.last_slot_check = 0.0
        self.current_followup = False
        self.suppress_until = 0.0
        self.last_user_query = ""
        self.awaiting_cloud_until = 0.0
        self.cloud_failure_handled = False
        self.cloud_seen_tts = set()
        self.cloud_seen_queries = set()
        self.cloud_last_poll = 0.0
        self.cloud_log_baseline_texts = set()
        self.cloud_asr_poll_s = float(cfg.get("cloud_asr_poll_s", 0.5))
        self.cloud_asr_idle_poll_s = float(cfg.get("cloud_asr_idle_poll_s", 3.0))
        self.cloud_asr_primary = bool(cfg.get("cloud_asr_primary", False))
        self.cloud_asr_primary_timeout_s = float(cfg.get("cloud_asr_primary_timeout_s", 6.0))
        self.cloud_asr_muted = False
        self.cloud_asr_muted_awaken = ""
        self.cloud_asr_muted_at = 0.0
        self.cloud_asr_mute_timeout_s = float(cfg.get("cloud_asr_mute_timeout_s", 8.0))
        self.cloud_asr_resync_awaken = ""
        self.volume_restore_pending = False
        self.volume_retry_at = 0.0
        self.last_local_fallback = ("", 0.0)
        self.pending_cloud_utterance = None
        self.last_cloud_asr_handled_ts = 0.0
        self.last_console_retry = 0.0
        self.cloud_listen_timeout_s = float(cfg.get("cloud_listen_timeout_s", 10.0))
        self.cloud_asr_last_poll = 0.0
        self.cloud_asr_seen = set()
        self.cloud_asr_baseline = False
        self.cloud_asr_resync = False
        self.last_vad_activity = 0.0
        self.cloud_watch_awaken = ""
        self.cloud_watch_activity = 0.0
        self.cloud_watch_last_text = ""
        self.cloud_watch_has_final = False
        self.cloud_watch_answered = False
        self.last_cloud_diag = 0.0
        self.last_cloud_state = None
        self.control_file = self.base_dir / "data" / "exit_dialog.request"
        self.diag_file = self.base_dir / "data" / "diag.request"
        self.dump_request_file = self.base_dir / "data" / "mic_dump.request"
        self.cmd_file = self.base_dir / "data" / "cmd.request"
        self.audio_pre_cfg = cfg.get("audio_preprocess") or {}
        self.preprocessor = AudioPreprocessor(self.audio_pre_cfg)
        self.last_control_check = 0.0
        self.recent_vosk_triggers = collections.deque(maxlen=20)
        self.cloud_failure_patterns = [re.compile(p) for p in cfg.get("cloud_failure_patterns", [])]
        agent_cfg = cfg.get("agent") or {}
        agent_patterns = agent_cfg.get("trigger_patterns") or AGENT_DEFAULT_PATTERNS
        self.agent_re = re.compile("|".join(f"(?:{p})" for p in agent_patterns), re.I)
        self.pending_agent = None
        self.vad = None
        self.start_time = time.time()
        # Latency tracing, barge-in and continuous-conversation state.
        latency_cfg = cfg.get("latency") or {}
        latency_file = (latency_cfg.get("file") or str(self.base_dir / "data" / "latency_metrics.json"))
        if not os.path.isabs(latency_file):
            latency_file = str(self.base_dir / latency_file)
        self.latency = LatencyTracker(latency_cfg, logger=log, file_path=latency_file)
        self.active_trace = None
        self.current_request_id = ""
        self.playback_epoch = 0
        self.pending_barge_utterance = None
        self.barge_in_poll = False
        self.reply_cancelled = False
        self.active_reply_awaken = ""
        self.cloud_watch_started_mono = 0.0
        self.conversation_until = 0.0
        self.followup_window_s = float((cfg.get("llm") or {}).get("followup_window_s", 45.0))
        self.llm_client = None
        self.audio_stall_timeout_s = float(cfg.get("audio_stall_timeout_s", 15.0))
        self._no_audio_warned = False
        self._load_state()

    # ---------- persistence ----------
    def _load_state(self):
        if self.args.fresh_state:
            return
        st = load_json_file(self.state_path, {})
        if isinstance(st, dict):
            self.ai_mode = bool(st.get("ai_mode", False))
            hist = st.get("history", [])
            if isinstance(hist, list):
                self.history = [m for m in hist if isinstance(m, dict)
                                and m.get("role") in ("user", "assistant") and isinstance(m.get("content"), str)]
        max_msgs = int(self.cfg.get("llm", {}).get("max_history_turns", 12)) * 2
        self.history = self.history[-max_msgs:]
        if self.ai_mode:
            log("[state] restored ai_mode=True")

    def _save_state(self):
        try:
            Path(self.state_path).parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({
                    "ai_mode": self.ai_mode,
                    "history": self.history,
                    "updated": datetime.now().isoformat(timespec="seconds"),
                }, f, ensure_ascii=False, indent=2)
            os.replace(tmp, self.state_path)
        except OSError as e:
            log(f"[state] save failed: {e}")

    # ---------- telnet helpers ----------
    def reconnect_console(self):
        old = self.console
        self.console = None
        if old is not None:
            try:
                old.close()
            except Exception:
                pass
        self.console = FastTelnet(
            self.cfg["speaker_ip"],
            self.cfg.get("speaker_telnet_port", 23),
            timeout=8.0,
        )
        log("[telnet] reconnected")

    def ensure_console(self):
        if self.console is not None:
            return True
        now = time.time()
        if now - self.last_console_retry < 2.0:
            return False
        self.last_console_retry = now
        try:
            self.reconnect_console()
            return True
        except Exception as e:
            log(f"[telnet] reconnect failed: {e}")
            self.console = None
            return False

    def send(self, cmd, timeout=5.0):
        if self.console is None:
            raise RuntimeError("telnet not connected")
        out = self.console.send(cmd, timeout=timeout)
        return out.decode("utf-8", "replace")

    def get_rows(self):
        return ps_rows(self.console)

    def kill_memory_helpers_if_needed(self, target_free=8):
        """Free task slots by stopping only tiny, non-essential helper groups.

        Never kill members of the shared voice-service group (killing any one
        of those threads takes down the whole Xiaomi dialog stack).  Safe
        reclaimable groups here: mico_memory_monitor (+ manager thread) and
        mico_ir_agent (+ ir_work), 2 slots each.
        """
        rows = self.get_rows()
        log(f"[slots] used={len(rows)} free={MAX_TASKS - len(rows)}")
        patterns = (
            r"\bmico_statpoint\b", r"\bsp_nxreq\b", r"\bstatpoint\b",
            r"\bmico_memory_monitor\b",
            r"\bmico_ir_agent\b",
        )
        targets = []
        seen = set()
        for p, g, l in rows:
            if re.search("|".join(patterns), l):
                key = g if g else p
                if key not in seen:
                    seen.add(key)
                    targets.append((p, l.split()[-1]))
        if targets:
            for p, name in targets:
                log(f"[slots] reclaim kill -9 {p} ({name})")
                try:
                    self.send(f"kill -9 {p}", timeout=3)
                except Exception as e:
                    log(f"[slots] kill {p} warning: {e}")
                time.sleep(0.2)
            rows = self.get_rows()
            log(f"[slots] after reclaim: used={len(rows)} free={MAX_TASKS - len(rows)}")
        return rows

    def stop_recorder(self):
        try:
            self.send("uorb_wifi_recorder stop", timeout=5)
        except Exception as e:
            log(f"[cleanup] uorb stop warning: {e}")
        time.sleep(0.35)
        try:
            rows = self.get_rows()
            mains = [p for p, g, l in rows if "wifi_recorder" in l and "uorb_wifi_recorder" not in l]
            for main_pid in mains:
                for tp, tg, tl in rows:
                    if tg == main_pid and tp != main_pid:
                        self.send(f"kill -9 {tp}", timeout=3)
                self.send(f"kill -9 {main_pid}", timeout=3)
            if mains:
                rows = self.get_rows()
                left = [l for l in rows if "wifi_recorder" in l]
                log(f"[cleanup] wifi_recorder cleaned; leftover={len(left)}")
        except Exception as e:
            log(f"[cleanup] wifi_recorder warning: {e}")

    def start_capture(self):
        for attempt in range(60):
            try:
                self.console = FastTelnet(
                    self.cfg["speaker_ip"],
                    self.cfg.get("speaker_telnet_port", 23),
                    timeout=8.0,
                )
                break
            except OSError as e:
                if attempt % 6 == 0:
                    log(f"[telnet] connect failed ({e}); waiting for speaker telnetd...")
                time.sleep(5)
        if self.console is None:
            raise RuntimeError("speaker telnet port is not reachable")
        prev = -1
        for _ in range(20):
            rows = self.get_rows()
            used = len(rows)
            if used >= 120 and used == prev:
                break
            prev = used
            time.sleep(2.0)
        self.stop_recorder()
        self.kill_memory_helpers_if_needed()

        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.listener.bind(("0.0.0.0", int(self.cfg.get("audio_port", 19000))))
        self.listener.listen(1)
        self.listener.settimeout(15.0)
        for cmd in ("setprop uorb_wifi_recorder.unlock true",
                    "setprop uorb_wifi_recorder.type wifi",
                    "uorb_wifi_recorder type wifi"):
            self.send(cmd, timeout=5)
            time.sleep(0.15)
        pc_ip = self.cfg.get("pc_ip") or self.cfg.get("speaker_ip", "")
        if pc_ip == self.cfg.get("speaker_ip", ""):
            try:
                pc_ip = socket.gethostbyname(socket.gethostname())
            except OSError:
                pass
        log(self.send(f"wifi_recorder {pc_ip} {self.cfg.get('audio_port', 19000)} &", timeout=5).strip())
        log(self.send("uorb_wifi_recorder start &", timeout=5).strip())
        try:
            self.conn, addr = self.listener.accept()
        except socket.timeout:
            raise RuntimeError("speaker did not connect to the audio TCP port within 15s")
        log(f"[audio] connected from {addr}")
        self.stream = AudioStream(self.conn, self.audio_q, self.stop_event,
                                  preprocess=self.preprocessor)
        self.stream.start()
        time.sleep(0.2)

    # ---------- speaker control / interrupt ----------
    def set_volume(self, n, quiet=False):
        n = max(0, min(100, int(n)))
        try:
            self.send(f"aivsproxy volume {n}", timeout=5)
        except Exception as e:
            log(f"[volume] set {n} failed: {e}")
            return False
        self.volume_current = n
        self.volume_known = True
        if not quiet:
            log(f"[volume] media volume -> {n}")
        return True

    def set_volume_reliable(self, n):
        """Set volume, reconnecting the telnet console once on failure."""
        for attempt in range(2):
            if self.set_volume(n, quiet=True):
                return True
            if attempt == 0:
                try:
                    self.reconnect_console()
                except Exception as e:
                    log(f"[volume] reconnect after set failure failed: {e}")
                    self.console = None
                    return False
                time.sleep(0.1)
        return False

    def suppress_cloud(self):
        if self.cloud_suppressed:
            return
        log("[interrupt] local mute + exit Xiaomi dialog (volume 0, soundBoxCtl exit)")
        try:
            if not self.cfg.get("interrupt", {}).get("mute_volume_first", True):
                self.request_local_exit()
                self.set_volume(0, quiet=True)
            else:
                self.set_volume(0, quiet=True)
                self.request_local_exit()
        except Exception as e:
            log(f"[interrupt] suppress warning: {e}")
        self.cloud_suppressed = True
        self.cloud_asr_resync = True
        self.cloud_asr_resync_awaken = self.cloud_watch_awaken or ""

    def mute_for_cloud_asr(self):
        if not self.cloud_asr_primary or self.cloud_suppressed or self.cloud_asr_muted:
            return
        log("[cloud-asr] muting during cloud ASR wait")
        try:
            if self.set_volume(0, quiet=True):
                self.cloud_asr_muted = True
                self.cloud_asr_muted_at = time.time()
            else:
                log("[cloud-asr] mute failed; leaving volume unchanged")
        except Exception as e:
            log(f"[cloud-asr] mute warning: {e}")

    def restore_asr_mute(self):
        if not self.cloud_asr_muted and not self.volume_restore_pending:
            return
        if self.cloud_suppressed:
            self.cloud_asr_muted = False
            self.cloud_asr_muted_at = 0.0
            return
        ok = self.set_volume_reliable(self.target_volume)
        if ok:
            self.cloud_asr_muted = False
            self.cloud_asr_muted_at = 0.0
            self.volume_restore_pending = False
            log(f"[cloud-asr] volume restored after ASR wait -> {self.target_volume}")
        else:
            self.cloud_asr_muted = True
            self.volume_restore_pending = True
            self.volume_retry_at = time.time() + 1.0
            log("[cloud-asr] volume restore failed; will retry")

    def request_local_exit(self):
        """Fire `aivsproxy soundBoxCtl 24 &` on the primary console.

        Trailing `&` returns the NSH prompt in ~60 ms while the local
        "退出小爱" query keeps running in a background task for ~8 s, so the
        audio loop is never blocked.  One telnet session only: extra sessions
        plus the speaker's voice stack can exhaust task slots (128 stock / 256 patched).
        """
        idx = self.cfg.get("interrupt", {}).get("soundbox_exit_index", 24)
        self.send(f"aivsproxy soundBoxCtl {idx} &", timeout=5)

    @staticmethod
    def _redact_log_line(line):
        line = re.sub(r"(token=)[^&\"\s]+", r"\1***", line)
        return line[:300]

    def check_control_requests(self):
        """Allow manual recovery without opening a second telnet session."""
        now = time.time()
        if now - self.last_control_check < 0.5:
            return
        self.last_control_check = now
        try:
            if self.control_file.exists():
                self.control_file.unlink()
                log("[control] exit_dialog requested via local control file")
                self.request_local_exit()
            if self.cmd_file.exists():
                cmd = self.cmd_file.read_text(encoding="utf-8", errors="replace").strip()
                self.cmd_file.unlink()
                if cmd:
                    log(f"[cmd] -> {cmd!r}")
                    try:
                        out = self.send(cmd, timeout=8)
                        log(f"[cmd] <- {out[:3000]!r}")
                    except Exception as e:
                        log(f"[cmd] failed: {e}")
            if self.dump_request_file.exists():
                self.dump_request_file.unlink()
                if self.stream is not None:
                    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                    dump_path = self.base_dir / "logs" / f"mic_dump_{stamp}.raw"
                    dump_path.parent.mkdir(parents=True, exist_ok=True)
                    self.stream.start_dump(str(dump_path), 10.0)
            if self.diag_file.exists():
                self.diag_file.unlink()
                log("[diag] requested")
                files_out = self.send("ls -l /tmp/aivs", timeout=4)
                log(f"[diag] ls /tmp/aivs: {files_out.strip()[:1500]!r}")
                for name in ("instruction.log", "event.log"):
                    size_out = self.send(f"ls -l /tmp/aivs/{name}", timeout=4)
                    m = re.search(r"(\d+)\s+/tmp/", size_out)
                    size = int(m.group(1)) if m else -1
                    log(f"[diag] {name} size={size}")
                    if 0 <= size <= 12000:
                        raw = self.send(f"cat /tmp/aivs/{name}", timeout=5)
                        lines = [ln.strip() for ln in raw.replace("\r", "").splitlines() if ln.strip()]
                        log(f"[diag] {name} lines={len(lines)}")
                        for ln in lines[-25:]:
                            log(f"[diag] {name}: {self._redact_log_line(ln)}")
                    elif size > 12000:
                        log(f"[diag] {name} too large to dump whole file")
        except Exception as e:
            log(f"[control] request failed: {e}")

    def restore_volume_after_interrupt(self):
        if not self.cloud_suppressed:
            return
        wait_s = float(self.cfg.get("interrupt", {}).get("wait_after_exit_s", 0.05))
        if wait_s > 0:
            time.sleep(wait_s)
        if not self.set_volume_reliable(self.target_volume):
            self.volume_restore_pending = True
            self.volume_retry_at = time.time() + 1.0
            log("[interrupt] volume restore failed; will retry")
            return
        self.cloud_suppressed = False
        self.cloud_asr_muted = False
        self.cloud_asr_muted_at = 0.0
        self.volume_restore_pending = False
        log(f"[interrupt] media volume restored -> {self.target_volume}")

    def force_volume_restore(self):
        ok = False
        try:
            ok = self.set_volume_reliable(self.target_volume)
        except Exception:
            ok = False
        self.cloud_suppressed = False
        self.cloud_asr_muted = False
        self.cloud_asr_muted_at = 0.0
        self.volume_restore_pending = not ok
        if not ok:
            self.volume_retry_at = time.time() + 1.0

    # ---------- cloud log polling ----------
    def _snapshot_aivs_logs(self):
        try:
            raw = self.send("cat /tmp/aivs/event.log; echo __SEP__; cat /tmp/aivs/instruction.log", timeout=3)
            return raw
        except Exception as e:
            log(f"[cloud-log] snapshot failed: {e}")
            return ""

    @staticmethod
    def _parse_aivs_logs(raw):
        texts = []
        queries = []
        for line in raw.replace("\r", "").splitlines():
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            HybridAssistant._collect_log_fields(obj, texts, queries, name="", namespace="")
        return texts, queries

    @staticmethod
    def _collect_log_fields(obj, texts, queries, name="", namespace=""):
        if isinstance(obj, dict):
            hdr = obj.get("header")
            if isinstance(hdr, dict):
                name = hdr.get("name") or name
                namespace = hdr.get("namespace") or namespace
            payload = obj.get("payload")
            if isinstance(payload, dict):
                text = payload.get("text")
                if isinstance(text, str) and text.strip():
                    if namespace == "SpeechSynthesizer" or name in ("Synthesize", "Speak"):
                        texts.append(text.strip())
                query = payload.get("query")
                if isinstance(query, str) and query.strip():
                    queries.append(query.strip())
            for key in ("payload", "context"):
                val = obj.get(key)
                if isinstance(val, dict):
                    HybridAssistant._collect_log_fields(val, texts, queries, name, namespace)
                elif isinstance(val, list):
                    for item in val:
                        HybridAssistant._collect_log_fields(item, texts, queries, name, namespace)
        elif isinstance(obj, list):
            for item in obj:
                HybridAssistant._collect_log_fields(item, texts, queries, name, namespace)

    @staticmethod
    def _parse_instruction_state(raw):
        """Return (latest awaken timestamp, latest ASR text, has_final, has_answer)."""
        awaken = None
        latest_text = ""
        has_final = False
        has_answer = False
        for line in (raw or "").replace("\r", "").splitlines():
            line = line.strip()
            if line.startswith("{awaken,time:"):
                m = re.search(r"\{awaken,time:([^}]+)\}", line)
                if m:
                    awaken = m.group(1).strip()
                    latest_text = ""
                    has_final = False
                    has_answer = False
                continue
            if not line.startswith("{"):
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            hdr = obj.get("header") if isinstance(obj, dict) else None
            if not isinstance(hdr, dict):
                continue
            name = hdr.get("name")
            if name == "RecognizeResult" and hdr.get("namespace") == "SpeechRecognizer":
                payload = obj.get("payload") or {}
                text = ""
                res = payload.get("results")
                if isinstance(res, list):
                    for item in res:
                        if isinstance(item, dict) and isinstance(item.get("text"), str):
                            text = item["text"]
                if text.strip():
                    latest_text = text.strip()
                if payload.get("is_final"):
                    has_final = True
            elif name in ("StartAnswer", "FinishAnswer"):
                has_answer = True
        return awaken, latest_text, has_final, has_answer

    @staticmethod
    def _parse_instruction_asr(raw):
        results = []
        last_text = {}
        for line in (raw or "").replace("\r", "").splitlines():
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            hdr = obj.get("header") if isinstance(obj, dict) else None
            if not isinstance(hdr, dict):
                continue
            if hdr.get("name") != "RecognizeResult" or hdr.get("namespace") != "SpeechRecognizer":
                continue
            payload = obj.get("payload") or {}
            dialog_id = hdr.get("dialog_id") or ""
            text = ""
            res = payload.get("results")
            if isinstance(res, list):
                for item in res:
                    if isinstance(item, dict) and isinstance(item.get("text"), str):
                        text = item["text"]
            text = text.strip()
            is_final = bool(payload.get("is_final"))
            if text:
                last_text[dialog_id] = text
            if is_final:
                # Xiaomi sometimes sends an empty final result after useful
                # partials.  Treat the last non-empty partial as that final so
                # short "请..." commands are not dropped silently.
                final_text = text or last_text.get(dialog_id, "")
                if final_text and (text or len(final_text) >= 2):
                    results.append({
                        "dialog_id": dialog_id,
                        "final": True,
                        "text": final_text,
                    })
                    last_text.pop(dialog_id, None)
            elif text:
                results.append({
                    "dialog_id": dialog_id,
                    "final": False,
                    "text": text,
                })
        return results

    def _snapshot_instruction_log(self):
        if self.console is None:
            return ""
        try:
            return self.send("cat /tmp/aivs/instruction.log", timeout=2)
        except Exception as e:
            log(f"[cloud-asr] snapshot failed: {e}")
            try:
                if self.console is not None:
                    self.console.close()
            except Exception:
                pass
            self.console = None
            return ""

    def poll_cloud_asr(self):
        """Use the speaker's own cloud ASR final text as a recognition fallback.

        Xiaomi's cloud ASR has beamforming/AGC and hears quiet room speech far
        better than raw Vosk on the recorder stream.  Poll instruction.log and
        route its final transcripts through the same command analyzer.
        """
        if self.cloud_asr_poll_s <= 0:
            return
        if self.console is None:
            return
        now = time.time()
        vad_active = bool(self.vad and getattr(self.vad, "in_speech", False)) \
            or (now - self.last_vad_activity < 2.0)
        watch_active = bool(self.cloud_watch_awaken and not self.cloud_watch_answered)
        interval = self.cloud_asr_poll_s if (vad_active or watch_active) else max(
            self.cloud_asr_poll_s, self.cloud_asr_idle_poll_s)
        if now - self.cloud_asr_last_poll < interval:
            return
        if self.cloud_suppressed or (now < self.suppress_until and not self.barge_in_poll):
            return
        self.cloud_asr_last_poll = now
        raw = self._snapshot_instruction_log()
        if not raw:
            return
        awaken, latest_text, has_final, has_answer = self._parse_instruction_state(raw)
        state = (awaken, latest_text, has_final, has_answer)
        if state != self.last_cloud_state or now - self.last_cloud_diag >= 20.0:
            self.last_cloud_state = state
            self.last_cloud_diag = now
            lines = [ln.strip() for ln in raw.replace("\r", "").splitlines() if ln.strip()]
            tail = " | ".join(self._redact_log_line(ln)[-120:] for ln in lines[-3:])
            log(
                f"[cloud-diag] chars={len(raw)} lines={len(lines)} awaken={awaken!r} "
                f"text={latest_text!r} final={has_final} answer={has_answer} tail={tail!r}"
            )
        if awaken:
            if (self.cloud_asr_primary and self.cloud_asr_baseline
                    and not self.cloud_suppressed
                    and awaken != self.cloud_asr_muted_awaken):
                self.cloud_asr_muted_awaken = awaken
                if self.cloud_asr_muted:
                    self.cloud_asr_muted_at = now
                else:
                    self.mute_for_cloud_asr()
            if awaken != self.cloud_watch_awaken:
                self.cloud_watch_awaken = awaken
                self.cloud_watch_activity = now
                self.cloud_watch_started_mono = time.monotonic()
                self.cloud_watch_last_text = latest_text
                self.cloud_watch_has_final = has_final
                # has_final is not an answer: a stalled cloud reply after ASR
                # final also leaves the speaker stuck on the listening face.
                self.cloud_watch_answered = has_answer
            else:
                changed = (latest_text != self.cloud_watch_last_text
                           or has_final != self.cloud_watch_has_final)
                if changed:
                    self.cloud_watch_last_text = latest_text
                    self.cloud_watch_has_final = has_final
                    self.cloud_watch_activity = now
                if has_answer and not self.cloud_watch_answered:
                    self.cloud_watch_answered = True
                    self.cloud_watch_activity = now
        elif self.cloud_watch_awaken:
            self.cloud_watch_awaken = ""
            self.cloud_watch_activity = 0.0
            self.cloud_watch_started_mono = 0.0
            self.cloud_watch_last_text = ""
            self.cloud_watch_has_final = False
            self.cloud_watch_answered = False
            self.restore_asr_mute()
        results = self._parse_instruction_asr(raw)
        finals = [r for r in results if r["final"]]
        if not self.cloud_asr_baseline or self.cloud_asr_resync:
            resync = self.cloud_asr_resync
            same_dialog = (not self.cloud_asr_baseline
                           or not awaken
                           or awaken == self.cloud_asr_resync_awaken)
            if same_dialog:
                for r in finals:
                    self.cloud_asr_seen.add((r["dialog_id"], r["text"]))
            self.cloud_asr_baseline = True
            self.cloud_asr_muted_awaken = awaken or ""
            if resync:
                self.cloud_asr_resync = False
                self.cloud_asr_resync_awaken = ""
                self.cloud_watch_activity = now
                self.cloud_watch_answered = True
                if same_dialog:
                    self.restore_asr_mute()
                log("[cloud-asr] resynced after local interrupt"
                    + ("" if same_dialog else " (new dialog kept)"))
        if (self.cloud_listen_timeout_s > 0 and self.cloud_watch_awaken
                and not self.cloud_watch_answered
                and now - self.cloud_watch_activity >= self.cloud_listen_timeout_s):
            age = now - self.cloud_watch_activity
            log(f"[cloud-watch] listening stuck for {age:.1f}s (awaken={self.cloud_watch_awaken}); sending local exit")
            try:
                self.request_local_exit()
            except Exception as e:
                log(f"[cloud-watch] exit failed: {e}")
            self.cloud_watch_answered = True
            self.restore_asr_mute()
        if not self.cloud_asr_baseline:
            return
        if self.cloud_asr_resync:
            return
        for r in finals:
            key = (r["dialog_id"], r["text"])
            if key in self.cloud_asr_seen:
                continue
            self.cloud_asr_seen.add(key)
            if len(self.cloud_asr_seen) > 300:
                self.cloud_asr_seen = set(list(self.cloud_asr_seen)[-100:])
            if self.cloud_suppressed:
                continue
            if self.awaiting_cloud_until > time.time() and not self.cloud_failure_handled:
                continue
            text = r["text"].strip()
            norm = normalize_match(text)
            if not norm or norm == "退出小爱":
                self.restore_asr_mute()
                continue
            fb_norm, fb_ts = self.last_local_fallback
            if (fb_norm and time.time() - fb_ts < 8.0
                    and (norm == fb_norm
                         or difflib.SequenceMatcher(None, norm, fb_norm).ratio() >= 0.6)):
                log(f"[cloud-asr] skip late cloud final after local fallback: {text!r}")
                self.restore_asr_mute()
                continue
            log(f"[cloud-asr] final={text!r} dialog={r['dialog_id']}")
            if self._is_recent_vosk_duplicate(norm):
                log(f"[cloud-asr] skip duplicate of recent local trigger: {text!r}")
                self.restore_asr_mute()
                continue
            utt = Utterance(pcm=b"", raw_text=text, text=norm, duration=0.0,
                            rms_avg=0.0, rms_peak=0.0, source="cloud_asr",
                            asr_latency_s=(max(0.0, time.monotonic() - self.cloud_watch_started_mono)
                                           if self.cloud_watch_started_mono else 0.0))
            if (self.barge_in_poll
                    and (not self.active_reply_awaken
                         or self.cloud_watch_awaken != self.active_reply_awaken)):
                log(f"[barge-in] command during playback: {text!r} dialog={r['dialog_id']}")
                self.pending_barge_utterance = utt
                self.stop_current_playback("barge-in")
                continue
            prev_followup = self.current_followup
            self.current_followup = True
            try:
                self.handle_utterance(utt)
            except Exception as e:
                log(f"[cloud-asr] handle failed: {e}")
                self.force_volume_restore()
            finally:
                self.current_followup = prev_followup

        # Safety net: a wake that muted the speaker must never stay muted if
        # the cloud answered without a parseable final or the log rotated.
        if self.cloud_asr_muted and not self.cloud_suppressed:
            cur = time.time()
            age = cur - self.cloud_asr_muted_at if self.cloud_asr_muted_at else 0.0
            answered_idle = (self.cloud_watch_answered
                             and cur - self.cloud_watch_activity >= 1.0)
            if ((self.cloud_asr_mute_timeout_s > 0 and age >= self.cloud_asr_mute_timeout_s)
                    or answered_idle):
                log(f"[cloud-asr] unmute watchdog (age={age:.1f}s answered={self.cloud_watch_answered})")
                self.restore_asr_mute()

    def _is_recent_vosk_duplicate(self, norm):
        now = time.time()
        for qn, ts in list(self.recent_vosk_triggers):
            if now - ts > 20:
                continue
            if qn == norm or qn in norm or norm in qn:
                return True
            if difflib.SequenceMatcher(None, qn, norm).ratio() >= 0.55:
                return True
        return False

    def _matches_cloud_failure(self, text):
        t = normalize_match(text)
        if not t or len(t) > 100:
            return False
        return any(p.search(t) for p in self.cloud_failure_patterns)

    def poll_cloud_logs(self):
        now = time.time()
        if now < self.awaiting_cloud_until and not self.cloud_failure_handled:
            if now - self.cloud_last_poll < float(self.cfg.get("cloud_log_poll_s", 0.25)):
                return
            self.cloud_last_poll = now
            raw = self._snapshot_aivs_logs()
            texts, queries = self._parse_aivs_logs(raw)
            for q in queries:
                qn = normalize_match(q)
                if not qn or qn == "退出小爱" or qn in self.cloud_seen_queries:
                    continue
                self.cloud_seen_queries.add(qn)
                self.last_user_query = q.strip()
                log(f"[cloud-log] query={q!r}")
            for text in texts:
                t = text.strip()
                if not t or t in self.cloud_seen_tts:
                    continue
                if t in self.cloud_log_baseline_texts:
                    self.cloud_seen_tts.add(t)
                    continue
                self.cloud_seen_tts.add(t)
                log(f"[cloud-log] tts={t!r}")
                if self._matches_cloud_failure(t):
                    self.trigger_cloud_fallback(f"log:{t}", tts_text=t, tts_start=now)
                    return
                else:
                    # A normal cloud answer was observed; stop waiting.
                    self.awaiting_cloud_until = 0.0
                    return

    # ---------- Home Assistant smart-home tools ----------
    def _ha_control_url_token(self):
        ha = self.cfg.get("ha") or {}
        return (ha.get("url") or "").rstrip("/"), ha.get("token") or ""

    def _ha_timeout(self, default=8.0):
        cfg = self.ha_control_cfg or {}
        try:
            return max(1.0, float(cfg.get("timeout", default)))
        except (TypeError, ValueError):
            return default

    def _ha_api_request(self, method, path, payload=None, timeout=None):
        base, token = self._ha_control_url_token()
        if not base or not token:
            raise RuntimeError("Home Assistant 配置不完整")
        data = None
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            base + path, data=data, method=method,
            headers={"Authorization": "Bearer " + token,
                     "Content-Type": "application/json"})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=timeout or self._ha_timeout()) as resp:
            raw = resp.read()
        if not raw:
            return None
        return json.loads(raw.decode("utf-8"))

    def _ha_states(self, force=False):
        try:
            ttl = max(0.0, float((self.ha_control_cfg or {}).get("cache_ttl_s", 15.0)))
        except (TypeError, ValueError):
            ttl = 15.0
        now = time.time()
        if (not force and self._ha_states_cache is not None
                and now - self._ha_states_ts < ttl):
            return self._ha_states_cache
        data = self._ha_api_request("GET", "/api/states")
        if not isinstance(data, list):
            raise RuntimeError("Home Assistant /api/states 返回格式异常")
        self._ha_states_cache = data
        self._ha_states_ts = time.time()
        return data

    def _ha_aliases(self):
        raw = (self.ha_control_cfg or {}).get("entity_aliases") or {}
        out = {}
        if isinstance(raw, dict):
            for k, v in raw.items():
                if isinstance(k, str) and isinstance(v, str) and k.strip() and v.strip():
                    out[normalize_match(k)] = v.strip().lower()
        return out

    def _ha_allowed_domains(self):
        cfg = self.ha_control_cfg or {}
        allow = cfg.get("allow_domains")
        if allow is None:
            allow = HA_DEFAULT_ALLOW_DOMAINS
        deny = cfg.get("deny_domains")
        if deny is None:
            deny = HA_DEFAULT_DENY_DOMAINS
        allow_set = {str(x).strip().lower() for x in allow if str(x).strip()}
        deny_set = {str(x).strip().lower() for x in deny if str(x).strip()}
        return allow_set - deny_set

    def _ha_allowed_services(self, domain):
        cfg = self.ha_control_cfg or {}
        custom = cfg.get("allowed_services") or {}
        if isinstance(custom, dict) and domain in custom:
            return {str(x).strip().lower() for x in (custom.get(domain) or []) if str(x).strip()}
        return set(HA_DEFAULT_SERVICES.get(domain, []))

    @staticmethod
    def _ha_match_score(query, texts):
        q = normalize_match(query or "")
        if not q:
            return 0.0
        core = re.sub(
            r"(?:请|帮我|帮忙|把|一下|那个|的|打开|关闭|关掉|开启|调到|调成|设置成|设置)",
            "", q)
        best = 0.0
        for text in texts:
            t = normalize_match(text or "")
            if not t:
                continue
            if q == t or (core and core == t):
                return 100.0
            if q in t or (core and core in t):
                best = max(best, 85.0 + len(core or q) / max(1.0, len(t)) * 10.0)
            elif t in q:
                best = max(best, 75.0 + len(t) / max(1.0, len(q)) * 10.0)
            else:
                if core:
                    chars = set(core)
                    ratio = sum(1 for ch in chars if ch in t) / max(1, len(chars))
                    if ratio >= 0.5:
                        best = max(best, 40.0 + ratio * 20.0)
                ratio = difflib.SequenceMatcher(None, core or q, t).ratio()
                if ratio >= 0.45:
                    best = max(best, ratio * 50.0)
        return best

    def _ha_brief(self, st, aliases=None):
        eid = str(st.get("entity_id") or "")
        attrs = st.get("attributes") or {}
        name = attrs.get("friendly_name") or eid
        extras = []
        for key in HA_ENTITY_ATTR_KEYS:
            if key in attrs and attrs[key] not in (None, "", []):
                val = attrs[key]
                if isinstance(val, (list, dict)):
                    val = json.dumps(val, ensure_ascii=False)
                extras.append(f"{key}={val}")
        alias_list = []
        if aliases:
            for alias, target in aliases.items():
                if target == eid.lower():
                    alias_list.append(alias)
        alias_txt = f" 别名={','.join(alias_list)}" if alias_list else ""
        extra_txt = ("; " + ", ".join(extras[:8])) if extras else ""
        return f"- {eid} | 名称={name}{alias_txt} | 状态={st.get('state')}{extra_txt}"

    def ha_list_entities(self, query="", domain="", limit=10):
        if not self.ha_control_enabled:
            return "Home Assistant 智能家居控制未启用"
        try:
            states = self._ha_states()
        except urllib.error.HTTPError as e:
            log(f"[ha-tool] list HTTP {e.code}")
            return f"查询 Home Assistant 失败（HTTP {e.code}）"
        except Exception as e:
            log(f"[ha-tool] list failed: {e}")
            return f"查询 Home Assistant 失败：{e}"
        query = str(query or "").strip()
        domain = str(domain or "").strip().lower()
        try:
            limit = max(1, min(30, int(limit or 10)))
        except (TypeError, ValueError):
            limit = 10
        aliases = self._ha_aliases()
        alias_target = aliases.get(normalize_match(query)) if query else None
        if not query and not domain:
            counts = {}
            allowed = self._ha_allowed_domains()
            for st in states:
                eid = str(st.get("entity_id") or "")
                dom = eid.split(".", 1)[0].lower() if "." in eid else ""
                if dom in allowed:
                    counts[dom] = counts.get(dom, 0) + 1
            summary = ", ".join(f"{d}={c}" for d, c in sorted(counts.items())) or "无"
            return f"可控制的 Home Assistant 域：{summary}。请提供 query 或 domain 来搜索实体。"
        scored = []
        for st in states:
            eid = str(st.get("entity_id") or "")
            if not eid or "." not in eid:
                continue
            dom = eid.split(".", 1)[0].lower()
            if domain and dom != domain:
                continue
            attrs = st.get("attributes") or {}
            name = str(attrs.get("friendly_name") or "")
            if alias_target and eid.lower() != alias_target:
                continue
            alias_list = [a for a, target in aliases.items() if target == eid.lower()]
            if query:
                score = self._ha_match_score(query, [name, eid] + alias_list)
                if score <= 0:
                    continue
            else:
                score = 1.0
            scored.append((score, eid, st))
        scored.sort(key=lambda item: (-item[0], item[1]))
        if scored:
            top = scored[0][0]
            if top >= 80.0:
                cutoff = max(80.0, top * 0.85)
            else:
                cutoff = max(30.0, top * 0.7)
            scored = [item for item in scored if item[0] >= cutoff]
            allowed = self._ha_allowed_domains()

            def _sort_key(item):
                score, eid, _ = item
                dom = eid.split(".", 1)[0].lower()
                return (0 if dom in allowed else 1, -score, eid)

            scored.sort(key=_sort_key)
        if not scored:
            return f"没有找到匹配的实体（query={query!r}, domain={domain!r}）。"
        lines = [f"匹配到 {len(scored)} 个实体（显示前 {min(len(scored), limit)} 个）："]
        for _, _, st in scored[:limit]:
            lines.append(self._ha_brief(st, aliases))
        log(f"[ha-tool] list query={query!r} domain={domain!r} -> {len(scored)} matches")
        return "\n".join(lines)

    def _resolve_ha_entity(self, value, states, aliases):
        raw = str(value or "").strip()
        if not raw:
            return None
        key = normalize_match(raw)
        if key in aliases:
            return aliases[key]
        low = raw.lower()
        if re.match(r"^[a-z_]+\.[a-z0-9_]+$", low):
            return low
        hits = []
        for st in states:
            eid = str(st.get("entity_id") or "").lower()
            name = normalize_match(str((st.get("attributes") or {}).get("friendly_name") or ""))
            if key and key == name:
                hits.append(eid)
        for alias, target in aliases.items():
            if alias == key:
                hits.append(target)
        unique = list(dict.fromkeys(hits))
        return unique[0] if len(unique) == 1 else None

    def ha_call_service(self, domain, service, entity_id, service_data=None):
        if not self.ha_control_enabled:
            return "Home Assistant 智能家居控制未启用"
        domain = str(domain or "").strip().lower()
        service = str(service or "").strip().lower()
        if not re.match(r"^[a-z_]+$", domain) or not re.match(r"^[a-z_]+$", service):
            return "服务参数不合法：domain/service 必须是 Home Assistant 标识符"
        allowed_domains = self._ha_allowed_domains()
        if domain not in allowed_domains:
            return (f"不允许控制 {domain} 域；当前允许："
                    f"{', '.join(sorted(allowed_domains))}")
        allowed_services = self._ha_allowed_services(domain)
        if service not in allowed_services:
            return (f"不允许执行 {domain}.{service}；"
                    f"当前允许的服务：{', '.join(sorted(allowed_services)) or '无'}")
        if service_data is None:
            data = {}
        elif isinstance(service_data, dict):
            data = dict(service_data)
        else:
            return "service_data 必须是对象"
        try:
            if len(json.dumps(data, ensure_ascii=False)) > 4096:
                return "service_data 过大"
        except (TypeError, ValueError):
            return "service_data 无法序列化"
        try:
            states = self._ha_states()
        except urllib.error.HTTPError as e:
            log(f"[ha-tool] state fetch HTTP {e.code}")
            return f"读取 Home Assistant 实体失败（HTTP {e.code}）"
        except Exception as e:
            log(f"[ha-tool] state fetch failed: {e}")
            return f"读取 Home Assistant 实体失败：{e}"
        if isinstance(entity_id, (list, tuple)):
            raw_ids = [str(x).strip() for x in entity_id if str(x).strip()]
        else:
            raw_ids = [x.strip() for x in re.split(r"[,，\s]+", str(entity_id or "")) if x.strip()]
        if not raw_ids:
            return "缺少 entity_id"
        aliases = self._ha_aliases()
        state_map = {str(st.get("entity_id") or "").lower(): st for st in states}
        resolved = []
        for raw in raw_ids:
            eid = self._resolve_ha_entity(raw, states, aliases)
            if not eid:
                try:
                    states = self._ha_states(force=True)
                    state_map = {str(st.get("entity_id") or "").lower(): st for st in states}
                except Exception:
                    pass
                eid = self._resolve_ha_entity(raw, states, aliases)
            if not eid:
                return f"未找到实体：{raw}（请先用 ha_list_entities 搜索）"
            if eid not in state_map:
                return f"Home Assistant 中不存在实体：{eid}"
            if eid.split(".", 1)[0].lower() != domain:
                return f"实体 {eid} 不属于 {domain} 域"
            resolved.append(eid)
        allow_entities = self.ha_control_cfg.get("allowed_entities")
        if allow_entities:
            allow_set = {str(x).strip().lower() for x in allow_entities if str(x).strip()}
            for eid in resolved:
                if eid not in allow_set:
                    return f"实体 {eid} 不在 ha_control.allowed_entities 白名单内"
        payload = dict(data)
        payload.pop("entity_id", None)
        payload["entity_id"] = resolved[0] if len(resolved) == 1 else resolved
        try:
            result = self._ha_api_request(
                "POST", f"/api/services/{domain}/{service}", payload,
                timeout=self._ha_timeout(10.0))
        except urllib.error.HTTPError as e:
            body = ""
            try:
                body = e.read().decode("utf-8", "replace")[:200]
            except Exception:
                pass
            log(f"[ha-tool] call {domain}.{service} HTTP {e.code}: {body[:120]}")
            return f"Home Assistant 调用失败（HTTP {e.code}）：{body}"
        except Exception as e:
            log(f"[ha-tool] call {domain}.{service} failed: {e}")
            return f"Home Assistant 调用失败：{e}"
        self._ha_states_cache = None
        self._ha_states_ts = 0.0
        changed = []
        if isinstance(result, list):
            for st in result:
                if isinstance(st, dict) and st.get("entity_id"):
                    eid = str(st.get("entity_id"))
                    attrs = st.get("attributes") or {}
                    changed.append(f"{attrs.get('friendly_name') or eid}({eid})={st.get('state')}")
        names = []
        for eid in resolved:
            attrs = (state_map.get(eid) or {}).get("attributes") or {}
            names.append(str(attrs.get("friendly_name") or eid))
        checks = self._ha_verification_checks(domain, service, resolved, payload)
        verified = None
        if checks:
            verified = self._ha_verify_action(checks, result, payload)
        log(f"[ha-tool] call {domain}.{service} entities={resolved} "
            f"data_keys={sorted(k for k in payload if k != 'entity_id')} "
            f"-> accepted verified={verified}")
        detail = ("；状态：" + ", ".join(changed[:8])) if changed else ""
        if verified is False:
            return (f"已提交 {domain}.{service}，目标：{', '.join(names)}，"
                    f"但暂未确认设备状态变化（可能设备离线或响应较慢）{detail}")
        return f"已执行 {domain}.{service}，目标：{', '.join(names)}{detail}"

    def _ha_verification_checks(self, domain, service, resolved, data):
        """Build observable state predicates for common HA services."""
        checks = []
        if service in ("turn_on", "turn_off") and domain in (
                "light", "switch", "fan", "climate", "input_boolean", "humidifier",
                "media_player"):
            want_on = service == "turn_on"
            for eid in resolved:
                def check(st, eid=eid, want_on=want_on):
                    state = str((st or {}).get("state") or "").lower()
                    if not state or state in ("unavailable", "unknown"):
                        return False
                    if domain == "climate" and want_on:
                        return state != "off"
                    return state != "off" if want_on else state == "off"
                checks.append((eid, check))
        elif service == "set_temperature" and "temperature" in data:
            want = float(data["temperature"])
            for eid in resolved:
                def check(st, eid=eid, want=want):
                    val = ((st or {}).get("attributes") or {}).get("temperature")
                    try:
                        return val is not None and abs(float(val) - want) <= 0.6
                    except (TypeError, ValueError):
                        return False
                checks.append((eid, check))
        elif service == "set_hvac_mode" and "hvac_mode" in data:
            want = str(data["hvac_mode"]).lower()
            for eid in resolved:
                checks.append((eid, lambda st, want=want: str((st or {}).get("state") or "").lower() == want))
        elif service == "set_fan_mode" and "fan_mode" in data:
            want = str(data["fan_mode"]).lower()
            for eid in resolved:
                def check(st, want=want):
                    val = ((st or {}).get("attributes") or {}).get("fan_mode")
                    return val is not None and str(val).lower() == want
                checks.append((eid, check))
        elif service == "set_humidity" and "humidity" in data:
            want = float(data["humidity"])
            for eid in resolved:
                def check(st, want=want):
                    val = ((st or {}).get("attributes") or {}).get("target_humidity")
                    try:
                        return val is not None and abs(float(val) - want) <= 1.0
                    except (TypeError, ValueError):
                        return False
                checks.append((eid, check))
        elif domain == "media_player" and service == "volume_set" and "volume_level" in data:
            want = float(data["volume_level"])
            for eid in resolved:
                def check(st, want=want):
                    val = ((st or {}).get("attributes") or {}).get("volume_level")
                    try:
                        return val is not None and abs(float(val) - want) <= 0.02
                    except (TypeError, ValueError):
                        return False
                checks.append((eid, check))
        elif service == "set_percentage" and "percentage" in data:
            want = float(data["percentage"])
            for eid in resolved:
                def check(st, want=want):
                    val = ((st or {}).get("attributes") or {}).get("percentage")
                    try:
                        return val is not None and abs(float(val) - want) <= 1.0
                    except (TypeError, ValueError):
                        return False
                checks.append((eid, check))
        elif service == "volume_mute" and "is_volume_muted" in data:
            want = bool(data["is_volume_muted"])
            for eid in resolved:
                def check(st, want=want):
                    val = ((st or {}).get("attributes") or {}).get("is_volume_muted")
                    return val is not None and bool(val) == want
                checks.append((eid, check))
        return checks

    def _ha_verify_action(self, checks, result, payload):
        """Verify observed device state; returns True/False (None = not verifiable)."""
        if not checks:
            return None
        cfg = self.ha_control_cfg or {}
        try:
            timeout = max(0.0, float(cfg.get("verify_timeout_s", 1.2)))
        except (TypeError, ValueError):
            timeout = 1.2

        def satisfied(states):
            smap = {str(st.get("entity_id") or "").lower(): st
                    for st in (states or []) if isinstance(st, dict)}
            for eid, pred in checks:
                st = smap.get(eid.lower())
                if st is None:
                    return False
                try:
                    if not pred(st):
                        return False
                except Exception:
                    return False
            return True

        if isinstance(result, list) and result and satisfied(result):
            return True
        deadline = time.monotonic() + timeout
        while True:
            try:
                states = self._ha_states(force=True)
                if satisfied(states):
                    return True
            except Exception as e:
                log(f"[ha-tool] verify state fetch warning: {e}")
            if time.monotonic() >= deadline:
                return False
            time.sleep(min(0.25, max(0.05, timeout / 8.0 or 0.1)))

    # ---------- local fast path for simple AC commands ----------
    @staticmethod
    def _ha_fmt_temp(value):
        try:
            f = float(value)
        except (TypeError, ValueError):
            return str(value)
        return str(int(f)) if f.is_integer() else f"{f:.1f}"

    def _ha_direct_ac_action(self, query):
        if not self.ha_control_enabled:
            return None
        q = normalize_match(query)
        if "空调" not in q or "549" in q:
            return None
        target = self._ha_aliases().get(normalize_match("空调"))
        if not target or not target.startswith("climate."):
            return None
        q_temp = re.sub(
            r"[\s，。！？、,!?;；:：\"'“”‘’()（）\[\]【】<>《》~～·…\-—]+",
            "", query or "").replace("小艾", "小爱").replace("晓爱", "小爱").lower()
        m = re.search(
            r"(?:温度)?(?:调到|调成|调至|调为|开到|设定为|设定成|设为|设成|设置成|设置为|设定|设置)(\d+(?:\.\d+)?)度?",
            q_temp)
        if m and not re.search(r"(?:多少|几)度", q):
            return {"kind": "set_temperature", "temp": float(m.group(1)), "target": target}
        m = re.search(
            r"(?:调到|调成|切换到|切到|设为|设成)(制冷|制热|除湿|送风|自动|冷风|热风)(?:模式)?",
            q)
        if m:
            return {"kind": "set_hvac_mode", "mode_name": m.group(1), "target": target}
        if re.search(r"(?:多少度|几度|什么模式|状态|怎么样|温度|湿度|开着吗|开着没|开了吗|开了没|关着吗|关着没|关了吗|关了没|开没开|开着|关着|制冷还是制热|制热还是制冷|模式|^空调$)", q) or re.search(r"(?:查询|查一下|看看|看一下).{0,8}空调", q):
            return {"kind": "query", "target": target}
        if re.search(r"(?:关闭|关掉|关一下|关了|关)空调|空调(?:关闭|关掉|关一下|关了|关)", q):
            return {"kind": "turn_off", "target": target}
        if re.search(r"(?:打开|开启|开一下|开了|开)空调|空调(?:打开|开启|开一下|开了|开)", q):
            return {"kind": "turn_on", "target": target}
        return None

    def _ha_direct_find_state(self, target, force=False):
        states = self._ha_states(force=force)
        for st in states:
            if str(st.get("entity_id") or "").lower() == target.lower():
                return st
        return None

    def _ha_direct_ac_status(self, target):
        st = self._ha_direct_find_state(target, force=True)
        if not st:
            return "没有找到本地空调实体。"
        attrs = st.get("attributes") or {}
        state = str(st.get("state") or "")
        current = attrs.get("current_temperature")
        if current is None:
            current = attrs.get("indoor_temperature")
        target_temp = attrs.get("temperature")
        if state == "off":
            parts = ["空调现在是关着的"]
        else:
            mode = HA_AC_MODE_NAMES.get(state, state or "未知")
            parts = [f"空调现在开着，{mode}模式"]
            if target_temp is not None:
                parts.append(f"设定{self._ha_fmt_temp(target_temp)}度")
        if current is not None:
            parts.append(f"屋里{self._ha_fmt_temp(current)}度")
        return "，".join(parts) + "。"

    def _ha_direct_ac_control(self, action):
        target = action["target"]
        kind = action["kind"]
        if kind == "set_temperature":
            temp = action["temp"]
            st = self._ha_direct_find_state(target, force=True)
            attrs = (st or {}).get("attributes") or {}
            lo = attrs.get("min_temp", 16)
            hi = attrs.get("max_temp", 30)
            if temp < float(lo) or temp > float(hi):
                return f"空调温度只能设置在{self._ha_fmt_temp(lo)}到{self._ha_fmt_temp(hi)}度之间。"
            result = self.ha_call_service(
                "climate", "set_temperature", target, {"temperature": temp})
            if result.startswith("已执行"):
                return f"好的，空调温度调到{self._ha_fmt_temp(temp)}度。"
            return result
        if kind == "set_hvac_mode":
            mode_name = action["mode_name"]
            mode = HA_AC_MODE_KEYS.get(mode_name)
            if not mode:
                return f"不支持的空调模式：{mode_name}。"
            st = self._ha_direct_find_state(target, force=True)
            attrs = (st or {}).get("attributes") or {}
            modes = attrs.get("hvac_modes") or []
            if modes and mode not in modes:
                return f"这台空调不支持{mode_name}模式。"
            result = self.ha_call_service(
                "climate", "set_hvac_mode", target, {"hvac_mode": mode})
            if result.startswith("已执行"):
                return f"好的，空调已切换到{mode_name}模式。"
            return result
        if kind == "turn_off":
            result = self.ha_call_service("climate", "turn_off", target)
            return "好的，空调已关闭。" if result.startswith("已执行") else result
        if kind == "turn_on":
            result = self.ha_call_service("climate", "turn_on", target)
            return "好的，空调已打开。" if result.startswith("已执行") else result
        return None

    def handle_ha_direct_query(self, query):
        action = self._ha_direct_ac_action(query)
        if action is None:
            return None
        try:
            if action["kind"] == "query":
                reply = self._ha_direct_ac_status(action["target"])
            else:
                reply = self._ha_direct_ac_control(action)
            log(f"[ha-direct] {action['kind']} query={query!r} -> {reply!r}")
            return reply
        except urllib.error.HTTPError as e:
            log(f"[ha-direct] HTTP {e.code}")
            return f"Home Assistant 请求失败（HTTP {e.code}）。"
        except Exception as e:
            log(f"[ha-direct] failed: {e}")
            return "Home Assistant 暂时连不上。"

    # ---------- TTS via HA ----------
    def estimate_tts_seconds(self, text):
        n = len(re.sub(r"\s", "", text or ""))
        cps = float(self.cfg.get("tts_chars_per_second", 4.5)) or 4.5
        extra = float(self.cfg.get("tts_extra_seconds", 0.8))
        return max(0.4, min(45.0, n / cps + extra))

    def ha_tts(self, text):
        ha = self.cfg.get("ha") or {}
        url = ha.get("url", "").rstrip("/") + "/api/services/notify/send_message"
        token = ha.get("token", "")
        entity = ha.get("notify_entity", "")
        if not url or not token or not entity:
            log("[ha-tts] HA config incomplete")
            return False
        # Quote as a YAML/JSON scalar because Xiaomi Home's notify entity parses message as YAML.
        message = json.dumps(text, ensure_ascii=False)
        payload = {"entity_id": entity, "message": message}
        req = urllib.request.Request(
            url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=12) as resp:
                resp.read()
            log(f"[ha-tts] sent ({self.estimate_tts_seconds(text):.1f}s est): {text}")
            return True
        except Exception as e:
            log(f"[ha-tts] request failed: {e}")
            return False

    def _trace_mark(self, stage):
        trace = getattr(self, "active_trace", None)
        if trace is None:
            return
        try:
            if stage == "playback_finished" or stage not in trace.stages:
                trace.mark(stage)
        except Exception:
            pass

    def is_playback_cancelled(self, epoch=None):
        if epoch is None:
            epoch = getattr(self, "playback_epoch", 0)
        return epoch != getattr(self, "playback_epoch", 0) or bool(
            getattr(self, "stop_event", None) and self.stop_event.is_set())

    def cancel_playback(self, reason="cancel"):
        self.playback_epoch = getattr(self, "playback_epoch", 0) + 1
        self.suppress_until = 0.0
        self.reply_cancelled = True
        self._trace_mark("playback_finished")
        log(f"[barge-in] cancel current playback ({reason}) epoch={self.playback_epoch}")

    def stop_current_playback(self, reason="barge-in"):
        """Stop our TTS/stream and exit the current speaker dialog now."""
        self.cancel_playback(reason)
        if not self.cloud_suppressed:
            self.suppress_cloud()
        else:
            self.cloud_asr_resync = True
            self.cloud_asr_resync_awaken = self.cloud_watch_awaken or ""

    def process_pending_barge(self):
        utt = getattr(self, "pending_barge_utterance", None)
        if utt is None:
            return False
        self.pending_barge_utterance = None
        log(f"[barge-in] processing interrupted command: {utt.text!r}")
        prev_followup = self.current_followup
        self.current_followup = True
        try:
            self.handle_utterance(utt)
        except Exception as e:
            log(f"[barge-in] handle failed: {e}")
            self.force_volume_restore()
        finally:
            self.current_followup = prev_followup
        return True

    def drain_audio(self):
        while True:
            try:
                self.audio_q.get_nowait()
            except queue.Empty:
                break

    def sleep_draining(self, seconds):
        end = time.time() + max(0.0, seconds)
        while time.time() < end and not self.stop_event.is_set():
            self.drain_audio()
            time.sleep(0.05)

    def wait_playback(self, seconds, epoch=None):
        """Wait for estimated playback duration while polling for barge-in."""
        if epoch is None:
            epoch = getattr(self, "playback_epoch", 0)
        end = time.time() + max(0.0, seconds)
        prev_barge = getattr(self, "barge_in_poll", False)
        self.barge_in_poll = True
        try:
            while time.time() < end and not self.is_playback_cancelled(epoch):
                self.drain_audio()
                try:
                    self.poll_cloud_asr()
                except Exception as e:
                    log(f"[barge-in] poll warning: {e}")
                time.sleep(0.05)
        finally:
            self.barge_in_poll = prev_barge
        return not self.is_playback_cancelled(epoch)

    def speak_reply(self, text, wait=True):
        text = clean_for_tts(text)
        if not text:
            return False
        epoch = getattr(self, "playback_epoch", 0)
        self.reply_cancelled = False
        self._trace_mark("tts_started")
        if self.args.no_speak:
            if self.cloud_suppressed:
                self.restore_volume_after_interrupt()
            log(f"[tts] --no-speak: {text}")
            self._trace_mark("first_audio_ready")
            self._trace_mark("playback_started")
            self._trace_mark("playback_finished")
            return True
        if self.cloud_suppressed:
            self.restore_volume_after_interrupt()
        elif self.cloud_asr_muted:
            self.restore_asr_mute()
        self.active_reply_awaken = self.cloud_watch_awaken or ""
        ok = self.ha_tts(text)
        if not ok:
            if self.cloud_suppressed:
                self.restore_volume_after_interrupt()
            return False
        self._trace_mark("first_audio_ready")
        self._trace_mark("playback_started")
        dur = self.estimate_tts_seconds(text)
        if wait:
            self.suppress_until = time.time() + dur
            self.drain_audio()
            if self.vad:
                self.vad.reset()
            self.wait_playback(dur + 0.15, epoch)
            self.suppress_until = 0.0
            self.drain_audio()
            if self.vad:
                self.vad.reset()
        self._trace_mark("playback_finished")
        return not self.is_playback_cancelled(epoch)

    def speak_stream_chunk(self, text):
        """Speak one streamed sentence/piece; next call replaces the previous TTS."""
        text = clean_for_tts(text)
        if not text:
            return False
        epoch = getattr(self, "playback_epoch", 0)
        if self.is_playback_cancelled(epoch):
            return False
        self._trace_mark("tts_started")
        if self.args.no_speak:
            if self.cloud_suppressed:
                self.restore_volume_after_interrupt()
            log(f"[tts:stream] --no-speak: {text}")
            self._trace_mark("first_audio_ready")
            self._trace_mark("playback_started")
            self._trace_mark("playback_finished")
            return True
        if self.cloud_suppressed:
            self.restore_volume_after_interrupt()
        elif self.cloud_asr_muted:
            self.restore_asr_mute()
        self.active_reply_awaken = self.cloud_watch_awaken or ""
        ok = self.ha_tts(text)
        if not ok:
            if self.cloud_suppressed:
                self.restore_volume_after_interrupt()
            return False
        self._trace_mark("first_audio_ready")
        self._trace_mark("playback_started")
        dur = self.estimate_tts_seconds(text)
        self.suppress_until = time.time() + dur
        if self.vad:
            self.vad.reset()
        completed = self.wait_playback(dur + 0.1, epoch)
        self.suppress_until = 0.0
        self.drain_audio()
        if self.vad:
            self.vad.reset()
        self._trace_mark("playback_finished")
        return completed

    def speak_text_chunked(self, text, max_chars=36):
        spp = StreamingSpeaker(self, max_chars=max_chars)
        spp.feed(text)
        spp.flush()
        return spp.spoke_any

    # ---------- LLM ----------
    def render_system_prompt(self):
        cfg = self.cfg
        bot = cfg.get("bot") or {}
        master = cfg.get("master") or {}
        room = cfg.get("room") or {}
        now = datetime.now()
        weekday = "一二三四五六日"[now.weekday()]
        values = {
            "botName": bot.get("name", "Miyu"),
            "botProfile": bot.get("profile", ""),
            "masterName": master.get("name", "Shiroko"),
            "masterProfile": master.get("profile", ""),
            "roomName": room.get("name", "客厅"),
            "roomIntroduction": room.get("introduction", ""),
            "time": now.strftime("%Y年%m月%d日 %H:%M") + f" 星期{weekday}",
            "shortTermMemory": "",
            "longTermMemory": "",
            "messages": "",
        }
        template = cfg.get("system_template") or (
            "你是{{botName}}，{{botProfile}}。{{masterName}}是你的主人，{{masterProfile}}。"
            "现在在{{roomName}}：{{roomIntroduction}} 当前时间：{{time}}"
        )
        out = template
        for k, v in values.items():
            out = out.replace("{{" + k + "}}", str(v))
        if (cfg.get("web") or {}).get("enabled", True):
            out += (
                "\n\n你可以调用 web_search 和 fetch_url 工具联网获取实时或不确定的信息。"
                "遇到天气、新闻、价格、版本、近期事件、事实核查或用户给出网址时，优先联网查证，不要编造搜索结果。"
                "需要调用工具时直接发起工具调用，不要先输出过程解说；拿到结果后再用简洁口语回答。"
                "回复会直接转成音箱语音，保持简短、口语化，不要使用 Markdown。"
            )
        if self.ha_control_enabled:
            out += (
                "\n\n你可以通过 ha_list_entities 查询 Home Assistant 实体，通过 ha_call_service 控制允许的智能家居设备。"
                "当用户要求打开、关闭、调节某个灯、开关、空调、电视、风扇等设备时，先用 ha_list_entities 按名称或域搜索，"
                "确认准确的 entity_id 后再调用 ha_call_service；有多个同名设备或找不到时先向用户确认，不要猜测 entity_id。"
                "如果配置了实体别名（例如用户只说“空调”），列表会直接返回该别名绑定的唯一默认实体，"
                "此时直接使用它，不要再反问或改选其他同名设备。"
                "只控制用户明确要求的设备，不要擅自控制其他设备；执行结果要如实告诉用户，锁、警报、脚本等默认安全限制内无法控制。"
                "控制完成后用简洁口语回复，不需要念出 entity_id。"
            )
        return out

    def llm_tool_specs(self, include_web=True):
        specs = []
        if include_web and (self.cfg.get("web") or {}).get("enabled", True):
            specs.extend(LLM_TOOL_SPECS)
        if self.ha_control_enabled:
            specs.extend(HA_TOOL_SPECS)
        return specs

    def needs_web_tools(self, user_text):
        web = self.cfg.get("web") or {}
        if not web.get("enabled", True):
            return False
        if not web.get("auto_route", True):
            return True
        q = (user_text or "")
        if URL_RE.search(q):
            return True
        return bool(STRONG_WEB_NEED_RE.search(q))

    def _get_llm_client(self):
        client = getattr(self, "llm_client", None)
        if client is None:
            client = LLMClient(self.cfg)
            self.llm_client = client
        return client

    def query_llm(self, user_text):
        llm = self.cfg.get("llm") or {}
        client = self._get_llm_client()
        max_turns = int(llm.get("max_history_turns", 12))
        messages = self._llm_messages_for(user_text)
        include_web = self.needs_web_tools(user_text)
        tools = self.llm_tool_specs(include_web=include_web)
        max_rounds = max(
            int((self.cfg.get("web") or {}).get("max_tool_rounds", 3)) if include_web else 0,
            int((self.ha_control_cfg or {}).get("max_tool_rounds", 4)) if self.ha_control_enabled else 0,
        ) if tools else 0
        t0 = time.monotonic()
        self._trace_mark("llm_started")
        try:
            for rnd in range(max_rounds + 1):
                payload = self._llm_payload(
                    messages, stream=False,
                    tools=tools if (tools and rnd < max_rounds) else None)
                data = client.post_json(payload, timeout=float(llm.get("timeout", 30)))
                self._trace_mark("first_token_received")
                message = data["choices"][0]["message"]
                content = message.get("content") or ""
                tool_calls = message.get("tool_calls") or []
                if tool_calls:
                    messages.append({
                        "role": "assistant",
                        "content": content or None,
                        "tool_calls": tool_calls,
                    })
                    for i, tc in enumerate(tool_calls):
                        fn = tc.get("function") or {}
                        name = fn.get("name") or ""
                        args = fn.get("arguments") or "{}"
                        result = self.execute_llm_tool(name, args)
                        messages.append({
                            "role": "tool",
                            "tool_call_id": tc.get("id") or f"call_{rnd}_{i}",
                            "content": result,
                        })
                    continue
                msg = clean_for_tts(content)
                log(f"[llm] {time.monotonic()-t0:.2f}s reply={msg!r}")
                if not msg:
                    return None
                self._remember_turn(user_text, msg, max_turns)
                self.conversation_until = time.time() + self.followup_window_s
                return msg
            return None
        except Exception as e:
            log(f"[llm] request failed after {time.monotonic()-t0:.2f}s: {e}")
            return None

    def _remember_turn(self, user_text, reply, max_turns=None):
        if max_turns is None:
            max_turns = int((self.cfg.get("llm") or {}).get("max_history_turns", 12))
        self.history.append({"role": "user", "content": user_text})
        self.history.append({"role": "assistant", "content": reply})
        self.history = self.history[-max_turns * 2:]
        self._save_state()

    def _llm_url_headers(self):
        llm = self.cfg.get("llm") or {}
        base = llm.get("base_url", "https://api.deepseek.com").rstrip("/")
        path = llm.get("chat_path", "/chat/completions")
        if not path.startswith("/"):
            path = "/" + path
        headers = {"Content-Type": "application/json", "Accept": "text/event-stream"}
        if llm.get("api_key"):
            headers["Authorization"] = "Bearer " + llm["api_key"]
        return base + path, headers

    def _llm_messages_for(self, user_text):
        llm = self.cfg.get("llm") or {}
        max_turns = int(llm.get("max_history_turns", 12))
        messages = [{"role": "system", "content": self.render_system_prompt()}]
        messages.extend(self.history[-max_turns * 2:])
        messages.append({"role": "user", "content": user_text})
        return messages

    def _llm_payload(self, messages, stream=True, tools=None):
        llm = self.cfg.get("llm") or {}
        payload = {
            "model": llm.get("model", "deepseek-flash"),
            "messages": messages,
            "stream": bool(stream),
            "temperature": llm.get("temperature", 0.8),
            "max_tokens": llm.get("max_tokens", 350),
        }
        thinking = llm.get("thinking")
        if thinking:
            payload["thinking"] = {"type": thinking}
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        return payload

    def answer_llm_stream(self, user_text):
        """Stream a DeepSeek answer to speaker TTS, optionally using web tools."""
        llm = self.cfg.get("llm") or {}
        web_cfg = self.cfg.get("web") or {}
        include_web = self.needs_web_tools(user_text)
        tools = self.llm_tool_specs(include_web=include_web)
        use_tools = bool(tools)
        max_rounds = max(
            int(web_cfg.get("max_tool_rounds", 3)) if include_web else 0,
            int((self.ha_control_cfg or {}).get("max_tool_rounds", 4)) if self.ha_control_enabled else 0,
        ) if use_tools else 0
        max_rounds = max(0, max_rounds)
        client = self._get_llm_client()
        messages = self._llm_messages_for(user_text)
        speaker = StreamingSpeaker(
            self,
            max_chars=int(llm.get("stream_chunk_chars", 36)),
            first_chunk_chars=int(llm.get("stream_first_chunk_chars", 16)),
        )
        epoch = getattr(self, "playback_epoch", 0)
        t0 = time.monotonic()
        final_raw = ""
        last_content = ""
        failed = False
        cancelled = False
        first_token_marked = False
        self._trace_mark("llm_started")
        for rnd in range(max_rounds + 1):
            include_tools = use_tools and rnd < max_rounds
            payload = self._llm_payload(messages, stream=True, tools=tools if include_tools else None)
            content_parts = []
            tool_calls = {}
            resp = None
            stream_complete = False
            try:
                resp = client.post_stream(payload, timeout=float(llm.get("timeout", 30)))
                for obj in iter_sse_json(resp):
                    if self.is_playback_cancelled(epoch):
                        cancelled = True
                        self.reply_cancelled = True
                        break
                    choices = obj.get("choices") or []
                    if not choices:
                        continue
                    delta = choices[0].get("delta") or {}
                    piece = delta.get("content")
                    if isinstance(piece, str) and piece:
                        if not first_token_marked:
                            first_token_marked = True
                            self._trace_mark("first_token_received")
                        content_parts.append(piece)
                        speaker.feed(piece)
                        if self.is_playback_cancelled(epoch):
                            cancelled = True
                            self.reply_cancelled = True
                            break
                    for tc in delta.get("tool_calls") or []:
                        idx = tc.get("index", 0)
                        acc = tool_calls.setdefault(idx, {"id": "", "name": "", "arguments": ""})
                        if tc.get("id") and not acc["id"]:
                            acc["id"] = tc["id"]
                        fn = tc.get("function") or {}
                        if fn.get("name") and not acc["name"]:
                            acc["name"] = fn["name"]
                        if fn.get("arguments"):
                            acc["arguments"] += fn["arguments"]
                if not cancelled:
                    stream_complete = True
            except Exception as e:
                log(f"[llm] stream failed at round {rnd} after {time.monotonic()-t0:.2f}s: {e}")
                failed = True
                last_content = "".join(content_parts).strip()
            finally:
                if resp is not None:
                    client.release_stream(resp, reusable=bool(stream_complete and not cancelled))
            if cancelled:
                log("[barge-in] LLM stream cancelled")
                return ""
            if failed:
                break
            content = "".join(content_parts).strip()
            last_content = content
            if tool_calls:
                calls = []
                for i, idx in enumerate(sorted(tool_calls)):
                    acc = tool_calls[idx]
                    if not acc["name"]:
                        continue
                    if not acc["id"]:
                        acc["id"] = f"call_{rnd}_{i}"
                    acc["arguments"] = acc["arguments"] or "{}"
                    calls.append(acc)
                if calls:
                    if content:
                        log(f"[llm] pre-tool text: {content[:120]!r}")
                    messages.append({
                        "role": "assistant",
                        "content": content or None,
                        "tool_calls": [{
                            "id": c["id"], "type": "function",
                            "function": {"name": c["name"], "arguments": c["arguments"]},
                        } for c in calls],
                    })
                    for c in calls:
                        if self.is_playback_cancelled(epoch):
                            self.reply_cancelled = True
                            return ""
                        result = self.execute_llm_tool(c["name"], c["arguments"])
                        messages.append({"role": "tool", "tool_call_id": c["id"], "content": result})
                    continue
            final_raw = content
            break
        else:
            final_raw = last_content
        if self.is_playback_cancelled(epoch):
            self.reply_cancelled = True
            return ""
        llm_elapsed = time.monotonic() - t0
        speaker.flush()
        if self.is_playback_cancelled(epoch):
            self.reply_cancelled = True
            return ""
        if failed and not final_raw:
            final_raw = last_content
        msg = clean_for_tts(final_raw)
        if msg:
            log(f"[llm] {llm_elapsed:.2f}s reply={msg!r}")
            self._remember_turn(user_text, msg)
            self.conversation_until = time.time() + self.followup_window_s
            return msg
        if speaker.spoke_any:
            return ""
        if failed:
            log("[llm] no reply after stream error")
        return None

    # ---------- web tools ----------
    def web_search(self, query, max_results=5):
        web = self.cfg.get("web") or {}
        query = (query or "").strip()
        if not query:
            return "搜索失败：搜索词为空"
        try:
            max_results = max(1, min(8, int(max_results or web.get("max_results", 5))))
        except (TypeError, ValueError):
            max_results = 5
        timeout = float(web.get("timeout", 10))
        proxy = (web.get("proxy") or "").strip()
        q = urllib.parse.quote(query)
        bing_url = f"https://www.bing.com/search?q={q}&setlang=zh-cn&mkt=zh-CN&count={max_results}"
        attempts = [("bing", None, bing_url)]
        if proxy:
            attempts.append(("bing-proxy", proxy, bing_url))
            attempts.append(("ddg-proxy", proxy, "https://html.duckduckgo.com/html/?q=" + q))
        for name, px, url in attempts:
            try:
                raw, ctype, charset = _http_get(url, timeout=timeout, proxy=px, max_bytes=650000)
                text = _decode_web_bytes(raw, ctype, charset)
                if name.startswith("bing"):
                    parser = _BingParser()
                    parser.feed(text)
                    items = parser.items
                else:
                    items = _parse_ddg_html(text)
                cleaned = []
                seen = set()
                for it in items:
                    title = re.sub(r"\s+", " ", it.get("title", "")).strip()
                    snippet = re.sub(r"\s+", " ", it.get("snippet", "")).strip()
                    link = (it.get("url") or "").strip()
                    if "uddg=" in link:
                        qs = urllib.parse.parse_qs(urllib.parse.urlparse(link).query)
                        if qs.get("uddg"):
                            link = qs["uddg"][0]
                    if not link.startswith(("http://", "https://")) or link in seen:
                        continue
                    if not title and not snippet:
                        continue
                    seen.add(link)
                    cleaned.append((title, link, snippet[:240]))
                    if len(cleaned) >= max_results:
                        break
                if cleaned:
                    lines = [f"搜索结果（{name}，共 {len(cleaned)} 条）："]
                    for i, (title, link, snippet) in enumerate(cleaned, 1):
                        lines.append(f"{i}. {title}\n   URL: {link}\n   摘要: {snippet}")
                    log(f"[web-search] {query!r} via {name}: {len(cleaned)} results")
                    return "\n".join(lines)
            except Exception as e:
                log(f"[web-search] {name} failed: {e}")
        return f"搜索失败：没有拿到 {query!r} 的结果"

    def fetch_url(self, url):
        web = self.cfg.get("web") or {}
        url = (url or "").strip()
        if not re.match(r"^https?://", url, re.I):
            return "抓取失败：只支持 http/https 链接"
        timeout = float(web.get("timeout", 10))
        proxy = (web.get("proxy") or "").strip()
        attempts = [None] + ([proxy] if proxy else [])
        last_err = None
        for px in attempts:
            try:
                raw, ctype, charset = _http_get(
                    url, timeout=timeout, proxy=px,
                    max_bytes=int(web.get("fetch_max_bytes", 700000)))
            except Exception as e:
                last_err = e
                continue
            text = _decode_web_bytes(raw, ctype, charset)
            if "html" in (ctype or "").lower() or re.search(r"<html|<body|<div|<p[ >]", text[:6000], re.I):
                parser = _TextExtractor()
                parser.feed(text)
                plain = parser.text()
            else:
                plain = re.sub(r"[ \t]+", " ", text).strip()
            max_chars = int(web.get("fetch_max_chars", 5000))
            if len(plain) > max_chars:
                plain = plain[:max_chars] + "…"
            log(f"[web-fetch] {url} -> {len(plain)} chars")
            return f"网页内容（{url}）：\n{plain}"
        return f"抓取失败：{last_err}"

    def execute_llm_tool(self, name, raw_args):
        try:
            args = json.loads(raw_args) if isinstance(raw_args, str) else (raw_args or {})
        except ValueError:
            return f"工具参数不是合法 JSON：{str(raw_args)[:200]}"
        if not isinstance(args, dict):
            args = {}
        log(f"[llm-tool] {name} {json.dumps(args, ensure_ascii=False)[:180]}")
        if name == "web_search":
            result = self.web_search(args.get("query", ""), args.get("max_results", 5))
        elif name == "fetch_url":
            result = self.fetch_url(args.get("url", ""))
        elif name == "ha_list_entities":
            result = self.ha_list_entities(
                args.get("query", ""), args.get("domain", ""), args.get("limit", 10))
        elif name == "ha_call_service":
            data = args.get("service_data")
            if data is None:
                data = args.get("data")
            result = self.ha_call_service(
                args.get("domain", ""), args.get("service", ""),
                args.get("entity_id", ""), data)
        else:
            result = f"未知工具：{name}"
        log(f"[llm-tool] result {len(result)} chars: {result[:180]!r}")
        return result

    # ---------- trigger analysis ----------
    def find_wake(self, norm):
        """Return (index, wake) if the utterance begins with a wake word."""
        for wake in sorted(self.wake_words, key=len, reverse=True):
            idx = norm.find(wake)
            if 0 <= idx <= 2:
                return idx, wake
        return None, None

    def analyze_command(self, norm, ai_mode, followup):
        if not norm:
            return None
        wake = None
        rem = norm
        idx, wake = self.find_wake(norm)
        if wake is not None:
            rem = norm[idx + len(wake):]
        elif not followup:
            return None
        if not rem:
            return ("wake_only", "")
        if STOP_PLAYBACK_RE.match(rem):
            return ("stop_playback", rem)
        if MODE_ENTER_RE.match(rem):
            return ("enter_ai", rem)
        if MODE_EXIT_RE.match(rem):
            return ("exit_ai", rem)
        if self.agent_re.search(rem):
            return ("agent_task", rem)
        if IDENTITY_QUERY_RE.match(rem):
            return ("please", rem)
        if ai_mode:
            return ("ai_query", rem)
        if rem.startswith("请"):
            return ("please", rem)
        if self._is_ha_trigger(rem):
            return ("please", rem)
        if self._should_llm_followup(rem):
            return ("please", rem)
        return ("cloud_query", rem)

    def _should_llm_followup(self, rem):
        if not rem or not getattr(self, "history", None):
            return False
        until = float(getattr(self, "conversation_until", 0.0) or 0.0)
        if time.time() >= until:
            return False
        return bool(FOLLOWUP_CUE_RE.search(rem))

    def _is_ha_trigger(self, rem):
        if not getattr(self, "ha_control_enabled", False):
            return False
        if getattr(self, "ha_trigger_re", None) and self.ha_trigger_re.search(rem or ""):
            return True
        try:
            return self._ha_direct_ac_action(rem) is not None
        except Exception:
            return False

    def on_partial(self, partial_norm):
        """Called from StreamingVAD while the user is still speaking."""
        if self.vad is not None and self.vad.trigger_kind:
            return
        info = self.analyze_command(partial_norm, self.ai_mode, self.current_followup)
        if not info:
            return
        kind, rem = info
        trigger = None
        if kind in ("enter_ai", "exit_ai"):
            trigger = kind
        elif kind == "agent_task":
            trigger = "agent_task"
        elif self.ai_mode:
            trigger = "ai_query" if rem else "ai_wake_only"
        elif kind == "please":
            trigger = "please"
        if not trigger:
            return
        self.vad.trigger_kind = trigger
        log(f"[trigger:partial] {trigger} text={partial_norm!r}")
        if trigger == "ai_wake_only" or trigger in ("please", "enter_ai", "exit_ai", "ai_query", "agent_task"):
            if self.cloud_asr_primary:
                log(f"[cloud-asr] deferred cloud interrupt for {trigger}; waiting for cloud ASR")
                self.mute_for_cloud_asr()
            else:
                self.suppress_cloud()

    def extract_query(self, rem):
        q = rem
        wake_idx, wake = self.find_wake(q)
        if wake is not None:
            q = q[wake_idx + len(wake):]
        q = re.sub(r"^(?:请你|请您|请帮我|帮我|请)", "", q.strip())
        return q.strip()

    def correct_asr_command(self, text):
        """Fix common ASR mishearings of configured smart-home commands."""
        if not text or not getattr(self, "ha_control_enabled", False):
            return text
        q = normalize_match(text)
        if not q or len(q) > 24:
            return text
        if "空调" not in self._ha_aliases():
            return text
        if any(x in q for x in ("播放", "放一首", "放首", "音乐", "歌曲", "歌")):
            return text
        corrected = q
        for wrong in HA_ASR_AC_CONFUSIONS:
            if wrong in corrected:
                corrected = corrected.replace(wrong, "空调")
        if "空间" in corrected and re.search(
                r"(?:关闭|关掉|打开|开启|调到|调成|多少度|几度|什么模式|状态|温度|开着|关着|开了|关了)",
                corrected):
            corrected = corrected.replace("空间", "空调")
        return corrected if corrected != q else text

    def extract_agent_task(self, rem):
        q = rem
        wake_idx, wake = self.find_wake(q)
        if wake is not None:
            q = q[wake_idx + len(wake):]
        if q.startswith("请"):
            q = q[1:]
        m = self.agent_re.search(q)
        rest = q[m.end():] if m else q
        for _ in range(4):
            cleaned = AGENT_JUNK_RE.sub("", rest)
            if cleaned == rest:
                break
            rest = cleaned
        m2 = AGENT_TASK_START_RE.search(rest)
        if m2 and m2.start() <= 12:
            rest = rest[m2.start():]
        return rest.strip()

    def answer_query(self, query):
        log(f"[llm-route] query={query!r} ai_mode={self.ai_mode}")
        self.followup_until = 0.0
        self.awaiting_cloud_until = 0.0
        self.reply_cancelled = False
        llm = self.cfg.get("llm") or {}
        if llm.get("stream", True):
            reply = self.answer_llm_stream(query)
            if reply is None:
                if self.reply_cancelled:
                    return ""
                self.speak_reply("我这会儿没连上脑子，等会再问我一次吧。")
            elif reply:
                self.conversation_until = time.time() + self.followup_window_s
            return reply
        self._trace_mark("llm_started")
        reply = self.query_llm(query)
        if reply:
            self._trace_mark("first_token_received")
            self.speak_reply(reply)
            self.conversation_until = time.time() + self.followup_window_s
            return reply
        if self.reply_cancelled:
            return ""
        self.speak_reply("我这会儿没连上脑子，等会再问我一次吧。")
        return None

    def handle_agent_dispatch(self, rem):
        if not self.cloud_suppressed:
            self.suppress_cloud()
        task = self.extract_agent_task(rem)
        self.followup_until = 0.0
        self.awaiting_cloud_until = 0.0
        if not task:
            self.speak_reply("要派发给 Claude 什么任务？")
            return
        if getattr(self, "pending_agent", None):
            log("[agent] dispatch rejected: another Claude task is still pending")
            self.speak_reply("上一个 Claude 任务还在处理，等它完成后再派发新的。")
            return
        log(f"[agent-route] task={task!r}")
        try:
            self.start_agent_task(task)
            ok = True
        except Exception as e:
            log(f"[agent] dispatch failed: {e}")
            ok = False
        if ok:
            ack = (self.cfg.get("agent") or {}).get(
                "ack", "好的，已经派发给 Claude，完成后告诉你。")
            self.speak_reply(ack)
        else:
            self.speak_reply("我现在没连上 Claude 会话，任务没有发出去。")

    def _defer_local_utterance(self, text, kind, rem, trigger_kind, allow_defer, source):
        if not (allow_defer and self.cloud_asr_primary and source != "cloud_asr"):
            return False
        if self.last_cloud_asr_handled_ts and time.time() - self.last_cloud_asr_handled_ts < 5.0:
            log(f"[cloud-asr] dropping local duplicate after cloud final: {text!r}")
            return True
        self.pending_cloud_utterance = {
            "text": text,
            "kind": kind,
            "rem": rem,
            "ts": time.time(),
            "trigger_kind": trigger_kind,
        }
        log(f"[cloud-asr] deferring local trigger {kind} ({text!r}); waiting for cloud ASR final")
        return True

    def check_pending_cloud_utterance(self):
        p = self.pending_cloud_utterance
        if not p:
            return
        if time.time() - p["ts"] < self.cloud_asr_primary_timeout_s:
            return
        if self.cloud_suppressed:
            return
        self.pending_cloud_utterance = None
        self.last_local_fallback = (normalize_match(p["text"]), time.time())
        log(f"[cloud-asr] timeout waiting for cloud final; local fallback: {p['text']!r} ({p['kind']})")
        utt = Utterance(pcm=b"", raw_text=p["text"], text=p["text"], duration=0.0,
                        rms_avg=0.0, rms_peak=0.0, trigger_kind=p.get("trigger_kind"),
                        source="vosk")
        prev_followup = self.current_followup
        self.current_followup = True
        try:
            self.handle_utterance(utt, allow_defer=False)
        except Exception as e:
            log(f"[cloud-asr] local fallback failed: {e}")
            self.force_volume_restore()
        finally:
            self.current_followup = prev_followup

    # ---------- utterance handling ----------
    def handle_utterance(self, utt, allow_defer=True):
        source = getattr(utt, "source", "vosk")
        tracker = getattr(self, "latency", None)
        trace = tracker.start(source=source, text=utt.text) if tracker is not None else None
        if trace is not None:
            trace.mark("audio_received")
            trace.mark("vad_started")
            trace.mark("vad_finished")
            trace.mark("asr_started")
            trace.mark("asr_finished")
            vad_lat = float(getattr(utt, "vad_latency_s", 0.0) or 0.0)
            asr_lat = float(getattr(utt, "asr_latency_s", 0.0) or 0.0)
            if vad_lat > 0:
                trace.record_metric("vad_latency_ms", vad_lat * 1000.0)
            if asr_lat > 0:
                trace.record_metric("asr_latency_ms", asr_lat * 1000.0)
        prev_trace = getattr(self, "active_trace", None)
        prev_rid = getattr(self, "current_request_id", "")
        self.active_trace = trace
        self.current_request_id = trace.request_id if trace is not None else ""
        self.reply_cancelled = False
        status = "ok"
        try:
            result = self._handle_utterance_impl(utt, allow_defer=allow_defer)
            if getattr(self, "reply_cancelled", False):
                status = "cancelled"
            return result
        except Exception:
            status = "error"
            raise
        finally:
            if trace is not None:
                try:
                    trace.finish(status=status)
                except Exception as e:
                    log(f"[latency] finish failed: {e}")
            self.active_trace = prev_trace
            self.current_request_id = prev_rid if prev_rid else ""

    def _handle_utterance_impl(self, utt, allow_defer=True):
        text = utt.text
        trigger_kind = utt.trigger_kind
        source = getattr(utt, "source", "vosk")
        rid = getattr(self, "current_request_id", "")
        log(f"[asr] rid={rid} ({utt.duration:.2f}s rms={utt.rms_avg:.0f}/{utt.rms_peak:.0f}) "
            f"raw={utt.raw_text!r} norm={text!r} partial_trigger={trigger_kind} source={source}")
        if not text:
            if trigger_kind:
                self.force_volume_restore()
            return
        fixed_text = self.correct_asr_command(text)
        if fixed_text != text:
            log(f"[asr-fix] {text!r} -> {fixed_text!r}")
            text = fixed_text
        pending_kind = None
        if source == "cloud_asr":
            pending = self.pending_cloud_utterance
            if pending and time.time() - pending["ts"] <= self.cloud_asr_primary_timeout_s:
                pending_kind = pending["kind"]
            if pending:
                log(f"[cloud-asr] cloud final overrides pending local trigger ({pending['kind']})")
            self.pending_cloud_utterance = None
            self.last_cloud_asr_handled_ts = time.time()
        followup = self.current_followup
        info = self.analyze_command(text, self.ai_mode, followup)
        self._trace_mark("intent_finished")
        final_kind, rem = info if info else (None, text)
        if pending_kind and final_kind == "cloud_query":
            log(f"[cloud-asr] keeping pending intent {pending_kind} for {text!r}")
            final_kind, rem = pending_kind, text
        if (source != "cloud_asr"
                and final_kind in ("please", "agent_task", "enter_ai", "exit_ai", "ai_query")):
            if self._defer_local_utterance(text, final_kind, rem, trigger_kind, allow_defer, source):
                return
            self.recent_vosk_triggers.append((text, time.time()))

        if final_kind == "stop_playback":
            log(f"[stop] user stopped playback/request: {text!r}")
            self.stop_current_playback("user-stop")
            self.force_volume_restore()
            self.awaiting_cloud_until = 0.0
            self.followup_until = 0.0
            self.conversation_until = 0.0
            return

        # Mode switches
        if final_kind in ("enter_ai", "exit_ai"):
            if not self.cloud_suppressed:
                self.suppress_cloud()
            if final_kind == "enter_ai":
                self.ai_mode = True
                self._save_state()
                reply = self.cfg.get("enter_ai_reply", "AI 模式，已开启。")
                log("[mode] entered AI mode")
            else:
                self.ai_mode = False
                self._save_state()
                reply = self.cfg.get("exit_ai_reply", "好，已退出 AI 模式。")
                log("[mode] exited AI mode")
                self.followup_until = 0.0
                self.awaiting_cloud_until = 0.0
                self.conversation_until = 0.0
                self.speak_reply(reply)
                return

        if final_kind == "wake_only":
            self.followup_until = time.time() + (6.0 if self.ai_mode else 5.0)
            if self.ai_mode and trigger_kind and not self.cloud_asr_primary:
                # Keep the cloud muted while waiting for the actual query after wake.
                self.cloud_suppressed = True
                log("[trigger] AI mode wake; listening for follow-up")
            else:
                log("[wake] detected; listening for follow-up")
            self.restore_asr_mute()
            return

        if final_kind == "agent_task":
            self.handle_agent_dispatch(rem)
            return

        if final_kind == "please" or final_kind == "ai_query":
            if not self.cloud_suppressed:
                self.suppress_cloud()
            query = self.extract_query(rem)
            if not query:
                self.force_volume_restore()
                return
            direct_reply = self.handle_ha_direct_query(query)
            if direct_reply is not None:
                self.speak_reply(direct_reply)
                return
            log(f"[llm-route] kind={final_kind} query={query!r} ai_mode={self.ai_mode}")
            self.answer_query(query)
            return

        if final_kind == "cloud_query":
            if trigger_kind:
                # Partial ASR saw a trigger but final text did not — don't call the model.
                log(f"[trigger] partial false positive ({trigger_kind} -> {text!r}); restoring volume")
                self.force_volume_restore()
                self.followup_until = 0.0
                return
            self.restore_asr_mute()
            query = rem.strip()
            self.followup_until = 0.0
            self.conversation_until = 0.0
            self.last_user_query = query
            self.awaiting_cloud_until = time.time() + float(self.cfg.get("cloud_reply_timeout_s", 15.0))
            self.cloud_failure_handled = False
            self.cloud_last_poll = 0.0
            self.cloud_seen_tts = set()
            self.cloud_seen_queries = set()
            raw = self._snapshot_aivs_logs()
            texts, _ = self._parse_aivs_logs(raw)
            self.cloud_log_baseline_texts = set(t.strip() for t in texts if t.strip())
            for r in self._parse_instruction_asr(raw):
                if r["final"]:
                    self.cloud_asr_seen.add((r["dialog_id"], r["text"]))
            log(f"[cloud-route] query={query!r}; waiting for cloud reply")
            return

        # No wake word / no follow-up: ignore as user command.  If we are
        # waiting for a cloud reply, this may be the speaker's own TTS echo.
        if trigger_kind:
            if trigger_kind in ("agent_task", "please", "ai_query"):
                if self._defer_local_utterance(text, trigger_kind, text, trigger_kind, allow_defer, source):
                    return
            # Partial woke us up (e.g. 请) but Vosk final lost the wake word.
            if trigger_kind == "agent_task":
                task = self.extract_agent_task(text)
                if task:
                    log(f"[agent-route] recovered from partial trigger: task={task!r}")
                    if not self.cloud_suppressed:
                        self.suppress_cloud()
                    self.handle_agent_dispatch(text)
                    return
            if trigger_kind in ("please", "ai_query"):
                query = self.extract_query(text)
                if query:
                    log(f"[llm-route] recovered from partial trigger: {query!r}")
                    if not self.cloud_suppressed:
                        self.suppress_cloud()
                    direct_reply = self.handle_ha_direct_query(query)
                    if direct_reply is not None:
                        self.speak_reply(direct_reply)
                        return
                    self.answer_query(query)
                    return
            log(f"[trigger] partial trigger lost in final ({trigger_kind} -> {text!r}); restoring volume")
            self.force_volume_restore()
            return
        if self.awaiting_cloud_until > time.time() and not self.cloud_failure_handled:
            # Likely the cloud TTS echo picked up by the speaker mics.
            if self._matches_cloud_failure(text):
                log(f"[cloud-fallback] failure phrase heard in mic ASR: {text!r}")
                self.trigger_cloud_fallback(f"mic:{text}")
                return
            log(f"[asr:echo] {text}")

    def trigger_cloud_fallback(self, reason, tts_text=None, tts_start=None):
        tracker = getattr(self, "latency", None)
        trace = tracker.start("cloud_fallback", getattr(self, "last_user_query", "")) if tracker else None
        if trace is not None:
            for stage in ("audio_received", "vad_started", "vad_finished", "asr_started",
                          "asr_finished", "intent_finished"):
                trace.mark(stage)
        prev_trace = getattr(self, "active_trace", None)
        self.active_trace = trace
        status = "ok"
        try:
            result = self._trigger_cloud_fallback_impl(reason, tts_text, tts_start)
            if getattr(self, "reply_cancelled", False):
                status = "cancelled"
            return result
        except Exception:
            status = "error"
            raise
        finally:
            if trace is not None:
                trace.finish(status=status)
            self.active_trace = prev_trace

    def _trigger_cloud_fallback_impl(self, reason, tts_text=None, tts_start=None):
        if self.cloud_failure_handled:
            return
        self.cloud_failure_handled = True
        query = self.last_user_query.strip()
        if not query:
            log("[cloud-fallback] failure detected but no captured user query; ignoring")
            return
        fixed_query = self.correct_asr_command(query)
        if fixed_query != query:
            log(f"[asr-fix] cloud fallback {query!r} -> {fixed_query!r}")
            query = fixed_query
        log(f"[cloud-fallback] reason={reason} query={query!r}")
        self.awaiting_cloud_until = 0.0
        if tts_text and tts_start:
            dur = self.estimate_tts_seconds(tts_text)
            remain = dur - (time.time() - tts_start) + 0.35
            if remain > 0:
                # Let the cloud's apology finish naturally before speaking.
                self.sleep_draining(remain)
        direct_reply = self.handle_ha_direct_query(query)
        if direct_reply is not None:
            self.speak_reply(direct_reply)
            return
        self.answer_query(query)

    # ---------- agent dispatcher bridge ----------
    def start_agent_task(self, task):
        agent_cfg = self.cfg.get("agent") or {}
        if not agent_cfg.get("enabled", True):
            raise RuntimeError("agent bridge disabled")
        target = find_active_claude_session(self.cfg)
        if not target:
            raise RuntimeError("no active claude-desktop session with messaging pipe")
        transcript = Path(target["transcript"])
        offset = transcript.stat().st_size if transcript.is_file() else 0
        task_id = uuid.uuid4().hex[:8]
        marker = f"{AGENT_MARKER}[任务 {task_id}]"
        wrapped = (
            f"{marker}Shiroko 通过客厅小爱音箱派发任务：{task}\n"
            "请直接处理。完成后请用不超过 150 字、适合直接朗读的简洁中文总结结果"
            "（不要 Markdown、不要 emoji）；如需确认或信息不足也请直接说明。"
        )
        send_to_claude_session(self.cfg, target, wrapped)
        self.pending_agent = {
            "task": task,
            "task_id": task_id,
            "session_id": target["session_id"],
            "transcript": str(transcript),
            "offset": offset,
            "buffer": b"",
            "sent_at": time.time(),
            "seen_user": False,
            "seen_at": 0.0,
            "all_texts": [],
            "reply": "",
            "done": False,
            "marker": marker,
            "marker_seen_count": 0,
        }
        log(f"[agent] dispatched task_id={task_id} session={target['session_id']} "
            f"pid={target['pid']} task={task!r}")
        return True

    def _process_agent_record(self, p, rec):
        typ = rec.get("type")
        msg = rec.get("message") or {}
        if typ == "user":
            content = msg.get("content")
            if isinstance(content, str) and p["marker"] in content:
                p["seen_user"] = True
                p["seen_at"] = time.time()
                p["marker_seen_count"] = int(p.get("marker_seen_count", 0)) + 1
                p["all_texts"] = []
                log(f"[agent] task marker appeared in session transcript task_id={p.get('task_id')}")
            return
        if not p.get("seen_user") or typ != "assistant":
            return
        content = msg.get("content")
        texts = []
        if isinstance(content, list):
            for b in content:
                if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str):
                    texts.append(b["text"])
        elif isinstance(content, str) and content.strip():
            texts.append(content)
        combined = "".join(texts).strip()
        if combined:
            p["all_texts"].append(combined)
        if msg.get("stop_reason") == "end_turn":
            final = combined or (p["all_texts"][-1] if p["all_texts"] else "")
            p["reply"] = final
            p["done"] = True

    def poll_agent_task(self):
        p = self.pending_agent
        if not p:
            return
        now = time.time()
        try:
            path = Path(p["transcript"])
            if path.is_file():
                size = path.stat().st_size
                if size > p["offset"]:
                    with open(path, "rb") as f:
                        f.seek(p["offset"])
                        chunk = f.read(size - p["offset"])
                    if chunk:
                        p["offset"] += len(chunk)
                        data = p["buffer"] + chunk
                        parts = data.split(b"\n")
                        p["buffer"] = parts.pop()
                        for raw in parts:
                            if not raw.strip():
                                continue
                            try:
                                rec = json.loads(raw.decode("utf-8", "replace"))
                            except ValueError:
                                continue
                            self._process_agent_record(p, rec)
        except Exception as e:
            log(f"[agent] transcript poll warning: {e}")
        if p.get("done"):
            self.pending_agent = None
            reply = clean_for_tts(p.get("reply", ""))
            task = p["task"]
            if reply:
                log(f"[agent] reply received task_id={p.get('task_id')} "
                    f"({len(reply)} chars): {reply[:200]!r}")
                self._remember_turn(task, reply)
                self.conversation_until = time.time() + self.followup_window_s
                tracker = getattr(self, "latency", None)
                trace = tracker.start("agent_reply", reply) if tracker else None
                if trace is not None:
                    trace.mark("audio_received")
                    trace.mark("asr_finished")
                    trace.mark("intent_finished")
                prev_trace = getattr(self, "active_trace", None)
                self.active_trace = trace
                try:
                    self.speak_text_chunked(reply)
                finally:
                    if trace is not None:
                        trace.finish("ok")
                    self.active_trace = prev_trace
            else:
                log(f"[agent] finished without text reply task_id={p.get('task_id')}")
                self.speak_reply("Claude 处理完了，但没有返回文字结果，可以到会话里看一下。")
            return
        timeout = float((self.cfg.get("agent") or {}).get("timeout_s", 300))
        if now - float(p["sent_at"]) > timeout:
            log(f"[agent] timeout after {timeout:.0f}s waiting for task_id={p.get('task_id')}")
            self.pending_agent = None
            self.speak_reply((self.cfg.get("agent") or {}).get(
                "timeout_reply", "任务已经发给 Claude 了，还在处理，稍后可以到会话里看结果。"))

    def poll_background(self):
        """Poll cloud/agent state without letting one error kill the daemon."""
        steps = (
            ("cloud-log", self.poll_cloud_logs, False),
            ("cloud-asr", self.poll_cloud_asr, True),
            ("pending-cloud", self.check_pending_cloud_utterance, True),
            ("agent", self.poll_agent_task, False),
        )
        for name, fn, recover_volume in steps:
            try:
                fn()
            except Exception as e:
                log(f"[poll] {name} error: {e}")
                if recover_volume:
                    try:
                        self.force_volume_restore()
                    except Exception as e2:
                        log(f"[poll] volume recover failed: {e2}")

    # ---------- lifecycle ----------
    def setup(self):
        if vosk is None:
            raise RuntimeError("vosk is not installed; run with: uv run --no-project --with vosk python ...")
        model_path = self.cfg.get("vosk_model")
        if not model_path or not os.path.isdir(model_path):
            raise RuntimeError(f"Vosk model not found: {model_path}")
        vosk.SetLogLevel(-1)
        log(f"[vosk] loading model from {model_path}")
        self.model = vosk.Model(model_path)
        vad_threshold = float(self.cfg.get("vad_threshold", 60.0))
        vad_noise_margin = float(self.cfg.get("vad_noise_margin", 18.0))
        vad_silence_ms = int(self.cfg.get("vad_silence_ms", 480))
        vad_min_speech_ms = int(self.cfg.get("vad_min_speech_ms", 240))
        self.vad = StreamingVAD(
            self.model,
            on_partial=self.on_partial,
            threshold=vad_threshold,
            silence_ms=vad_silence_ms,
            min_speech_ms=vad_min_speech_ms,
            vosk_gain=self.preprocessor.vosk_gain,
            noise_margin=vad_noise_margin,
        )
        pre = self.audio_pre_cfg
        if self.preprocessor.enabled:
            log(
                f"[audio-prep] highpass={pre.get('highpass_hz', 80.0)}Hz "
                f"notch={pre.get('notch_hz', 3430.0)}Hz Q={pre.get('notch_q', 10.0)} "
                f"vosk_gain={self.preprocessor.vosk_gain:.1f} "
                f"vad_threshold={vad_threshold:.1f} noise_margin={vad_noise_margin:.1f} "
                f"silence_ms={vad_silence_ms} min_speech_ms={vad_min_speech_ms}"
            )
        else:
            log("[audio-prep] disabled")
            log(f"[vad] threshold={vad_threshold:.1f} noise_margin={vad_noise_margin:.1f} "
                f"silence_ms={vad_silence_ms} min_speech_ms={vad_min_speech_ms}")
        self.start_capture()
        self.set_volume(self.volume_current)
        log("[assistant] hybrid listener ready")
        log(f"[assistant] ai_mode={self.ai_mode} volume={self.volume_current}")

    def audio_stall_status(self, now=None):
        if not self.stream or self.audio_stall_timeout_s <= 0:
            return None
        if not hasattr(self.stream, "last_data_ts"):
            return None
        now = time.monotonic() if now is None else now
        if now - self.stream.last_data_ts <= self.audio_stall_timeout_s:
            return None
        return "restart" if getattr(self.stream, "bytes_total", 0) > 0 else "no_data"

    def run(self):
        self.start_time = time.time()
        log("[assistant] listening... (Ctrl+C to stop)")
        while not self.stop_event.is_set():
            if self.args.run_seconds and time.time() - self.start_time >= self.args.run_seconds:
                log(f"[assistant] run-seconds {self.args.run_seconds:.1f}s elapsed; stopping")
                break

            now = time.time()
            self.ensure_console()
            self.check_control_requests()
            if getattr(self, "pending_barge_utterance", None):
                self.process_pending_barge()
            # Restore volume if an AI wake-only follow-up timed out.
            if self.followup_until and now > self.followup_until:
                self.followup_until = 0.0
                if self.cloud_suppressed:
                    log("[followup] timed out while muted; restoring volume")
                    self.force_volume_restore()
            if self.awaiting_cloud_until and now > self.awaiting_cloud_until:
                if not self.cloud_failure_handled:
                    log("[cloud-route] timeout waiting for cloud reply text")
                    if self.cfg.get("cloud_timeout_prompt", True):
                        self.awaiting_cloud_until = 0.0
                        self.speak_reply("我没听清，请再说一遍。")
                self.awaiting_cloud_until = 0.0

            if self.volume_restore_pending and now >= self.volume_retry_at:
                self.volume_retry_at = now + 1.0
                if self.set_volume_reliable(self.target_volume):
                    self.volume_restore_pending = False
                    self.cloud_suppressed = False
                    self.cloud_asr_muted = False
                    self.cloud_asr_muted_at = 0.0
                    log(f"[volume] pending restore ok -> {self.target_volume}")
                else:
                    log("[volume] pending restore failed; will retry")
            if (self.cloud_asr_muted and not self.cloud_suppressed
                    and now >= self.suppress_until and self.cloud_asr_muted_at
                    and self.cloud_asr_mute_timeout_s > 0
                    and now - self.cloud_asr_muted_at >= self.cloud_asr_mute_timeout_s):
                log(f"[cloud-asr] mute timeout {now - self.cloud_asr_muted_at:.1f}s; restoring volume")
                self.restore_asr_mute()

            if (not self.cloud_suppressed and now >= self.suppress_until
                    and now - self.last_slot_check > 30.0):
                self.last_slot_check = now
                try:
                    self.kill_memory_helpers_if_needed()
                except Exception as e:
                    log(f"[slots] periodic check failed: {e}")
                    try:
                        self.reconnect_console()
                        self.kill_memory_helpers_if_needed()
                    except Exception as e2:
                        log(f"[slots] reconnect/retry failed: {e2}")

            # During our own TTS playback, drop frames instead of self-triggering.
            if now < self.suppress_until:
                self.drain_audio()
                time.sleep(0.03)
                continue

            try:
                frame = self.audio_q.get(timeout=0.03)
            except queue.Empty:
                if self.stream and not self.stream.is_alive():
                    log("[assistant] audio stream ended unexpectedly; exiting")
                    break
                status = self.audio_stall_status()
                if status == "restart":
                    log(f"[audio] stream stalled for >{self.audio_stall_timeout_s:.0f}s; restarting")
                    break
                if status == "no_data" and not getattr(self, "_no_audio_warned", False):
                    self._no_audio_warned = True
                    log("[audio] connected but no PCM data received; "
                        "speaker microphone may be stuck (reboot speaker if persistent)")
                self.poll_background()
                if getattr(self, "pending_barge_utterance", None):
                    self.process_pending_barge()
                continue

            # Poll cloud logs between frames as well (every ~0.25s while awaiting).
            self.poll_background()

            if not self.vad.in_speech:
                self.current_followup = time.time() < self.followup_until
            try:
                utt = self.vad.feed(frame)
            except Exception as e:
                log(f"[vad] feed error: {e}")
                self.vad.reset()
                continue
            if self.vad.in_speech or utt:
                self.last_vad_activity = time.time()
            if utt:
                try:
                    self.handle_utterance(utt)
                except Exception as e:
                    log(f"[assistant] utterance handling error: {e}")
                    self.force_volume_restore()
                self.current_followup = False
        self.cleanup()

    def cleanup(self):
        self.stop_event.set()
        try:
            if self.conn:
                self.conn.close()
        except Exception:
            pass
        try:
            if self.listener:
                self.listener.close()
        except Exception:
            pass
        if self.console:
            try:
                self.force_volume_restore()
                self.stop_recorder()
            except Exception as e:
                log(f"[cleanup] {e}")
            finally:
                try:
                    self.console.close()
                except Exception:
                    pass
        if _LOG_FILE:
            try:
                tracker = getattr(self, "latency", None)
                if tracker is not None and tracker.total > 0:
                    tracker.emit_summary(log)
                client = getattr(self, "llm_client", None)
                if client is not None:
                    client.close()
            except Exception:
                pass
            try:
                _LOG_FILE.close()
            except Exception:
                pass


def build_arg_parser():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=str(default_config_path()), help="path to hybrid_config.json")
    ap.add_argument("--run-seconds", type=float, default=0.0, help="stop after N seconds (0 = forever)")
    ap.add_argument("--volume", type=int, default=None, help="override playback/media volume (0-100)")
    ap.add_argument("--no-speak", action="store_true", help="do not call HA TTS / don't wait for playback")
    ap.add_argument("--fresh-state", action="store_true", help="ignore saved ai_mode/history")
    ap.add_argument("--test-llm", metavar="TEXT", help="call DeepSeek once with TEXT and exit (no speaker)")
    ap.add_argument("--show-system", action="store_true", help="print rendered system prompt and exit")
    ap.add_argument("--latency-report", action="store_true",
                    help="print the latency P50/P95 report from the last run and exit")
    return ap


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    args = build_arg_parser().parse_args()
    cfg = load_config(args.config)
    setup_log_file(cfg.get("log_file"))
    if args.show_system:
        a = HybridAssistant(args, cfg)
        print(a.render_system_prompt())
        return
    if args.latency_report:
        latency_cfg = cfg.get("latency") or {}
        path = latency_cfg.get("file") or str(Path(cfg["_config_path"]).resolve().parent.parent
                                              / "data" / "latency_metrics.json")
        if not os.path.isabs(path):
            path = str(Path(cfg["_config_path"]).resolve().parent.parent / path)
        report = load_latency_report(path)
        print(json.dumps(report or {"error": "no latency report", "path": path},
                         ensure_ascii=False, indent=2))
        return
    if args.test_llm:
        a = HybridAssistant(args, cfg)
        reply = a.query_llm(args.test_llm)
        print(reply if reply else "(LLM request failed)")
        return
    assistant = HybridAssistant(args, cfg)
    try:
        assistant.setup()
        assistant.run()
    except KeyboardInterrupt:
        log("[assistant] interrupted")
        assistant.cleanup()


if __name__ == "__main__":
    main()
