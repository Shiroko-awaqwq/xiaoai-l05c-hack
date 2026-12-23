import array
import queue
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import l05c_hybrid_assistant as m
from l05c_latency import LatencyTracker, load_report
from test_hybrid_state_machine import FakeAssistant, instr


class ChunkConn:
    def __init__(self, chunks):
        self.chunks = list(chunks)

    def settimeout(self, t):
        pass

    def recv(self, n):
        if self.chunks:
            return self.chunks.pop(0)
        return b""

    def close(self):
        pass


class ConcurrencyAndSoakTests(unittest.TestCase):
    def test_audio_producer_consumer_bounded_queue(self):
        # 100 chunks of exactly one 20 ms frame (320 samples * 3ch * 2 bytes)
        arr = array.array("h", [150, 100, 200] * 320)
        chunk = arr.tobytes()
        self.assertEqual(len(chunk), 1920)
        q = queue.Queue(maxsize=4)
        stop = threading.Event()
        stream = m.AudioStream(ChunkConn([chunk] * 100), q, stop, preprocess=None)
        received = []
        consumer_done = threading.Event()

        def consumer():
            while not consumer_done.is_set() or not q.empty():
                try:
                    received.append(q.get(timeout=0.01))
                except queue.Empty:
                    pass

        ct = threading.Thread(target=consumer, daemon=True)
        ct.start()
        stream.start()
        time.sleep(0.01)
        stream.join(timeout=3.0)
        self.assertFalse(stream.is_alive())
        consumer_done.set()
        ct.join(timeout=2.0)
        remaining = q.qsize()
        self.assertEqual(len(received) + remaining + stream.dropped_frames, 100)
        self.assertLessEqual(q.maxsize, 4)
        self.assertTrue(all(len(f) == 640 for f in received))

    def test_latency_tracker_bounded_soak(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "latency.json"
            tracker = LatencyTracker({"max_samples": 25, "summary_every": 50},
                                     logger=lambda line: None, file_path=path)
            t0 = time.monotonic()
            for i in range(2000):
                tr = tracker.start("vosk", "测试")
                tr.mark("audio_received")
                tr.mark("asr_finished")
                tr.record_metric("vad_latency_ms", 480.0)
                tr.finish("ok")
            elapsed = time.monotonic() - t0
            self.assertEqual(tracker.total, 2000)
            self.assertEqual(len(tracker.samples), 25)
            data = load_report(path)
            self.assertEqual(data["requests"], 2000)
            self.assertLess(elapsed, 5.0)

    def test_vad_idle_soak_no_accumulation(self):
        frame = b"\x0a\x00" * 320
        vad = m.StreamingVAD(None, threshold=35.0, noise_margin=18.0)
        for _ in range(5000):
            res = vad.feed(frame)
            self.assertIsNone(res)
        self.assertFalse(vad.in_speech)
        self.assertEqual(len(vad.frames), 0)
        self.assertLessEqual(len(vad.preroll), vad.preroll.maxlen)
        self.assertTrue(10.0 <= vad.noise_floor <= 40.0)

    def test_audio_stall_status_avoids_restart_loop_without_data(self):
        f = FakeAssistant()
        a = f.a
        a.stream = type("S", (), {"last_data_ts": 100.0, "bytes_total": 0})()
        a.audio_stall_timeout_s = 15.0
        self.assertIsNone(a.audio_stall_status(now=110.0))
        self.assertEqual(a.audio_stall_status(now=120.0), "no_data")
        a.stream.bytes_total = 4096
        self.assertEqual(a.audio_stall_status(now=120.0), "restart")
        self.assertIsNone(a.audio_stall_status(now=110.0))

    def test_two_consecutive_cloud_commands_both_handled(self):
        a, calls = FakeAssistant(), None
        f = FakeAssistant(instr("awaken-1", "请你查询空调现在多少度", "d1"))
        a = f.a
        a.poll_cloud_asr()
        self.assertEqual(a.ha_direct_calls, ["查询空调现在多少度"])
        self.assertEqual(a.volume_ops[-1], 5)
        a.cloud_asr_last_poll = 0.0
        a.raw = instr("awaken-2", "关闭空调", "d2")
        a.poll_cloud_asr()
        self.assertEqual(a.ha_direct_calls, ["查询空调现在多少度", "关闭空调"])
        self.assertEqual(a.volume_ops[-1], 5)
        self.assertFalse(a.cloud_asr_muted)
        self.assertFalse(a.cloud_suppressed)


if __name__ == "__main__":
    unittest.main()
