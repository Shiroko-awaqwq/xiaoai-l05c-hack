"""Regression tests for the hybrid assistant cloud-ASR state machine.

Run from repo-public:
    python -m unittest discover -s tests -v
"""
import collections
import json
import re
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import l05c_hybrid_assistant as m


def instr(awaken, text, dialog="d", answer=True, final=True):
    lines = [f"{{awaken,time:{awaken}}}"]
    lines.append(json.dumps({
        "header": {"name": "RecognizeResult", "namespace": "SpeechRecognizer", "dialog_id": dialog},
        "payload": {"is_final": final, "results": [{"text": text}]},
    }, ensure_ascii=False))
    if answer:
        lines.append(json.dumps({
            "header": {"name": "StartAnswer", "namespace": "Dialog", "dialog_id": dialog},
            "payload": {"query": text, "text": "cloud answer"},
        }, ensure_ascii=False))
    return "\n".join(lines) + "\n"


class FakeAssistant:
    """Build a HybridAssistant without touching the speaker or network."""

    def __init__(self, raw=""):
        self.calls = []
        m.log = self.calls.append
        a = object.__new__(m.HybridAssistant)
        a.ha_control_cfg = {"enabled": True, "entity_aliases": {"空调": "climate.test_ac"}}
        a.cfg = {"ha_control": a.ha_control_cfg, "interrupt": {"wait_after_exit_s": 0}}
        a.ha_control_enabled = True
        a.ha_trigger_patterns = m.HA_DEFAULT_TRIGGER_PATTERNS
        a.ha_trigger_re = re.compile("|".join(f"(?:{p})" for p in a.ha_trigger_patterns), re.I)
        a.agent_re = re.compile("|".join(f"(?:{p})" for p in m.AGENT_DEFAULT_PATTERNS), re.I)
        a.wake_words = [m.normalize_match("小爱同学")]
        a.console = object()
        a.cloud_asr_poll_s = 0.5
        a.cloud_asr_idle_poll_s = 3.0
        a.cloud_asr_last_poll = 0.0
        a.vad = None
        a.last_vad_activity = 0.0
        a.cloud_suppressed = False
        a.suppress_until = 0.0
        a.cloud_asr_primary = True
        a.cloud_asr_primary_timeout_s = 6.0
        a.cloud_asr_baseline = True
        a.cloud_asr_resync = False
        a.cloud_asr_resync_awaken = ""
        a.cloud_watch_awaken = "old-awaken"
        a.cloud_watch_activity = time.time() - 30
        a.cloud_watch_last_text = ""
        a.cloud_watch_has_final = False
        a.cloud_watch_answered = True
        a.cloud_watch_started_mono = 0.0
        a.cloud_listen_timeout_s = 10.0
        a.latency = None
        a.active_trace = None
        a.current_request_id = ""
        a.playback_epoch = 0
        a.pending_barge_utterance = None
        a.barge_in_poll = False
        a.reply_cancelled = False
        a.active_reply_awaken = ""
        a.conversation_until = 0.0
        a.followup_window_s = 45.0
        a.history = []
        a.args = type("Args", (), {"no_speak": False})()
        a.cloud_asr_muted = False
        a.cloud_asr_muted_awaken = "old-awaken"
        a.cloud_asr_muted_at = 0.0
        a.cloud_asr_mute_timeout_s = 8.0
        a.volume_restore_pending = False
        a.volume_retry_at = 0.0
        a.last_local_fallback = ("", 0.0)
        a.cloud_asr_seen = set()
        a.last_cloud_state = None
        a.last_cloud_diag = 0.0
        a.awaiting_cloud_until = 0.0
        a.cloud_failure_handled = False
        a.recent_vosk_triggers = collections.deque(maxlen=20)
        a.pending_cloud_utterance = None
        a.last_cloud_asr_handled_ts = 0.0
        a.current_followup = False
        a.ai_mode = False
        a.followup_until = 0.0
        a.target_volume = 5
        a.volume_ops = []
        a.ha_direct_calls = []
        a.raw = raw

        def fake_set_volume(n, quiet=False):
            a.volume_ops.append(n)
            return True

        a.set_volume = fake_set_volume
        a.request_local_exit = lambda: None
        a._snapshot_instruction_log = lambda: a.raw
        a.handle_ha_direct_query = lambda q: (a.ha_direct_calls.append(q) or "好的，已处理。")

        def fake_speak(text, wait=True):
            if a.cloud_suppressed:
                a.restore_volume_after_interrupt()
            elif a.cloud_asr_muted:
                a.restore_asr_mute()
            self.calls.append("[ha-tts] " + text)

        a.speak_reply = fake_speak
        a.force_volume_restore = lambda: (a.restore_asr_mute(), self.calls.append("[force-volume]"))
        a._save_state = lambda: None
        self.a = a


class CloudAsrStateTests(unittest.TestCase):
    def test_resync_keeps_new_dialog_after_interrupt(self):
        f = FakeAssistant()
        a = f.a
        a.cloud_asr_resync = True
        a.cloud_asr_resync_awaken = "2026-12-23T23:43:56.608"
        a.cloud_watch_awaken = "2026-12-23T23:43:56.608"
        a.cloud_asr_muted_awaken = "2026-12-23T23:43:56.608"
        a.raw = instr("new-awaken", "关闭空调", "d2")
        a.poll_cloud_asr()
        self.assertEqual(a.ha_direct_calls, ["关闭空调"])
        self.assertEqual(a.volume_ops[-1], 5)
        self.assertFalse(a.cloud_asr_muted)
        self.assertFalse(a.cloud_suppressed)

    def test_natural_phrasing_hijacks_local_ha(self):
        f = FakeAssistant(instr("new-awaken", "把空调关掉", "d3"))
        f.a.poll_cloud_asr()
        self.assertEqual(f.a.ha_direct_calls, ["把空调关掉"])

    def test_wake_word_stripped_in_cloud_followup(self):
        f = FakeAssistant(instr("new-awaken", "小爱同学请你查询空调现在多少度", "d4"))
        f.a.poll_cloud_asr()
        self.assertEqual(f.a.ha_direct_calls, ["查询空调现在多少度"])

    def test_unmute_watchdog_when_cloud_answered_without_final(self):
        f = FakeAssistant(instr("new-awaken", "", "d5", answer=True, final=False))
        a = f.a
        a.cloud_asr_muted = True
        a.cloud_asr_muted_awaken = "new-awaken"
        a.cloud_asr_muted_at = time.time() - 10.0
        a.poll_cloud_asr()
        self.assertFalse(a.cloud_asr_muted)
        self.assertEqual(a.volume_ops[-1], 5)
        self.assertTrue(any("unmute watchdog" in c for c in f.calls))

    def test_local_fallback_dedupes_late_cloud_final(self):
        f = FakeAssistant()
        a = f.a
        a.pending_cloud_utterance = {
            "text": "请你查询空调现在多少度", "kind": "please",
            "rem": "请你查询空调现在多少度", "ts": time.time() - 10.0,
            "trigger_kind": "please",
        }
        a.check_pending_cloud_utterance()
        self.assertEqual(a.ha_direct_calls, ["查询空调现在多少度"])
        a.cloud_asr_last_poll = 0.0
        a.cloud_watch_awaken = "old-awaken"
        a.cloud_asr_muted_awaken = "old-awaken"
        a.cloud_asr_muted = False
        a.cloud_suppressed = False
        a.raw = instr("new-awaken", "请你查询空调现在多少度", "d6")
        a.poll_cloud_asr()
        self.assertEqual(len(a.ha_direct_calls), 1)
        self.assertTrue(any("skip late cloud final" in c for c in f.calls))

    def test_poll_errors_are_isolated(self):
        f = FakeAssistant()
        a = f.a

        def boom():
            raise RuntimeError("boom")

        a.poll_cloud_logs = lambda: None
        a.poll_cloud_asr = boom
        a.check_pending_cloud_utterance = lambda: None
        a.poll_agent_task = lambda: None
        a.poll_background()
        self.assertTrue(any("[force-volume]" in c for c in f.calls))
        self.assertTrue(any("[poll] cloud-asr error: boom" in c for c in f.calls))

    def test_volume_restore_reconnects_and_retries(self):
        f = FakeAssistant()
        a = f.a
        a.cloud_asr_muted = True
        a.cloud_asr_muted_at = time.time()
        a.reconnects = 0
        a.reconnect_console = lambda: setattr(a, "reconnects", a.reconnects + 1)
        state = {"n": 0}

        def flaky_set(n, quiet=False):
            state["n"] += 1
            a.volume_ops.append(n)
            return state["n"] >= 2

        a.set_volume = flaky_set
        a.restore_asr_mute()
        self.assertEqual(a.reconnects, 1)
        self.assertEqual(a.volume_ops[-1], 5)
        self.assertFalse(a.cloud_asr_muted)


if __name__ == "__main__":
    unittest.main()
