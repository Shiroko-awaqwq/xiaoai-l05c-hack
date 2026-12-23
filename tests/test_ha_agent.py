import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import l05c_hybrid_assistant as m
from test_hybrid_state_machine import FakeAssistant


class HAAdapter:
    def __init__(self, states, result=None):
        self.states = states
        self.result = result if result is not None else []
        self.posts = []
        self.gets = 0

    def states_fn(self, force=False):
        self.gets += 1
        return list(self.states)

    def api(self, method, path, payload=None, timeout=None):
        self.posts.append((method, path, payload))
        return self.result


class HAVerificationTests(unittest.TestCase):
    def make_light(self):
        f = FakeAssistant()
        a = f.a
        a.ha_control_cfg = {
            "enabled": True,
            "entity_aliases": {"空调": "climate.test_ac"},
            "verify_timeout_s": 0.05,
        }
        a.cfg["ha_control"] = a.ha_control_cfg
        a.cfg["interrupt"] = {"wait_after_exit_s": 0}
        states = [{"entity_id": "light.living_room", "state": "off",
                   "attributes": {"friendly_name": "客厅灯"}}]
        adapter = HAAdapter(states, result=[{"entity_id": "light.living_room", "state": "on",
                                             "attributes": {"friendly_name": "客厅灯"}}])
        adapter.states = states
        a._ha_states = adapter.states_fn
        a._ha_api_request = adapter.api
        a._ha_states_cache = None
        a._ha_states_ts = 0.0
        return a, adapter, states

    def test_call_verified_from_service_result_is_executed(self):
        a, adapter, states = self.make_light()
        out = a.ha_call_service("light", "turn_on", "客厅灯")
        self.assertTrue(out.startswith("已执行 "), out)
        self.assertEqual(adapter.gets, 1)  # only initial resolution; response satisfied check

    def test_call_unverified_is_submitted_not_executed(self):
        a, adapter, states = self.make_light()
        adapter.result = []  # HA accepted POST but no state returned
        out = a.ha_call_service("light", "turn_on", "客厅灯")
        self.assertTrue(out.startswith("已提交 "), out)
        self.assertIn("未确认", out)
        self.assertGreaterEqual(adapter.gets, 2)  # initial + verify poll

    def test_safe_domain_and_service_restrictions_preserved(self):
        a, adapter, states = self.make_light()
        out = a.ha_call_service("lock", "unlock", "lock.front_door")
        self.assertIn("不允许控制 lock", out)
        self.assertEqual(adapter.posts, [])
        out2 = a.ha_call_service("light", "set_rgb", "客厅灯", {"rgb_color": [1, 2, 3]})
        self.assertIn("不允许执行 light.set_rgb", out2)

    def test_direct_ac_control_requires_verification(self):
        f = FakeAssistant()
        a = f.a
        a.ha_control_cfg = {
            "enabled": True,
            "entity_aliases": {"空调": "climate.test_ac"},
            "verify_timeout_s": 0.05,
        }
        a.cfg["ha_control"] = a.ha_control_cfg
        state = {"entity_id": "climate.test_ac", "state": "cool",
                 "attributes": {"friendly_name": "空调", "temperature": 25,
                                "min_temp": 16, "max_temp": 30}}
        adapter = HAAdapter([state], result=[])
        a._ha_states = adapter.states_fn
        a._ha_api_request = adapter.api
        a._ha_states_cache = None
        a._ha_states_ts = 0.0
        a.handle_ha_direct_query = m.HybridAssistant.handle_ha_direct_query.__get__(a, m.HybridAssistant)
        new_state = dict(state, state="off")
        adapter.result = [new_state]
        adapter.states = [new_state]
        out = a.handle_ha_direct_query("关闭空调")
        self.assertEqual(out, "好的，空调已关闭。")
        # Now HA accepts but never reflects state change
        adapter.states = [state]
        adapter.result = []
        out2 = a.handle_ha_direct_query("关闭空调")
        self.assertNotEqual(out2, "好的，空调已关闭。")
        self.assertTrue(out2.startswith("已提交 "), out2)


class AgentIsolationTests(unittest.TestCase):
    def make_agent(self):
        f = FakeAssistant()
        a = f.a
        a.pending_agent = None
        a.history = []
        a.conversation_until = 0.0
        a.followup_window_s = 45.0
        a._save_state = lambda: None
        spoken = []
        a.speak_reply = lambda text, wait=True: spoken.append(("reply", text))
        a.speak_text_chunked = lambda text, max_chars=36: spoken.append(("chunk", text))
        return a, spoken

    def test_old_or_other_marker_is_ignored(self):
        a, spoken = self.make_agent()
        p = {"task": "介绍 Python", "task_id": "abc12345",
             "marker": "【来自小爱音箱的语音任务】[任务 abc12345]",
             "seen_user": False, "seen_at": 0.0, "all_texts": [], "reply": "",
             "done": False, "marker_seen_count": 0}
        a._process_agent_record(p, {"type": "user", "message": {"content": "【来自小爱音箱的语音任务】[任务 old]"}})
        self.assertFalse(p["seen_user"])
        a._process_agent_record(p, {"type": "assistant", "message": {
            "content": [{"type": "text", "text": "旧任务回复"}], "stop_reason": "end_turn"}})
        self.assertFalse(p["done"])
        self.assertEqual(p["reply"], "")
        a._process_agent_record(p, {"type": "user", "message": {"content": p["marker"] + "任务正文"}})
        self.assertTrue(p["seen_user"])
        a._process_agent_record(p, {"type": "assistant", "message": {
            "content": [{"type": "text", "text": "新任务回复"}], "stop_reason": "end_turn"}})
        self.assertTrue(p["done"])
        self.assertEqual(p["reply"], "新任务回复")

    def test_poll_task_completes_reply_and_records_history(self):
        a, spoken = self.make_agent()
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "t.jsonl"
            marker = "【来自小爱音箱的语音任务】[任务 deadbeef]"
            lines = [
                json.dumps({"type": "user", "message": {"content": marker + "帮我查天气"}}, ensure_ascii=False),
                json.dumps({"type": "assistant", "message": {
                    "content": [{"type": "text", "text": "明天晴。"}], "stop_reason": "end_turn"}},
                    ensure_ascii=False),
            ]
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            a.pending_agent = {
                "task": "帮我查天气", "task_id": "deadbeef", "session_id": "s1",
                "transcript": str(path), "offset": 0, "buffer": b"",
                "sent_at": time.time(), "seen_user": False, "seen_at": 0.0,
                "all_texts": [], "reply": "", "done": False,
                "marker": marker, "marker_seen_count": 0,
            }
            a.cfg["agent"] = {"timeout_s": 60}
            a.poll_agent_task()
        self.assertIsNone(a.pending_agent)
        self.assertEqual(spoken, [("chunk", "明天晴。")])
        self.assertEqual(a.history[-1]["content"], "明天晴。")
        self.assertGreater(a.conversation_until, time.time())

    def test_timeout_clears_pending_and_does_not_take_late_reply(self):
        a, spoken = self.make_agent()
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "t.jsonl"
            path.write_text("", encoding="utf-8")
            a.pending_agent = {
                "task": "慢任务", "task_id": "old", "session_id": "s1",
                "transcript": str(path), "offset": 0, "buffer": b"",
                "sent_at": time.time() - 100, "seen_user": False, "seen_at": 0.0,
                "all_texts": [], "reply": "", "done": False,
                "marker": "【来自小爱音箱的语音任务】[任务 old]", "marker_seen_count": 0,
            }
            a.cfg["agent"] = {"timeout_s": 1, "timeout_reply": "任务超时了"}
            a.poll_agent_task()
            self.assertIsNone(a.pending_agent)
            self.assertEqual(spoken, [("reply", "任务超时了")])
            # A late record with no active task must not trigger any speech
            a.poll_agent_task()
            self.assertEqual(len(spoken), 1)


if __name__ == "__main__":
    unittest.main()
