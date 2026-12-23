#!/usr/bin/env python3
"""Capture live microphone PCM from a Xiaomi Xiaoai L05C (NuttX 1.68.2) over WiFi.

Uses two firmware built-in apps already present on the speaker:
  - wifi_recorder <pc-ip> <port> : opens a TCP connection to the PC
  - uorb_wifi_recorder           : subscribes to uORB topic media_pcm16_3ch and
                                   streams 3-channel s16le / 16 kHz PCM over it

Control transports:
  --transport telnet  (default; pure WiFi, no serial cable required)
  --transport serial  (CH340 UART fallback, e.g. COM5)

Important L05C quirk: stock firmware has only 128 task slots and ~124 are used by
permanent system/service threads; this project's task256 patch raises the limit
to 256.  When the table is full, NSH built-ins fail
with "pthread_create failed: 16" (EBUSY) or "command not found".  This script
checks task-slot usage over the shell and frees slots by stopping Xiaomi's
statistics reporter (mico_statpoint / sp_nxreq / statpoint) and, if needed,
the memory monitor before starting the recorders.  The targets are selected by
name from `ps`; nothing else is killed.

Outputs <prefix>.raw, <prefix>.stereo.wav (ch1/ch2), <prefix>.mono.wav and
RMS/peak statistics.  See docs/audio-capture.md for protocol details.
"""
import argparse
import array
import math
import re
import socket
import sys
import threading
import time
import wave

try:
    import serial
except ImportError:
    serial = None

MAX_TASKS = 256  # patched firmware (task256); stock L05C is 128


class Listener(threading.Thread):
    def __init__(self, bind, port, seconds):
        super().__init__(daemon=True)
        self.bind = bind
        self.port = port
        self.seconds = seconds
        self.chunks = []
        self.conn_addr = None
        self.connected = threading.Event()
        self.done = threading.Event()
        self.error = None
        self.srv = None
        self.bytes_total = 0
        # 16 kHz * 3 ch * 2 bytes = 96 kB/s; allow generous jitter but never grow forever.
        self.max_bytes = int(max(1.0, float(seconds)) * 96000 * 1.5) + 65536

    def run(self):
        try:
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            srv.bind((self.bind, self.port))
            srv.listen(2)
            srv.settimeout(0.2)
            self.srv = srv
            deadline_accept = time.time() + 10.0
            conn = None
            while time.time() < deadline_accept and conn is None:
                try:
                    conn, addr = srv.accept()
                except socket.timeout:
                    continue
            if conn is None:
                self.error = "no connection from speaker within 10s"
                return
            self.conn_addr = addr
            self.connected.set()
            conn.settimeout(0.2)
            end = time.time() + self.seconds
            while time.time() < end:
                try:
                    data = conn.recv(65536)
                except socket.timeout:
                    continue
                except OSError:
                    break
                if not data:
                    break
                self.bytes_total += len(data)
                if self.bytes_total > self.max_bytes:
                    self.error = f"capture exceeded safety cap {self.max_bytes} bytes"
                    break
                self.chunks.append(data)
            try:
                conn.close()
            except OSError:
                pass
        except Exception as e:
            self.error = repr(e)
        finally:
            try:
                if self.srv:
                    self.srv.close()
            except OSError:
                pass
            self.done.set()

    def data(self):
        return b"".join(self.chunks)


class SerialConsole:
    def __init__(self, port):
        self.ser = serial.Serial(port, 921600, timeout=0.05, write_timeout=5)
        self.ser.reset_input_buffer()

    def read_until_prompt(self, timeout=5.0):
        buf = bytearray()
        end = time.time() + timeout
        while time.time() < end:
            d = self.ser.read(4096)
            if d:
                buf.extend(d)
                if b"ap>" in buf[-300:]:
                    break
        return bytes(buf)

    def send(self, cmd, wait=0.5, expect_prompt=False):
        self.ser.reset_input_buffer()
        self.ser.write(cmd.encode("utf-8") + b"\r\n")
        self.ser.flush()
        if expect_prompt:
            return self.read_until_prompt(timeout=5.0)
        time.sleep(wait)
        return self.read_until_prompt(timeout=0.3)

    def close(self):
        self.ser.close()


class TelnetConsole:
    IAC = 0xFF

    def __init__(self, host, port=23, timeout=6.0):
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.sock.settimeout(0.2)
        self.read_until_prompt(timeout=timeout)

    @staticmethod
    def strip_iac(data):
        # remove telnet IAC sequences (IAC + cmd + optional option)
        out = bytearray()
        i = 0
        n = len(data)
        while i < n:
            if data[i] == 0xFF and i + 1 < n:
                cmd = data[i + 1]
                if cmd in (0xFB, 0xFC, 0xFD, 0xFE) and i + 2 < n:
                    i += 3
                else:
                    i += 2
                continue
            out.append(data[i])
            i += 1
        return bytes(out)

    def drain(self, quiet=0.08, max_time=1.0):
        end = time.time() + max_time
        last = time.time()
        while time.time() < end and time.time() - last < quiet:
            try:
                d = self.sock.recv(65536)
                if d:
                    last = time.time()
            except socket.timeout:
                pass
            except OSError:
                break

    def read_until_prompt(self, timeout=5.0):
        buf = bytearray()
        end = time.time() + timeout
        while time.time() < end:
            try:
                d = self.sock.recv(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            if not d:
                break
            buf.extend(d)
            clean = self.strip_iac(bytes(buf))
            tail = clean[-60:]
            if b"ap>" in tail and tail.rstrip().endswith(b"ap> \x1b[K".rstrip()):
                # Give a tiny moment for any trailing bytes of the same prompt.
                time.sleep(0.05)
                self.drain(quiet=0.03, max_time=0.15)
                break
            if b"ap>" in clean[-300:] and len(clean) > 300 and b"ap>" in clean[-80:]:
                time.sleep(0.05)
                self.drain(quiet=0.03, max_time=0.15)
                break
        return self.strip_iac(bytes(buf))

    def send(self, cmd, wait=0.5, expect_prompt=False):
        self.drain()
        self.sock.sendall(cmd.encode("utf-8") + b"\r\n")
        if expect_prompt:
            return self.read_until_prompt(timeout=5.0)
        time.sleep(wait)
        return self.read_until_prompt(timeout=0.3)

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


def write_wav(path, samples, channels, rate=16000):
    with wave.open(path, "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(samples.tobytes())


def analyze(raw, out_prefix):
    frames = len(raw) // 6
    pcm = array.array("h")
    pcm.frombytes(raw[:frames * 6])
    if sys.byteorder != "little":
        pcm.byteswap()
    duration = frames / 16000 if frames else 0
    print(f"[capture] bytes={len(raw)} frames={frames} duration={duration:.2f}s rate={len(raw)/max(0.001,duration):.0f}B/s")
    for ch in range(3):
        vals = pcm[ch::3]
        if not vals:
            print(f"[capture] ch{ch}: empty")
            continue
        rms = math.sqrt(sum(v * v for v in vals) / len(vals))
        peak = max(abs(v) for v in vals)
        print(f"[capture] ch{ch}: rms={rms:.1f} peak={peak}")
    print("[capture] per-second mic RMS (ch1, ch2):")
    for s in range(0, frames // 16000 + 1):
        seg = pcm[s * 16000 * 3:(s + 1) * 16000 * 3]
        if not seg:
            break
        r1 = math.sqrt(sum(v * v for v in seg[1::3]) / max(1, len(seg[1::3])))
        r2 = math.sqrt(sum(v * v for v in seg[2::3]) / max(1, len(seg[2::3])))
        print(f"  sec {s}: ch1={r1:.1f} ch2={r2:.1f}")
    stereo = array.array("h", [0]) * (frames * 2)
    for i in range(frames):
        stereo[2 * i] = pcm[3 * i + 1]
        stereo[2 * i + 1] = pcm[3 * i + 2]
    mono = array.array("h", [0]) * frames
    for i in range(frames):
        mono[i] = int((pcm[3 * i + 1] + pcm[3 * i + 2]) / 2)
    if sys.byteorder != "little":
        stereo.byteswap()
        mono.byteswap()
    write_wav(out_prefix + ".stereo.wav", stereo, 2)
    write_wav(out_prefix + ".mono.wav", mono, 1)
    open(out_prefix + ".raw", "wb").write(raw)
    print(f"[capture] wrote {out_prefix}.stereo.wav / .mono.wav / .raw")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--transport", choices=["telnet", "serial"], default="telnet")
    ap.add_argument("--speaker-ip", default=None,
                    help="IP address of the L05C (required for telnet transport)")
    ap.add_argument("--telnet-port", type=int, default=23)
    ap.add_argument("--port-serial", default="COM5", help="serial port for --transport serial")
    ap.add_argument("--listen-bind", default="0.0.0.0")
    ap.add_argument("--pc-ip", default=None,
                    help="PC IP the speaker connects back to (auto-detected for telnet)")
    ap.add_argument("--tcp-port", type=int, default=19000)
    ap.add_argument("--seconds", type=float, default=10.0)
    ap.add_argument("--out-prefix", default="capture_voice")
    args = ap.parse_args()

    if args.transport == "telnet" and not args.speaker_ip:
        ap.error("--speaker-ip is required for telnet transport")
    if not args.pc_ip:
        if args.speaker_ip:
            # On multi-homed hosts (VPN/Tailscale + LAN) the routing table may
            # send traffic to the speaker through the VPN interface, whose source
            # address the speaker cannot call back.  Prefer a local IPv4 address
            # in the same subnet as the speaker, then fall back to route lookup.
            local_ips = []
            try:
                for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
                    ip = info[4][0]
                    if ip not in local_ips:
                        local_ips.append(ip)
            except OSError:
                pass
            spk = args.speaker_ip.split(".")
            chosen = None
            if len(spk) == 4:
                for same in (spk[:3], spk[:2]):
                    for ip in local_ips:
                        parts = ip.split(".")
                        if len(parts) == 4 and parts[:len(same)] == same and ip != args.speaker_ip:
                            chosen = ip
                            break
                    if chosen:
                        break
            if not chosen:
                try:
                    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                    probe.settimeout(3.0)
                    probe.connect((args.speaker_ip, args.telnet_port))
                    chosen = probe.getsockname()[0]
                    probe.close()
                except OSError as e:
                    ap.error(f"could not auto-detect --pc-ip ({e}); pass --pc-ip explicitly")
            args.pc_ip = chosen
            print(f"[capture] auto-detected local IPv4 candidates={local_ips} -> {chosen}")
        else:
            ap.error("--pc-ip is required for serial transport")
    print(f"[capture] PC IP for speaker callback: {args.pc_ip}")

    listener = Listener(args.listen_bind, args.tcp_port, args.seconds)
    listener.start()
    time.sleep(0.3)

    if args.transport == "telnet":
        console = TelnetConsole(args.speaker_ip, args.telnet_port)
    else:
        if serial is None:
            raise RuntimeError("pyserial is required for serial transport")
        console = SerialConsole(args.port_serial)

    pid = None
    started = False
    try:
        def send(cmd, wait=0.5, expect_prompt=False):
            nonlocal pid
            out = console.send(cmd, wait=wait, expect_prompt=expect_prompt)
            txt = out.decode("utf-8", "replace")
            m = re.search(r"(?<!uorb_)wifi_recorder \[(\d+):\d+\]", txt)
            if m:
                pid = int(m.group(1))
            return txt

        def get_ps_rows():
            txt = console.send("ps", wait=1.0, expect_prompt=True).decode("utf-8", "replace")
            rows = []
            for line in txt.splitlines():
                m = re.match(r"^\s*(\d+)\s+(\d+)\s+\d+\s", line)
                if m:
                    rows.append((int(m.group(1)), int(m.group(2)), line))
            return rows

        def kill_task(p):
            console.send(f"kill -9 {p}", wait=0.25, expect_prompt=True)

        # Patched task table has 256 slots; ~123 are permanent BES/services threads.
        # Builtin apps and pthreads need free slots, so reclaim a few from non-essential tasks.
        # Shortly after a reboot the boot services are still spawning; wait until the count settles.
        prev_used = -1
        rows = get_ps_rows()
        for _ in range(40):
            used = len(rows)
            if used >= 120 and used == prev_used:
                break
            prev_used = used
            time.sleep(2.0)
            rows = get_ps_rows()
        print(f"[capture] task slots: used={len(rows)} free={max(0, MAX_TASKS - len(rows))}")
        stale_rec = [p for p, g, l in rows if "wifi_recorder" in l and "uorb_wifi_recorder" not in l]
        stale_uorb = [p for p, g, l in rows if "uorb_wifi_recorder" in l]
        for p in stale_rec + stale_uorb:
            for tp, tg, tl in rows:
                if tg == p and tp != p:
                    kill_task(tp)
            kill_task(p)
        if stale_rec or stale_uorb:
            rows = get_ps_rows()
        if MAX_TASKS - len(rows) < 5:
            for p, g, l in rows:
                if re.search(r"\b(mico_statpoint|sp_nxreq|statpoint)\b", l):
                    kill_task(p)
            rows = get_ps_rows()
        if MAX_TASKS - len(rows) < 4:
            for p, g, l in rows:
                if "mico_memory_monitor" in l or "mico_memory_manager" in l:
                    kill_task(p)
            rows = get_ps_rows()
        print(f"[capture] task slots after cleanup: used={len(rows)} free={max(0, MAX_TASKS - len(rows))}")

        # Props are runtime-only (lost on reboot); set them over whatever transport we use.
        console.send("setprop uorb_wifi_recorder.unlock true", wait=0.3, expect_prompt=True)
        console.send("setprop uorb_wifi_recorder.type wifi", wait=0.3, expect_prompt=True)
        print("[capture] unlock/type props set")
        print(send("uorb_wifi_recorder type wifi", wait=0.5, expect_prompt=True)[-300:])
        print("[capture] starting wifi_recorder & uorb_wifi_recorder...")
        out1 = send(f"wifi_recorder {args.pc_ip} {args.tcp_port} &", wait=0.5, expect_prompt=True)
        print(out1[-300:])
        out2 = send("uorb_wifi_recorder start &", wait=0.5, expect_prompt=True)
        print(out2[-300:])
        started = True

        if not listener.connected.wait(timeout=10.0):
            raise RuntimeError(f"speaker did not connect to {args.pc_ip}:{args.tcp_port}: {listener.error}")

        print(f"[capture] connected from {listener.conn_addr}, capturing {args.seconds}s...")
        listener.done.wait(timeout=args.seconds + 8.0)
        if not listener.done.is_set():
            raise RuntimeError("listener did not finish in time")

        print(send("uorb_wifi_recorder stop", wait=0.8, expect_prompt=True)[-300:])
    finally:
        try:
            if started:
                console.send("uorb_wifi_recorder stop", wait=0.5, expect_prompt=True)
            if not pid:
                txt = console.send("ps", wait=0.8, expect_prompt=True).decode("utf-8", "replace")
                m = re.search(r"^\s*(\d+)\s+\d+.*?(?<!uorb_)wifi_recorder\s", txt, re.M)
                if m:
                    pid = int(m.group(1))
            if pid:
                # wifi_recorder spawns sender pthreads in its own group; kill those too.
                txt = console.send("ps", wait=0.8, expect_prompt=True).decode("utf-8", "replace")
                kids = []
                for line in txt.splitlines():
                    parts = line.split()
                    if len(parts) >= 5 and parts[0].isdigit() and parts[1].isdigit():
                        if int(parts[1]) == pid and int(parts[0]) != pid:
                            kids.append(int(parts[0]))
                for k in kids:
                    print(f"[capture] killing wifi_recorder thread {k}")
                    console.send(f"kill -9 {k}", wait=0.3, expect_prompt=True)
                print(f"[capture] killing wifi_recorder pid {pid}")
                console.send(f"kill -9 {pid}", wait=0.5, expect_prompt=True)
        except Exception as e:
            print("[capture] cleanup error:", e)
        finally:
            try:
                console.close()
            except Exception:
                pass

    raw = listener.data()
    if listener.error:
        print("[capture] listener error:", listener.error)
    if not raw:
        raise RuntimeError("no PCM data captured")
    analyze(raw, args.out_prefix)


if __name__ == "__main__":
    main()
