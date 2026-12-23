import collections
import json
import queue
import struct
import sys
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import l05c_hybrid_assistant as m
from l05c_latency import LatencyTracker
from test_hybrid_state_machine import FakeAssistant, instr


def make_frame(value, samples=320):
    return struct.pack(f"<{samples}h", *([value] * samples))


def sse_lines(*pieces):
    lines = []
    for p in pieces:
        obj = {"choices": [{"delta": {"content": p}}]}
        lines.append(("data: " + json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
        lines.append(b"\n")
    lines.append(b"data: [DONE]\n\n")
    return lines


class FakeLLMResp:
    def __init__(self, lines):
        self.lines = lines

    def __iter__(self):
        return iter(self.lines)

    def close(self):
        pass


class FakeLLMClient:
    def __init__(self, responses):
        self.responses = list(responses)
        self.payloads = []
        self.releases = []

    def post_stream(self, payload, timeout=None):
        self.payloads.append(payload)
        return FakeLLMResp(self.responses.pop(0))

    def release_stream(self, resp, reusable=True):
        self.releases.append(reusable)


class StreamingVADTests(unittest.TestCase):
    def test_endpoint_silence_and_vad_latency(self):
        vad = m.StreamingVAD(None, threshold=35.0, silence_ms=480, min_speech_ms=240,
                             noise_margin=18.0, preroll_ms=100)
        for _ in range(10):
            self.assertIsNone(vad.feed(make_frame(10)))
        for _ in range(12):
            self.assertIsNone(vad.feed(make_frame(1000)))
        self.assertTrue(vad.in_speech)
        utt = None
        for i in range(23):
            self.assertIsNone(vad.feed(make_frame(10)))
        self.assertIsNone(utt)
        utt = vad.feed(make_frame(10))
        self.assertIsNotNone(utt)
        self.assertEqual(vad.silence_frames, 24)
        self.assertTrue(utt.duration > 0.5)
        self.assertTrue(utt.vad_latency_s >= 0.0)

    def test_short_noise_is_rejected(self):
        vad = m.StreamingVAD(None, threshold=35.0, silence_ms=300, min_speech_ms=240,
                             noise_margin=18.0, preroll_ms=40)
        for _ in range(4):
            vad.feed(make_frame(1000))  # 80ms < 240ms
        for _ in range(20):
            res = vad.feed(make_frame(10))
        self.assertIsNone(res)
        self.assertFalse(vad.in_speech)

    def test_noise_floor_raises_threshold(self):
        vad = m.StreamingVAD(None, threshold=35.0, noise_margin=18.0)
        for _ in range(120):
            self.assertIsNone(vad.feed(make_frame(30)))
        self.assertGreater(vad.threshold_now(), 50.0)
        self.assertIsNone(vad.feed(make_frame(50)))
        self.assertFalse(vad.in_speech)


class StreamingSpeakerTests(unittest.TestCase):
    def make_assistant(self):
        calls = []

        class A:
            playback_epoch = 0
            active_trace = None

            def is_playback_cancelled(self, epoch=None):
                return epoch is not None and epoch != self.playback_epoch

            def speak_stream_chunk(self, text):
                calls.append(text)
                return True

            def _trace_mark(self, stage):
                pass

        return A(), calls

    def test_first_chunk_is_shorter_and_sentence_boundary(self):
        a, calls = self.make_assistant()
        sp = m.StreamingSpeaker(a, max_chars=36, first_chunk_chars=12)
        sp.feed("一二三四五六七八九十十一十二十三十四")
        self.assertEqual(calls, ["一二三四五六七八九十十一"])
        sp.feed("。第二句话！")
        self.assertEqual(calls[1], "十二十三十四。")
        self.assertEqual(calls[2], "第二句话！")
        sp.flush()
        self.assertEqual(len(calls), 3)

    def test_cancel_stops_flush_and_future_chunks(self):
        a, calls = self.make_assistant()
        sp = m.StreamingSpeaker(a, max_chars=36, first_chunk_chars=8)
        orig = a.speak_stream_chunk

        def cancel_after(text):
            orig(text)
            a.playback_epoch += 1
            return True

        a.speak_stream_chunk = cancel_after
        sp.feed("第一段内容比较长需要先切出来，后面还有第二段内容。")
        self.assertEqual(len(calls), 1)
        sp.flush()
        self.assertEqual(len(calls), 1)
        self.assertEqual(sp.buf, "")


class BargeInTests(unittest.TestCase):
    def test_wait_playback_breaks_immediately_on_barge(self):
        a = object.__new__(m.HybridAssistant)
        a.playback_epoch = 0
        a.stop_event = threading.Event()
        a.active_trace = None
        a.pending_barge_utterance = None
        a.cloud_watch_awaken = "new-awaken"
        a.cloud_suppressed = False
        a.suppress_until = 0.0
        a.barge_in_poll = False
        a.audio_q = queue.Queue()
        a.drain_audio = lambda: None
        a._trace_mark = lambda stage: None
        a.cancel_playback = lambda reason="barge-in": (
            setattr(a, "playback_epoch", a.playback_epoch + 1),
            setattr(a, "suppress_until", 0.0),
            setattr(a, "reply_cancelled", True),
        )
        a.stop_current_playback = lambda reason="barge-in": (
            a.cancel_playback(reason),
            setattr(a, "cloud_suppressed", True),
        )
        a.poll_cloud_asr = lambda: (
            setattr(a, "pending_barge_utterance", m.Utterance(b"", "关闭空调", "关闭空调", 0.0, source="cloud_asr")),
            a.stop_current_playback("barge-in"),
        )
        t0 = time.monotonic()
        ok = m.HybridAssistant.wait_playback(a, 5.0, 0)
        self.assertFalse(ok)
        self.assertLess(time.monotonic() - t0, 0.5)
        self.assertIsNotNone(a.pending_barge_utterance)
        self.assertTrue(a.cloud_suppressed)

    def test_stop_intent_restores_volume_without_speaking(self):
        f = FakeAssistant()
        a = f.a
        a.current_followup = True
        a.cloud_suppressed = True
        a.cloud_asr_muted = True
        a.awaiting_cloud_until = time.time() + 10
        stopped = []
        restored = []
        a.stop_current_playback = lambda reason="barge-in": stopped.append(reason)
        a.force_volume_restore = lambda: restored.append(True)
        utt = m.Utterance(b"", "停一下", "停一下", 0.0, source="cloud_asr")
        a.handle_utterance(utt)
        self.assertEqual(stopped, ["user-stop"])
        self.assertEqual(restored, [True])
        self.assertEqual(a.awaiting_cloud_until, 0.0)
        self.assertEqual(a.ha_direct_calls, [])
        self.assertFalse(any("[ha-tts]" in c for c in f.calls))

    def test_cloud_poll_detects_barge_in_and_queues_utterance(self):
        f = FakeAssistant(instr("new-awaken", "关闭空调", "d2"))
        a = f.a
        a.barge_in_poll = True
        a.active_reply_awaken = "old-awaken"
        a.cloud_watch_awaken = "old-awaken"
        a.cloud_asr_muted_awaken = "old-awaken"
        stopped = []
        a.stop_current_playback = lambda reason="barge-in": stopped.append(reason)
        a.poll_cloud_asr()
        self.assertEqual(stopped, ["barge-in"])
        self.assertIsNotNone(a.pending_barge_utterance)
        self.assertEqual(a.pending_barge_utterance.text, "关闭空调")
        self.assertEqual(a.ha_direct_calls, [])  # handled later by main loop

    def test_process_pending_barge_clears_and_handles(self):
        f = FakeAssistant()
        a = f.a
        a.pending_barge_utterance = m.Utterance(b"", "停一下", "停一下", 0.0, source="cloud_asr")
        handled = []
        a.handle_utterance = lambda utt, allow_defer=True: handled.append(utt.text)
        self.assertTrue(a.process_pending_barge())
        self.assertEqual(handled, ["停一下"])
        self.assertIsNone(a.pending_barge_utterance)
        self.assertFalse(a.process_pending_barge())


class FollowupAndLLMTests(unittest.TestCase):
    def test_followup_routing_uses_context_window(self):
        f = FakeAssistant()
        a = f.a
        a.history = [{"role": "user", "content": "介绍一下 Python"},
                     {"role": "assistant", "content": "Python 是一门语言。"}]
        a.conversation_until = time.time() + 30
        self.assertEqual(a.analyze_command("它适合开发什么", False, True)[0], "please")
        self.assertEqual(a.analyze_command("那它和C#相比呢", False, True)[0], "please")
        self.assertEqual(a.analyze_command("今天天气怎么样", False, True)[0], "cloud_query")
        a.conversation_until = time.time() - 1
        self.assertEqual(a.analyze_command("它适合开发什么", False, True)[0], "cloud_query")

    def test_needs_web_tools_routing(self):
        f = FakeAssistant()
        a = f.a
        a.cfg["web"] = {"enabled": True, "auto_route": True}
        self.assertTrue(a.needs_web_tools("今天北京天气怎么样"))
        self.assertTrue(a.needs_web_tools("帮我搜索最新的版本"))
        self.assertTrue(a.needs_web_tools("看看 https://example.com"))
        self.assertFalse(a.needs_web_tools("介绍一下 Python 是什么"))
        self.assertFalse(a.needs_web_tools("解释一下快速排序"))
        a.cfg["web"]["auto_route"] = False
        self.assertTrue(a.needs_web_tools("介绍一下 Python 是什么"))

    def test_remember_turn_trims_history(self):
        f = FakeAssistant()
        a = f.a
        a.cfg["llm"] = {"max_history_turns": 2}
        a._save_state = lambda: None
        for i in range(4):
            a._remember_turn(f"问{i}", f"答{i}")
        self.assertEqual(len(a.history), 4)
        self.assertEqual(a.history[0]["content"], "问2")
        self.assertEqual(a.history[-1]["content"], "答3")

    def test_streaming_llm_chunks_stage_and_history(self):
        f = FakeAssistant()
        a = f.a
        a.cfg.update({
            "llm": {"stream": True, "max_history_turns": 12, "stream_chunk_chars": 36,
                    "stream_first_chunk_chars": 12, "timeout": 5},
            "web": {"enabled": True, "auto_route": True, "max_tool_rounds": 2},
        })
        a.playback_epoch = 0
        a.stop_event = threading.Event()
        a.reply_cancelled = False
        a.conversation_until = 0.0
        a.followup_window_s = 45.0
        a.active_trace = LatencyTracker({"enabled": False}).start("vosk", "介绍一下 Python")
        fake_client = FakeLLMClient([sse_lines("Python", " 是", "一门", "语言。", "它", "适合", "开发", "什么？")])
        a.llm_client = fake_client
        spoken = []

        def fake_speak_chunk(text):
            spoken.append(text)
            a._trace_mark("tts_started")
            a._trace_mark("first_audio_ready")
            a._trace_mark("playback_started")
            a._trace_mark("playback_finished")
            return True

        a.speak_stream_chunk = fake_speak_chunk
        a.render_system_prompt = lambda: "system"
        reply = a.answer_llm_stream("介绍一下 Python")
        self.assertIn("Python", reply)
        self.assertEqual(spoken[0], "Python 是一门语言。")
        self.assertTrue(spoken[-1].endswith("什么？"))
        self.assertEqual(len(a.history), 2)
        self.assertGreater(a.conversation_until, time.time())
        tool_names = [t["function"]["name"] for t in fake_client.payloads[0]["tools"]]
        self.assertNotIn("web_search", tool_names)  # knowledge question skips web tools
        self.assertEqual(fake_client.releases, [True])

    def test_stream_failure_after_partial_does_not_crash(self):
        class BrokenResp(FakeLLMResp):
            def __iter__(self):
                yield ('data: ' + json.dumps({"choices": [{"delta": {"content": "第一句。"}}]},
                                             ensure_ascii=False) + "\n").encode("utf-8")
                raise ConnectionResetError("network dropped")

        class BrokenClient(FakeLLMClient):
            def post_stream(self, payload, timeout=None):
                self.payloads.append(payload)
                return BrokenResp([])

        f = FakeAssistant()
        a = f.a
        a.cfg.update({"llm": {"stream": True}, "web": {"enabled": False}})
        a.playback_epoch = 0
        a.stop_event = threading.Event()
        a.reply_cancelled = False
        a.history = []
        a.conversation_until = 0.0
        a.followup_window_s = 45.0
        a._save_state = lambda: None
        a.active_trace = None
        client = BrokenClient([])
        a.llm_client = client
        spoken = []
        a.speak_stream_chunk = lambda text: (spoken.append(text) or True)
        a.render_system_prompt = lambda: "system"
        out = a.answer_llm_stream("你好")
        self.assertEqual(out, "第一句。")
        self.assertEqual(spoken, ["第一句。"])
        self.assertEqual(client.releases, [False])

    def test_streaming_llm_cancel_returns_empty_without_history(self):
        f = FakeAssistant()
        a = f.a
        a.cfg.update({"llm": {"stream": True}, "web": {"enabled": False}})
        a.playback_epoch = 0
        a.stop_event = threading.Event()
        a.reply_cancelled = False
        a.active_trace = None
        fake_client = FakeLLMClient([sse_lines("第一句。", "第二句。", "第三句。")])
        a.llm_client = fake_client
        spoken = []

        def cancel_speak(text):
            spoken.append(text)
            a.playback_epoch += 1
            return False

        a.speak_stream_chunk = cancel_speak
        a.render_system_prompt = lambda: "system"
        out = a.answer_llm_stream("你好")
        self.assertEqual(out, "")
        self.assertTrue(a.reply_cancelled)
        self.assertEqual(len(a.history), 0)
        self.assertEqual(fake_client.releases, [False])


class AudioTests(unittest.TestCase):
    def test_audio_preprocess_disabled_and_enabled(self):
        arr = [0, 100, 200] * 32
        import array
        a = array.array("h", arr)
        pre = m.AudioPreprocessor({"enabled": False})
        out = pre.process_interleaved(a, 32)
        self.assertEqual(list(out), [150] * 32)
        pre2 = m.AudioPreprocessor({"enabled": True, "vosk_gain": 6.0})
        out2 = pre2.process_interleaved(a, 32)
        self.assertEqual(len(out2), 32)
        self.assertTrue(all(-32768 <= v <= 32767 for v in out2))

    def test_audio_stream_decodes_mono_and_drops_when_queue_full(self):
        import array
        mono = array.array("h")
        for _ in range(640):
            mono.extend((0, 100, 200))
        raw = mono.tobytes()

        class FakeConn:
            def __init__(self, chunks):
                self.chunks = list(chunks)

            def settimeout(self, t):
                pass

            def recv(self, n):
                return self.chunks.pop(0) if self.chunks else b""

            def close(self):
                pass

        q = queue.Queue(maxsize=1)
        stop = threading.Event()
        stream = m.AudioStream(FakeConn([raw]), q, stop, preprocess=None)
        stream.start()
        stream.join(timeout=2.0)
        self.assertFalse(stream.is_alive())
        self.assertEqual(stream.dropped_frames, 1)  # 2 frames, queue holds 1
        fr = q.get_nowait()
        self.assertEqual(len(fr), 640)
        vals = struct.unpack("<320h", fr)
        self.assertEqual(set(vals), {150})


if __name__ == "__main__":
    unittest.main()
