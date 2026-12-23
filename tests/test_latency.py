import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from l05c_latency import LatencyTracker, load_report, percentile, summarize


class LatencyTests(unittest.TestCase):
    def test_percentile_nearest_rank(self):
        vals = [10, 20, 30, 40, 50]
        self.assertEqual(percentile(vals, 50), 30.0)
        self.assertEqual(percentile(vals, 95), 50.0)
        self.assertEqual(percentile([], 50), None)
        self.assertEqual(percentile([7], 95), 7.0)

    def test_summary_p50_p95(self):
        records = [
            {"vad_latency_ms": 100, "llm_first_token_ms": 200},
            {"vad_latency_ms": 200, "llm_first_token_ms": 400},
            {"vad_latency_ms": 300, "llm_first_token_ms": 600},
            {"vad_latency_ms": 400, "llm_first_token_ms": 800},
        ]
        s = summarize(records)
        self.assertEqual(s["vad_latency_ms"]["p50"], 200.0)
        self.assertEqual(s["vad_latency_ms"]["p95"], 400.0)
        self.assertEqual(s["llm_first_token_ms"]["mean"], 500.0)
        self.assertEqual(s["vad_latency_ms"]["count"], 4)

    def test_trace_stages_and_file_report(self):
        logs = []
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "latency.json"
            tracker = LatencyTracker({"summary_every": 2}, logger=logs.append, file_path=path)
            tr = tracker.start("cloud_asr", "你好")
            tr.mark("audio_received")
            tr.mark("asr_finished")
            time.sleep(0.05)
            tr.mark("intent_finished")
            tr.mark("llm_started")
            time.sleep(0.05)
            tr.mark("first_token_received")
            tr.mark("first_sentence_ready")
            tr.mark("tts_started")
            time.sleep(0.05)
            tr.mark("first_audio_ready")
            tr.mark("playback_started")
            tr.mark("playback_finished")
            rec = tr.finish("ok")
            self.assertEqual(rec["source"], "cloud_asr")
            self.assertGreater(rec["llm_first_token_ms"], 0)
            self.assertGreater(rec["tts_first_audio_ms"], 0)
            self.assertGreater(rec["total_reply_ms"], 0)
            self.assertIsNotNone(rec["first_playback_latency_ms"])
            self.assertTrue(any(line.startswith("[latency] ") for line in logs))
            # second record triggers periodic summary file + log
            tr2 = tracker.start("vosk", "再来")
            tr2.mark("audio_received")
            tr2.mark("asr_finished")
            tr2.record_metric("vad_latency_ms", 480.0)
            tr2.finish("ok")
            self.assertEqual(tracker.total, 2)
            self.assertTrue(any(line.startswith("[latency-summary] ") for line in logs))
            data = load_report(path)
            self.assertEqual(data["requests"], 2)
            self.assertIn("vad_latency_ms", data["metrics"])


if __name__ == "__main__":
    unittest.main()
