#!/usr/bin/env python3
"""Local voice assistant for Xiaomi Xiaoai L05C over WiFi (no cloud, no serial).

End-to-end loop, all over the LAN:
  1. telnetd controls the stock `wifi_recorder` + `uorb_wifi_recorder` apps;
  2. the speaker streams 3-channel 16 kHz PCM to this PC over TCP;
  3. energy VAD segments utterances and Vosk (offline Chinese model) transcribes;
  4. wake-word matching + a small local command router (time/date/volume/echo),
     with an optional OpenAI-compatible LLM endpoint;
  5. Windows SAPI (built-in local voice) synthesizes the reply to WAV;
  6. the WAV is uploaded over HTTP with the stock `curl` built-in app and played
     by `aivsproxy lplayer` (default) or `MSTC_WAVPlay` (fallback).

The stock Xiaomi cloud voice service is left running; choose a wake phrase such
as "本地助手" (default list includes several) to avoid triggering it.  See
docs/local-voice-assistant.md for setup, model download and test instructions.
"""
import argparse
import array
import collections
import functools
import http.server
import json
import math
import os
import queue
import re
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import wave
from datetime import datetime

from l05c_telnet import MAX_TASKS, TelnetConsole, ps_rows

try:
    import vosk
except ImportError:
    vosk = None

FRAME_SAMPLES = 320          # 20 ms @ 16 kHz
FRAME_BYTES = FRAME_SAMPLES * 2
SAMPLE_RATE = 16000
PUNCT_RE = re.compile(r"[\s，。！？、,.!?;；:：\"'“”‘’()（）\[\]【】<>《》~～·…\-—]+")
CN_DIGITS = "零一二三四五六七八九"
WEEKDAYS = "一二三四五六日"


def log(*a):
    print(f"[{datetime.now().strftime('%H:%M:%S')}]", *a, flush=True)


def detect_local_ip(speaker_ip, telnet_port=23):
    """Pick a local IPv4 in the same subnet as the speaker (multi-homed safe)."""
    local_ips = []
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip not in local_ips:
                local_ips.append(ip)
    except OSError:
        pass
    spk = speaker_ip.split(".")
    chosen = None
    if len(spk) == 4:
        for same in (spk[:3], spk[:2]):
            for ip in local_ips:
                parts = ip.split(".")
                if len(parts) == 4 and parts[:len(same)] == same and ip != speaker_ip:
                    chosen = ip
                    break
            if chosen:
                break
    if not chosen:
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        probe.settimeout(3.0)
        try:
            probe.connect((speaker_ip, telnet_port))
            chosen = probe.getsockname()[0]
        finally:
            probe.close()
    return chosen, local_ips


def normalize_text(text):
    """Remove spaces/punctuation and normalize Vosk homophones for matching."""
    t = PUNCT_RE.sub("", text or "")
    t = t.replace("小艾", "小爱").replace("晓爱", "小爱")
    return t


def cn_number(n):
    n = int(n)
    if n < 0:
        return "负" + cn_number(-n)
    if n < 10:
        return CN_DIGITS[n]
    if n < 20:
        return "十" + (CN_DIGITS[n % 10] if n % 10 else "")
    if n < 100:
        return CN_DIGITS[n // 10] + "十" + (CN_DIGITS[n % 10] if n % 10 else "")
    if n < 1000:
        return CN_DIGITS[n // 100] + "百" + (cn_number(n % 100) if n % 100 else "")
    return str(n)


def format_time_reply(dt=None):
    dt = dt or datetime.now()
    h = dt.hour
    if h < 6:
        period = "凌晨"
    elif h < 9:
        period = "早上"
    elif h < 12:
        period = "上午"
    elif h < 14:
        period = "中午"
    elif h < 18:
        period = "下午"
    else:
        period = "晚上"
    h12 = h % 12 or 12
    if dt.minute == 0:
        return f"现在是{period}{cn_number(h12)}点整"
    return f"现在是{period}{cn_number(h12)}点{cn_number(dt.minute)}分"


def format_date_reply(dt=None):
    dt = dt or datetime.now()
    return (f"今天是{cn_number(dt.month)}月{cn_number(dt.day)}日，"
            f"星期{WEEKDAYS[dt.weekday()]}")


def frame_rms(frame):
    samples = struct.unpack(f"<{len(frame) // 2}h", frame)
    return math.sqrt(sum(x * x for x in samples) / max(1, len(samples)))


class VAD:
    """Adaptive energy VAD producing complete utterance PCM byte strings."""

    def __init__(self, threshold=45.0, min_speech_ms=180, silence_ms=650,
                 max_utterance_s=15.0, preroll_ms=300):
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

    def threshold_now(self):
        return max(self.threshold, self.noise_floor * 1.8, self.noise_floor + 15.0)

    def reset_utterance(self):
        self.in_speech = False
        self.frames = []
        self.speech_frames = 0
        self.silence_count = 0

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

        if self.silence_count >= self.silence_frames or len(self.frames) >= self.max_frames:
            pcm = b"".join(self.frames)
            enough = self.speech_frames >= self.min_speech_frames
            self.reset_utterance()
            return pcm if enough else None
        return None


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
                # ch0 is the near-zero reference channel; average ch1/ch2 mics.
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


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass


def start_http_server(directory, port):
    handler = functools.partial(QuietHandler, directory=directory)
    try:
        httpd = http.server.ThreadingHTTPServer(("0.0.0.0", port), handler)
    except OSError as e:
        log(f"[http] port {port} unavailable ({e}); picking a free port")
        httpd = http.server.ThreadingHTTPServer(("0.0.0.0", 0), handler)
    actual_port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    return httpd, actual_port


def sapi_tts(text, out_wav, voice=None, rate=0, timeout=30):
    """Synthesize text to a 16 kHz mono s16 WAV with Windows SAPI (offline)."""
    ps_script = r"""
param([string]$TextPath, [string]$OutPath, [string]$Voice, [int]$Rate)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Speech
$s = New-Object System.Speech.Synthesis.SpeechSynthesizer
if ($Voice) {
    try { $s.SelectVoice($Voice) } catch { }
}
$s.Rate = $Rate
$fmt = New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo(16000,
    [System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen,
    [System.Speech.AudioFormat.AudioChannel]::Mono)
$s.SetOutputToWaveFile($OutPath, $fmt)
$txt = [System.IO.File]::ReadAllText($TextPath, [System.Text.Encoding]::UTF8)
$s.Speak($txt)
$s.Dispose()
"""
    directory = os.path.dirname(os.path.abspath(out_wav)) or "."
    os.makedirs(directory, exist_ok=True)
    txt_path = os.path.join(directory, "_tts_text.tmp")
    ps1_path = os.path.join(directory, "_sapi_tts.ps1")
    with open(txt_path, "w", encoding="utf-8") as f:
        f.write(text)
    with open(ps1_path, "w", encoding="utf-8") as f:
        f.write(ps_script)
    cmd = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", ps1_path,
           txt_path, os.path.abspath(out_wav), voice or "", str(int(rate))]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    try:
        os.remove(txt_path)
        os.remove(ps1_path)
    except OSError:
        pass
    if res.returncode != 0 or not os.path.exists(out_wav):
        raise RuntimeError(f"SAPI TTS failed rc={res.returncode}: {res.stderr.strip()[:400]}")
    return wav_duration(out_wav)


def wav_duration(path):
    with wave.open(path, "rb") as w:
        return w.getnframes() / float(w.getframerate())


def wav_to_raw48k(wav_path, raw_path):
    """Convert a mono s16 WAV to 48 kHz mono s16le raw for MSTC_WAVPlay."""
    with wave.open(wav_path, "rb") as w:
        ch, sw, sr, n = w.getnchannels(), w.getsampwidth(), w.getframerate(), w.getnframes()
        raw = w.readframes(n)
    if ch != 1 or sw != 2:
        raise RuntimeError(f"WAV must be mono s16 (got ch={ch}, sampwidth={sw})")
    samples = struct.unpack(f"<{n}h", raw)
    if sr == 48000:
        out_samples = samples
    else:
        out_n = int(round(n * 48000.0 / sr))
        ratio = sr / 48000.0
        out = []
        for i in range(out_n):
            x = i * ratio
            j = int(x)
            if j >= n - 1:
                v = samples[-1] if n else 0
            else:
                f = x - j
                v = int(samples[j] * (1 - f) + samples[j + 1] * f)
            out.append(v)
        out_samples = out
    with open(raw_path, "wb") as f:
        f.write(struct.pack(f"<{len(out_samples)}h", *out_samples))
    return len(out_samples) / 48000.0


class VoiceCore:
    def __init__(self, args):
        self.args = args
        self.model = None
        if vosk is None:
            raise RuntimeError(
                "vosk is not installed. Run: uv run --no-project --with vosk python "
                "scripts/l05c_voice_assistant.py ... (or pip install vosk)"
            )
        model_path = args.vosk_model
        if not os.path.isdir(model_path):
            raise RuntimeError(
                f"Vosk model not found at {model_path}. Download vosk-model-small-cn-0.22.zip "
                "from https://alphacephei.com/vosk/models/ and extract into models/."
            )
        vosk.SetLogLevel(-1)
        self.model = vosk.Model(model_path)
        self.wake_words = [normalize_text(w) for w in args.wake if normalize_text(w)]
        if not self.wake_words:
            self.wake_words = ["小爱同学"]

    def transcribe(self, pcm):
        """Run Vosk on mono 16 kHz s16le PCM bytes, return raw text."""
        rec = vosk.KaldiRecognizer(self.model, SAMPLE_RATE)
        texts = []
        for i in range(0, len(pcm), 3200):
            if rec.AcceptWaveform(pcm[i:i + 3200]):
                t = json.loads(rec.Result()).get("text", "").strip()
                if t:
                    texts.append(t)
        t = json.loads(rec.FinalResult()).get("text", "").strip()
        if t:
            texts.append(t)
        return " ".join(texts)

    def match_wake(self, text):
        norm = normalize_text(text)
        best = None
        for wake in sorted(self.wake_words, key=len, reverse=True):
            idx = norm.find(wake)
            if idx >= 0:
                cand = (idx, wake)
                if best is None or cand[0] < best[0] or (cand[0] == best[0] and len(wake) > len(best[1])):
                    best = cand
        if best is None:
            return None
        idx, wake = best
        return norm[idx + len(wake):]

    def query_llm(self, text):
        url = self.args.llm_url
        if not url:
            return None
        payload = {
            "model": self.args.llm_model,
            "messages": [
                {"role": "system", "content": self.args.llm_system},
                {"role": "user", "content": text},
            ],
            "stream": False,
        }
        headers = {"Content-Type": "application/json"}
        if self.args.llm_api_key:
            headers["Authorization"] = "Bearer " + self.args.llm_api_key
        req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.args.llm_timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            msg = data["choices"][0]["message"]["content"].strip()
            return msg
        except Exception as e:
            log(f"[llm] request failed: {e}")
            return None


class VoiceAssistant:
    def __init__(self, args):
        self.args = args
        self.core = VoiceCore(args)
        self.pc_ip = args.pc_ip
        self.console = None
        self.httpd = None
        self.http_port = None
        self.listener = None
        self.conn = None
        self.stream = None
        self.audio_q = queue.Queue(maxsize=300)
        self.stop_event = threading.Event()
        self.volume_current = args.volume if args.volume is not None else 10
        self.volume_known = args.volume is not None
        self.followup_until = 0.0
        os.makedirs(args.out_dir, exist_ok=True)
        os.makedirs(args.utterance_dir, exist_ok=True)

    # ---------- telnet helpers ----------
    def send(self, cmd, timeout=5.0):
        out = self.console.send(cmd, timeout=timeout)
        txt = out.decode("utf-8", "replace")
        return txt

    def get_rows(self):
        return ps_rows(self.console)

    def kill_memory_helpers_if_needed(self):
        rows = self.get_rows()
        free = MAX_TASKS - len(rows)
        log(f"[slots] used={len(rows)} free={free}")
        if free < 6:
            killed = False
            for p, g, l in rows:
                if re.search(r"\b(mico_statpoint|sp_nxreq|statpoint)\b", l):
                    self.send(f"kill -9 {p}", timeout=3)
                    killed = True
            if killed:
                rows = self.get_rows()
            if MAX_TASKS - len(rows) < 6:
                for p, g, l in rows:
                    if "mico_memory_monitor" in l or "mico_memory_manager" in l:
                        self.send(f"kill -9 {p}", timeout=3)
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
        self.console = TelnetConsole(self.args.speaker_ip, self.args.telnet_port)
        # Wait until boot-time services settle if just rebooted.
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
        self.listener.bind((self.args.listen_bind, self.args.tcp_port))
        self.listener.listen(1)
        self.listener.settimeout(15.0)

        for cmd in ("setprop uorb_wifi_recorder.unlock true",
                    "setprop uorb_wifi_recorder.type wifi",
                    "uorb_wifi_recorder type wifi"):
            self.send(cmd, timeout=5)
            time.sleep(0.15)
        log(self.send(f"wifi_recorder {self.pc_ip} {self.args.tcp_port} &", timeout=5).strip())
        log(self.send("uorb_wifi_recorder start &", timeout=5).strip())
        try:
            self.conn, addr = self.listener.accept()
        except socket.timeout:
            raise RuntimeError("speaker did not connect to the audio TCP port within 15s")
        log(f"[audio] connected from {addr}")
        self.stream = AudioStream(self.conn, self.audio_q, self.stop_event)
        self.stream.start()
        time.sleep(0.2)

    # ---------- upload / playback ----------
    def upload(self, local_path, remote_path):
        name = os.path.basename(local_path)
        size = os.path.getsize(local_path)
        url = f"http://{self.pc_ip}:{self.http_port}/{name}"
        timeout = max(10.0, size / 15000.0 + 10.0)
        log(f"[upload] {name} ({size} bytes) -> {remote_path}")
        self.send(f"curl -s -o {remote_path} {url}", timeout=timeout)
        ls = self.send(f"ls -l {remote_path}", timeout=5)
        if str(size) not in ls:
            raise RuntimeError(f"upload size check failed for {remote_path}: {ls.strip()[-160:]}")
        return size

    def set_volume(self, n):
        n = max(0, min(100, int(n)))
        try:
            self.send(f"aivsproxy volume {n}", timeout=5)
        except Exception as e:
            log(f"[volume] set {n} failed: {e}")
            return
        self.volume_current = n
        self.volume_known = True
        log(f"[volume] media volume -> {n}")

    def stop_playback(self):
        try:
            self.send("aivsproxy lplayer 0", timeout=5)
        except Exception as e:
            log(f"[playback] stop warning: {e}")

    def kill_stuck_mstc(self):
        """Kill a lingering MSTC_WAVPlay task/playthread (e.g. after a timeout)."""
        try:
            rows = self.get_rows()
        except Exception as e:
            log(f"[playback] mstc cleanup ps warning: {e}")
            return
        mains = [p for p, g, l in rows if "MSTC_WAVPlay" in l]
        for main_pid in mains:
            for tp, tg, tl in rows:
                if tg == main_pid and tp != main_pid:
                    self.send(f"kill -9 {tp}", timeout=3)
            self.send(f"kill -9 {main_pid}", timeout=3)
        if mains:
            log(f"[playback] killed {len(mains)} lingering MSTC_WAVPlay task(s)")

    def play_wav(self, wav_path):
        duration = wav_duration(wav_path)
        if self.args.volume is not None or self.volume_known:
            self.set_volume(self.volume_current)
        if self.args.backend == "lplayer":
            self.upload(wav_path, "/data/local_wav.wav")
            out = self.send("aivsproxy lplayer 1", timeout=5)
            log(f"[play] lplayer start ret={out.strip()[-100:]}")
            # Drain buffered mic audio while we are speaking to avoid self-trigger.
            deadline = time.time() + duration + 0.4
            while time.time() < deadline:
                time.sleep(0.1)
            self.stop_playback()
            log(f"[play] lplayer finished ({duration:.2f}s)")
        else:
            raw_path = os.path.join(self.args.out_dir, "reply_48k.raw")
            raw_dur = wav_to_raw48k(wav_path, raw_path)
            self.upload(raw_path, "/data/assistant_reply_48k.raw")
            out = self.send("MSTC_WAVPlay /data/assistant_reply_48k.raw", timeout=raw_dur + 8.0)
            ok = "MSTC_R_Succ" in out
            log(f"[play] MSTC_WAVPlay done ({raw_dur:.2f}s), ok={ok}")
            if not ok:
                self.kill_stuck_mstc()
        # Flush audio captured during playback and reset VAD.
        self.flush_audio()

    def flush_audio(self):
        while True:
            try:
                self.audio_q.get_nowait()
            except queue.Empty:
                break
        self.vad = VAD(self.args.threshold, self.args.min_speech_ms,
                       self.args.silence_ms, self.args.max_utterance_s)

    def speak(self, text):
        if not text:
            return
        log(f"[tts] {text}")
        wav_path = os.path.join(self.args.out_dir, "last_reply.wav")
        duration = sapi_tts(text, wav_path, self.args.voice, self.args.rate)
        log(f"[tts] wrote {wav_path} ({duration:.2f}s)")
        if self.args.no_play:
            log("[play] --no-play: not uploading/playing")
            return
        try:
            self.play_wav(wav_path)
        except Exception as e:
            log(f"[play] failed: {e}")

    # ---------- reply logic ----------
    def make_reply(self, text):
        t = normalize_text(text)
        if not t:
            return None
        # stop / quiet
        if any(k in t for k in ("别说了", "安静", "闭嘴", "停止播放", "停下")):
            self.stop_playback()
            return None
        # volume control
        m = re.search(r"(?:音量|声音)(?:调到|设为|设置到|变成)?(\d{1,3})", t)
        if m:
            n = int(m.group(1))
            self.set_volume(n)
            return f"音量已调到{cn_number(n)}"
        if any(k in t for k in ("声音小", "音量小", "小声", "小一点")):
            n = max(0, self.volume_current - 10)
            self.set_volume(n)
            return f"音量已调到{cn_number(n)}"
        if any(k in t for k in ("声音大", "音量大", "大声", "大一点")):
            n = min(100, self.volume_current + 10)
            self.set_volume(n)
            return f"音量已调到{cn_number(n)}"
        # time / date
        if any(k in t for k in ("几点", "时间", "时刻")):
            return format_time_reply()
        if any(k in t for k in ("几号", "日期", "星期", "礼拜", "几月")):
            return format_date_reply()
        if any(k in t for k in ("你是谁", "叫什么", "什么助手", "介绍一下")):
            return "我是本地语音助手，在你的局域网里运行，不经过小米云端。"
        if re.match(r"^(你好|嗨|哈喽|hello|hi)", t):
            return "你好，我在。"
        # explicit echo test
        m = re.match(r"^(?:请)?(?:重复|复述|跟着说|说一遍|学我说)(?:一遍)?(.+)$", t)
        if m:
            payload = m.group(1)
            if payload:
                return payload
        # optional LLM
        if self.args.llm_url:
            answer = self.core.query_llm(t)
            if answer:
                return answer
        return f"我听到你说：{t}。"

    def handle_utterance(self, pcm, source="live"):
        ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
        if self.args.save_utterances:
            wav_path = os.path.join(self.args.utterance_dir, f"utt_{ts}.wav")
            try:
                with wave.open(wav_path, "wb") as w:
                    w.setnchannels(1)
                    w.setsampwidth(2)
                    w.setframerate(SAMPLE_RATE)
                    w.writeframes(pcm)
            except OSError as e:
                log(f"[utterance] save warning: {e}")
        t0 = time.time()
        text = self.core.transcribe(pcm)
        dur = len(pcm) / 2.0 / SAMPLE_RATE
        log(f"[asr] ({source}, {dur:.2f}s, {time.time()-t0:.2f}s) {text!r}")
        if not text:
            return
        wake_cmd = self.core.match_wake(text)
        now = time.time()
        if wake_cmd is not None:
            command = wake_cmd
            if not command:
                log(f"[wake] detected; listening for a follow-up command ({self.args.followup_s:.0f}s)")
                self.followup_until = now + self.args.followup_s
                if self.args.ack:
                    self.speak(self.args.ack)
                return
            self.followup_until = 0.0
        elif now < self.followup_until:
            command = normalize_text(text)
            self.followup_until = 0.0
            log(f"[wake] follow-up command: {command}")
        else:
            log("[wake] no wake word; ignored (say e.g. 本地助手)")
            return
        reply = self.make_reply(command)
        if reply:
            self.speak(reply)

    # ---------- lifecycle ----------
    def setup(self):
        self.httpd, self.http_port = start_http_server(self.args.out_dir, self.args.http_port)
        log(f"[http] serving {self.args.out_dir} on {self.pc_ip}:{self.http_port}")
        self.start_capture()
        self.vad = VAD(self.args.threshold, self.args.min_speech_ms,
                       self.args.silence_ms, self.args.max_utterance_s)
        if self.args.volume is not None:
            self.set_volume(self.args.volume)

    def run(self):
        log("[assistant] listening... (Ctrl+C to stop)")
        start = time.time()
        while not self.stop_event.is_set():
            if self.args.run_seconds and time.time() - start >= self.args.run_seconds:
                log(f"[assistant] run-seconds {self.args.run_seconds:.1f}s elapsed; stopping")
                break
            try:
                frame = self.audio_q.get(timeout=0.5)
            except queue.Empty:
                if self.stream and not self.stream.is_alive():
                    log("[assistant] audio stream ended unexpectedly; exiting")
                    break
                continue
            pcm = self.vad.feed(frame)
            if pcm:
                try:
                    self.handle_utterance(pcm, source="live")
                except Exception as e:
                    log(f"[assistant] utterance handling error: {e}")
                    self.followup_until = 0.0
                if not self.followup_until:
                    self.flush_audio()
            if time.time() > self.followup_until > 0:
                self.followup_until = 0.0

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
                self.stop_playback()
                self.kill_stuck_mstc()
                self.stop_recorder()
            except Exception as e:
                log(f"[cleanup] {e}")
            finally:
                try:
                    self.console.close()
                except Exception:
                    pass
        if self.httpd:
            try:
                self.httpd.shutdown()
                self.httpd.server_close()
            except Exception:
                pass


def build_arg_parser():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--speaker-ip", required=True, help="L05C IP (telnetd port)")
    ap.add_argument("--telnet-port", type=int, default=23)
    ap.add_argument("--pc-ip", default=None, help="PC LAN IP the speaker calls back (auto by default)")
    ap.add_argument("--listen-bind", default="0.0.0.0")
    ap.add_argument("--tcp-port", type=int, default=19000)
    ap.add_argument("--http-port", type=int, default=18080)
    ap.add_argument("--vosk-model", default="models/vosk-model-small-cn-0.22")
    ap.add_argument("--wake", action="append", default=None,
                    help="wake phrase (repeatable); default: 小爱同学 你好小爱 小爱小爱 本地助手")
    ap.add_argument("--backend", choices=["lplayer", "mstc"], default="lplayer",
                    help="playback path: aivsproxy lplayer (system media player) or MSTC_WAVPlay (raw 48k)")
    ap.add_argument("--volume", type=int, default=None,
                    help="set media volume 0-100 at startup (default: leave current device volume)")
    ap.add_argument("--voice", default=None, help="Windows SAPI voice name (default: system zh-CN)")
    ap.add_argument("--rate", type=int, default=0, help="SAPI speaking rate -10..10")
    ap.add_argument("--threshold", type=float, default=45.0, help="VAD RMS threshold floor")
    ap.add_argument("--min-speech-ms", type=int, default=180)
    ap.add_argument("--silence-ms", type=int, default=650)
    ap.add_argument("--max-utterance-s", type=float, default=15.0)
    ap.add_argument("--followup-s", type=float, default=6.0)
    ap.add_argument("--ack", default="", help="optional spoken reply after wake word only")
    ap.add_argument("--llm-url", default=None, help="OpenAI-compatible /v1/chat/completions URL")
    ap.add_argument("--llm-model", default="qwen2.5:0.5b")
    ap.add_argument("--llm-api-key", default=os.environ.get("OPENAI_API_KEY", ""))
    ap.add_argument("--llm-system", default="你是一个简短、友善的中文语音助手，回答尽量控制在两三句话内。")
    ap.add_argument("--llm-timeout", type=float, default=30.0)
    ap.add_argument("--out-dir", default="backup/assistant_out")
    ap.add_argument("--utterance-dir", default="backup/assistant_utterances")
    ap.add_argument("--no-save-utterances", dest="save_utterances", action="store_false")
    ap.add_argument("--no-play", action="store_true", help="synthesize reply TTS but skip upload/playback")
    ap.add_argument("--run-seconds", type=float, default=0.0,
                    help="stop automatically after this many seconds (0 = run until Ctrl+C)")
    ap.add_argument("--text-command", default=None,
                    help="debug: run one text command (no mic capture), then exit")
    ap.add_argument("--transcribe-file", default=None,
                    help="debug: transcribe a 16 kHz mono WAV and exit")
    ap.set_defaults(save_utterances=True)
    return ap


def main():
    ap = build_arg_parser()
    args = ap.parse_args()
    if not args.wake:
        args.wake = ["小爱同学", "你好小爱", "小爱小爱", "本地助手"]

    if args.transcribe_file:
        core = VoiceCore(args)
        with wave.open(args.transcribe_file, "rb") as w:
            if w.getnchannels() != 1 or w.getsampwidth() != 2 or w.getframerate() != SAMPLE_RATE:
                raise SystemExit("expected mono 16-bit 16 kHz WAV")
            pcm = w.readframes(w.getnframes())
        text = core.transcribe(pcm)
        print(text)
        cmd = core.match_wake(text)
        print(f"normalized={normalize_text(text)!r} wake_remainder={cmd!r}")
        return

    if args.text_command:
        # Debug command path: still connects to speaker for upload/playback unless --no-play.
        if not args.pc_ip:
            args.pc_ip, _ = detect_local_ip(args.speaker_ip, args.telnet_port)
        core = VoiceCore(args)
        if args.no_play:
            class Dummy:
                pass
            d = Dummy()
            d.core = core
            d.args = args
            d.volume_current = args.volume if args.volume is not None else 10
            d.volume_known = args.volume is not None
            d.stop_playback = lambda: None
            d.set_volume = lambda n: print(f"[volume] -> {n}")
            reply = VoiceAssistant.make_reply(d, args.text_command)
            print(f"command={args.text_command!r} reply={reply!r}")
            if reply:
                os.makedirs(args.out_dir, exist_ok=True)
                wav_path = os.path.join(args.out_dir, "last_reply.wav")
                dur = sapi_tts(reply, wav_path, args.voice, args.rate)
                print(f"tts wrote {wav_path} ({dur:.2f}s)")
            return
        assistant = VoiceAssistant(args)
        try:
            assistant.httpd, assistant.http_port = start_http_server(args.out_dir, args.http_port)
            log(f"[http] serving {args.out_dir} on {args.pc_ip}:{assistant.http_port}")
            assistant.console = TelnetConsole(args.speaker_ip, args.telnet_port)
            assistant.vad = VAD(args.threshold, args.min_speech_ms,
                                args.silence_ms, args.max_utterance_s)
            reply = assistant.make_reply(args.text_command)
            print(f"command={args.text_command!r} reply={reply!r}")
            if reply:
                assistant.speak(reply)
        finally:
            try:
                if assistant.console:
                    assistant.console.close()
            except Exception:
                pass
            if assistant.httpd:
                assistant.httpd.shutdown()
                assistant.httpd.server_close()
        return

    if not args.pc_ip:
        args.pc_ip, cands = detect_local_ip(args.speaker_ip, args.telnet_port)
        log(f"[net] local IPv4 candidates={cands} -> {args.pc_ip}")
    assistant = VoiceAssistant(args)
    try:
        assistant.setup()
        assistant.run()
    except KeyboardInterrupt:
        log("[assistant] interrupted")
    finally:
        assistant.cleanup()


if __name__ == "__main__":
    main()
