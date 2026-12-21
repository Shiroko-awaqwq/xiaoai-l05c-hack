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
import json
import math
import os
import queue
import re
import socket
import struct
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
# When copied to xiaoai-l05c/scripts, l05c_telnet.py lives in repo-public/scripts.
for _candidate in (SCRIPT_DIR.parent / "repo-public" / "scripts",):
    if _candidate.is_dir() and str(_candidate) not in sys.path:
        sys.path.insert(0, str(_candidate))

from l05c_telnet import MAX_TASKS, TelnetConsole, ps_rows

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
EMOJI_RE = re.compile(
    "[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F\u200D]+")
_META_PREFIX = re.compile(r"^\[\d\d/\d\d/\d\d \d\d:\d\d:\d\d \]\s*")
URL_RE = re.compile(r"https?://\S+")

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

class AudioStream(threading.Thread):
    """Read 3ch s16le 16k PCM from the speaker TCP connection and emit mono frames."""

    def __init__(self, conn, frame_queue, stop_event):
        super().__init__(daemon=True)
        self.conn = conn
        self.queue = frame_queue
        self.stop_event = stop_event
        self.error = None
        self.bytes_total = 0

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
                # ch0 is a near-zero reference channel; average ch1/ch2 mics.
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
                        pass
        finally:
            log(f"[audio] stream reader stopped, total={self.bytes_total} bytes, error={self.error}")


# ---------------------------------------------------------------------------
# Streaming VAD + Vosk with partial trigger callback
# ---------------------------------------------------------------------------

class Utterance:
    __slots__ = ("pcm", "raw_text", "text", "duration", "trigger_kind")

    def __init__(self, pcm, raw_text, text, duration, trigger_kind=None):
        self.pcm = pcm
        self.raw_text = raw_text
        self.text = text
        self.duration = duration
        self.trigger_kind = trigger_kind


class StreamingVAD:
    """Adaptive energy VAD + streaming Vosk partial/final recognition."""

    def __init__(self, model, on_partial=None, threshold=120.0,
                 min_speech_ms=180, silence_ms=650, max_utterance_s=15.0,
                 preroll_ms=300):
        self.model = model
        self.on_partial = on_partial
        frame_ms = 20
        self.threshold = threshold
        self.min_speech_frames = max(1, min_speech_ms // frame_ms)
        self.silence_frames = max(1, silence_ms // frame_ms)
        self.max_frames = max(1, int(max_utterance_s * 1000 // frame_ms))
        self.preroll = collections.deque(maxlen=max(1, preroll_ms // frame_ms))
        self.noise_floor = 18.0
        self.in_speech = False
        self.frames = []
        self.speech_frames = 0
        self.silence_count = 0
        self.rec = None
        self.final_segments = []
        self.last_partial = ""
        self.trigger_kind = None

    def threshold_now(self):
        # Live speaker mic idle noise peaks around RMS 75-80; raised speech is
        # normally several hundred. Keep a safe floor above room noise.
        return max(self.threshold, self.noise_floor * 2.0, self.noise_floor + 60.0)

    def reset_utterance(self):
        self.in_speech = False
        self.frames = []
        self.speech_frames = 0
        self.silence_count = 0
        self.rec = None
        self.final_segments = []
        self.last_partial = ""
        self.trigger_kind = None

    def reset(self):
        self.reset_utterance()

    def _feed_rec(self, frame):
        if self.rec is None:
            return
        if self.rec.AcceptWaveform(frame):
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
                if self.model is not None and vosk is not None:
                    self.rec = vosk.KaldiRecognizer(self.model, SAMPLE_RATE)
                    for f in self.frames:
                        self._feed_rec(f)
            else:
                self.preroll.append(frame)
                self.noise_floor = 0.97 * self.noise_floor + 0.03 * max(5.0, min(rms, 100.0))
            return None

        self.frames.append(frame)
        if is_speech:
            self.speech_frames += 1
            self.silence_count = 0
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
            res = Utterance(
                pcm=pcm,
                raw_text=raw_text,
                text=normalize_match(raw_text),
                duration=len(pcm) / (2.0 * SAMPLE_RATE),
                trigger_kind=self.trigger_kind,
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
# Main assistant
# ---------------------------------------------------------------------------

class HybridAssistant:
    def __init__(self, args, cfg):
        self.args = args
        self.cfg = cfg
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
        self.cloud_failure_patterns = [re.compile(p) for p in cfg.get("cloud_failure_patterns", [])]
        self.vad = None
        self.start_time = time.time()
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
        self.console = FastTelnet(
            self.cfg["speaker_ip"],
            self.cfg.get("speaker_telnet_port", 23),
            timeout=8.0,
        )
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
        self.stream = AudioStream(self.conn, self.audio_q, self.stop_event)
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

    def request_local_exit(self):
        """Fire `aivsproxy soundBoxCtl 24 &` on the primary console.

        Trailing `&` returns the NSH prompt in ~60 ms while the local
        "退出小爱" query keeps running in a background task for ~8 s, so the
        audio loop is never blocked.  One telnet session only: extra sessions
        plus the speaker's voice stack can exhaust its 128 task slots.
        """
        idx = self.cfg.get("interrupt", {}).get("soundbox_exit_index", 24)
        self.send(f"aivsproxy soundBoxCtl {idx} &", timeout=5)

    def restore_volume_after_interrupt(self):
        if not self.cloud_suppressed:
            return
        wait_s = float(self.cfg.get("interrupt", {}).get("wait_after_exit_s", 0.05))
        if wait_s > 0:
            time.sleep(wait_s)
        self.set_volume(self.target_volume, quiet=True)
        self.cloud_suppressed = False
        log(f"[interrupt] media volume restored -> {self.target_volume}")

    def force_volume_restore(self):
        try:
            self.set_volume(self.target_volume, quiet=True)
            self.cloud_suppressed = False
        except Exception:
            pass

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

    def speak_reply(self, text, wait=True):
        text = clean_for_tts(text)
        if not text:
            return
        if self.args.no_speak:
            if self.cloud_suppressed:
                self.restore_volume_after_interrupt()
            log(f"[tts] --no-speak: {text}")
            return
        if self.cloud_suppressed:
            self.restore_volume_after_interrupt()
        ok = self.ha_tts(text)
        if not ok:
            return
        dur = self.estimate_tts_seconds(text)
        if wait:
            self.suppress_until = time.time() + dur
            self.drain_audio()
            self.vad.reset()
            self.sleep_draining(dur + 0.15)
            self.drain_audio()
            self.vad.reset()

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
        return out

    def query_llm(self, user_text):
        llm = self.cfg.get("llm") or {}
        base = llm.get("base_url", "https://api.deepseek.com").rstrip("/")
        path = llm.get("chat_path", "/chat/completions")
        if not path.startswith("/"):
            path = "/" + path
        url = base + path
        max_turns = int(llm.get("max_history_turns", 12))
        messages = [{"role": "system", "content": self.render_system_prompt()}]
        messages.extend(self.history[-max_turns * 2:])
        messages.append({"role": "user", "content": user_text})
        payload = {
            "model": llm.get("model", "deepseek-flash"),
            "messages": messages,
            "stream": False,
            "temperature": llm.get("temperature", 0.8),
            "max_tokens": llm.get("max_tokens", 350),
        }
        thinking = llm.get("thinking")
        if thinking:
            payload["thinking"] = {"type": thinking}
        headers = {"Content-Type": "application/json"}
        if llm.get("api_key"):
            headers["Authorization"] = "Bearer " + llm["api_key"]
        req = urllib.request.Request(
            url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=headers, method="POST")
        t0 = time.time()
        try:
            with urllib.request.urlopen(req, timeout=float(llm.get("timeout", 30))) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            msg = data["choices"][0]["message"]["content"].strip()
            msg = clean_for_tts(msg)
            log(f"[llm] {time.time()-t0:.2f}s reply={msg!r}")
            if not msg:
                return None
            self.history.append({"role": "user", "content": user_text})
            self.history.append({"role": "assistant", "content": msg})
            self.history = self.history[-max_turns * 2:]
            self._save_state()
            return msg
        except Exception as e:
            log(f"[llm] request failed after {time.time()-t0:.2f}s: {e}")
            return None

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
        if not followup:
            idx, wake = self.find_wake(norm)
            if wake is None:
                return None
            rem = norm[idx + len(wake):]
        if not rem:
            return ("wake_only", "")
        if MODE_ENTER_RE.match(rem):
            return ("enter_ai", rem)
        if MODE_EXIT_RE.match(rem):
            return ("exit_ai", rem)
        if ai_mode:
            return ("ai_query", rem)
        if rem.startswith("请"):
            return ("please", rem)
        return ("cloud_query", rem)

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
        elif self.ai_mode:
            trigger = "ai_query" if rem else "ai_wake_only"
        elif rem.startswith("请"):
            trigger = "please"
        if not trigger:
            return
        self.vad.trigger_kind = trigger
        log(f"[trigger:partial] {trigger} text={partial_norm!r}")
        if trigger == "ai_wake_only" or trigger in ("please", "enter_ai", "exit_ai", "ai_query"):
            self.suppress_cloud()

    def extract_query(self, rem):
        q = rem
        wake_idx, wake = self.find_wake(q)
        if wake is not None:
            q = q[wake_idx + len(wake):]
        if q.startswith("请"):
            q = q[1:]
        return q.strip()

    # ---------- utterance handling ----------
    def handle_utterance(self, utt):
        text = utt.text
        trigger_kind = utt.trigger_kind
        log(f"[asr] ({utt.duration:.2f}s) raw={utt.raw_text!r} norm={text!r} partial_trigger={trigger_kind}")
        if not text:
            if trigger_kind:
                self.force_volume_restore()
            return
        followup = self.current_followup
        info = self.analyze_command(text, self.ai_mode, followup)
        final_kind, rem = info if info else (None, text)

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
            self.speak_reply(reply)
            return

        if final_kind == "wake_only":
            self.followup_until = time.time() + (6.0 if self.ai_mode else 5.0)
            if self.ai_mode and trigger_kind:
                # Keep the cloud muted while waiting for the actual query after wake.
                self.cloud_suppressed = True
                log("[trigger] AI mode wake; listening for follow-up")
            else:
                log("[wake] detected; listening for follow-up")
            return

        if final_kind == "please" or final_kind == "ai_query":
            if not self.cloud_suppressed:
                self.suppress_cloud()
            query = self.extract_query(rem)
            if not query:
                self.force_volume_restore()
                return
            log(f"[llm-route] kind={final_kind} query={query!r} ai_mode={self.ai_mode}")
            self.followup_until = 0.0
            self.awaiting_cloud_until = 0.0
            reply = self.query_llm(query)
            if not reply:
                reply = "我这会儿没连上脑子，等会再问我一次吧。"
            self.speak_reply(reply)
            return

        if final_kind == "cloud_query":
            if trigger_kind:
                # Partial ASR saw a trigger but final text did not — don't call the model.
                log(f"[trigger] partial false positive ({trigger_kind} -> {text!r}); restoring volume")
                self.force_volume_restore()
                self.followup_until = 0.0
                return
            query = rem.strip()
            self.followup_until = 0.0
            self.last_user_query = query
            self.awaiting_cloud_until = time.time() + float(self.cfg.get("cloud_reply_timeout_s", 15.0))
            self.cloud_failure_handled = False
            self.cloud_last_poll = 0.0
            self.cloud_seen_tts = set()
            self.cloud_seen_queries = set()
            raw = self._snapshot_aivs_logs()
            texts, _ = self._parse_aivs_logs(raw)
            self.cloud_log_baseline_texts = set(t.strip() for t in texts if t.strip())
            log(f"[cloud-route] query={query!r}; waiting for cloud reply")
            return

        # No wake word / no follow-up: ignore as user command.  If we are
        # waiting for a cloud reply, this may be the speaker's own TTS echo.
        if trigger_kind:
            # Partial woke us up (e.g. 请) but Vosk final lost the wake word.
            if trigger_kind in ("please", "ai_query"):
                query = self.extract_query(text)
                if query:
                    log(f"[llm-route] recovered from partial trigger: {query!r}")
                    if not self.cloud_suppressed:
                        self.suppress_cloud()
                    self.followup_until = 0.0
                    self.awaiting_cloud_until = 0.0
                    reply = self.query_llm(query) or "我这会儿没连上脑子，等会再问我一次吧。"
                    self.speak_reply(reply)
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
        if self.cloud_failure_handled:
            return
        self.cloud_failure_handled = True
        query = self.last_user_query.strip()
        if not query:
            log("[cloud-fallback] failure detected but no captured user query; ignoring")
            return
        log(f"[cloud-fallback] reason={reason} query={query!r}")
        self.awaiting_cloud_until = 0.0
        reply = self.query_llm(query)
        if not reply:
            reply = "我这会儿没连上脑子，等会再问我一次吧。"
        if tts_text and tts_start:
            dur = self.estimate_tts_seconds(tts_text)
            remain = dur - (time.time() - tts_start) + 0.35
            if remain > 0:
                # Let the cloud's apology finish naturally before speaking.
                self.sleep_draining(remain)
        self.speak_reply(reply)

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
        self.vad = StreamingVAD(
            self.model,
            on_partial=self.on_partial,
            threshold=float(self.cfg.get("vad_threshold", 120.0)),
        )
        self.start_capture()
        self.set_volume(self.volume_current)
        log("[assistant] hybrid listener ready")
        log(f"[assistant] ai_mode={self.ai_mode} volume={self.volume_current}")

    def run(self):
        self.start_time = time.time()
        log("[assistant] listening... (Ctrl+C to stop)")
        while not self.stop_event.is_set():
            if self.args.run_seconds and time.time() - self.start_time >= self.args.run_seconds:
                log(f"[assistant] run-seconds {self.args.run_seconds:.1f}s elapsed; stopping")
                break

            now = time.time()
            # Restore volume if an AI wake-only follow-up timed out.
            if self.followup_until and now > self.followup_until:
                self.followup_until = 0.0
                if self.cloud_suppressed:
                    log("[followup] timed out while muted; restoring volume")
                    self.force_volume_restore()
            if self.awaiting_cloud_until and now > self.awaiting_cloud_until:
                if not self.cloud_failure_handled:
                    log("[cloud-route] timeout waiting for cloud reply text")
                self.awaiting_cloud_until = 0.0

            if (not self.cloud_suppressed and now >= self.suppress_until
                    and now - self.last_slot_check > 30.0):
                self.last_slot_check = now
                try:
                    self.kill_memory_helpers_if_needed()
                except Exception as e:
                    log(f"[slots] periodic check failed: {e}")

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
                self.poll_cloud_logs()
                continue

            # Poll cloud logs between frames as well (every ~0.25s while awaiting).
            self.poll_cloud_logs()

            if not self.vad.in_speech:
                self.current_followup = time.time() < self.followup_until
            try:
                utt = self.vad.feed(frame)
            except Exception as e:
                log(f"[vad] feed error: {e}")
                self.vad.reset()
                continue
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
