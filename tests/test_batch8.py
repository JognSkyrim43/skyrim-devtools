"""Batch 8 friction fixes (round H): attend_lecture recognises the lecture by form ID / quest, college_admission asks by
the topic chain and waits out a spoken line, wait_until_hour no-ops inside the window, vn_next / osv_story finish,
ostim_end_thread reports an open VN panel."""
import asyncio
import json
import unittest
from unittest.mock import patch

from skyrim_devtools.use import admission, lecture
from skyrim_devtools.use.manager import GameError
from skyrim_devtools.use.server import hour_window_offset
from test_batch2 import Base


class LectureDetection(unittest.TestCase):
    NULL_ID = {"formID": "0009152B", "editorID": None, "questEditorID": "MG01", "playing": True}

    def test_null_editor_id_scene_is_known_by_form_id_and_quest(self):
        self.assertTrue(lecture.is_lecture_info(self.NULL_ID))
        self.assertTrue(lecture.is_lecture_info({"formID": "000206C5", "editorID": None}))
        self.assertTrue(lecture.is_lecture_info({"formID": "00099999", "editorID": None, "questEditorID": "MG01"}))
        self.assertFalse(lecture.is_lecture_info({"formID": "00099999", "editorID": None, "questEditorID": "MGRArniel"}))
        self.assertFalse(lecture.is_lecture_info({"formID": "0002002F", "editorID": None, "questEditorID": "MG01"}))
        self.assertEqual(lecture.scene_name(self.NULL_ID), "MG01WardScene")

    def test_wait_for_scene_end_does_not_wait_on_it(self):
        async def scenario():
            async def fake_infos(native, tolfdir):
                return [self.NULL_ID]
            with patch.object(lecture, "scene_infos", fake_infos):
                done = await lecture.wait_for_scene_end(None, None, "0001C1A1", "any", 300, poll_s=0)
            self.assertTrue(done["ended"])
            self.assertEqual(done["lectureScene"], "MG01WardScene")
        asyncio.run(scenario())

    def test_wait_for_lecture_finds_it(self):
        async def scenario():
            async def fake_infos(native, tolfdir):
                return [{"formID": "000206C5", "editorID": None, "playing": True}]

            async def fake_stage(native, quest):
                return 50
            with patch.object(lecture, "scene_infos", fake_infos), patch.object(lecture, "quest_stage", fake_stage):
                found = await lecture.wait_for_lecture(None, "0001C1A1", 5, poll_s=0)
            self.assertTrue(found["found"])
            self.assertEqual(found["phase"], "classroom")
            self.assertEqual(found["stage"], 50)

            async def none(native, tolfdir):
                return []

            async def instant(_):
                return None
            with patch.object(lecture, "scene_infos", none), patch.object(lecture, "quest_stage", fake_stage), \
                    patch("asyncio.sleep", instant):
                late = await lecture.wait_for_lecture(None, "0001C1A1", 0, poll_s=0)
            self.assertFalse(late["found"])
        asyncio.run(scenario())


class AttendLectureFlow(Base):
    async def test_console_spell_when_the_conversation_will_not_open(self):
        from skyrim_devtools.use import flows
        self.methods("Quest.get", "Dialogue.state", "Player.spells", "Console.execute", "Dialogue.close", "Player.state")
        self.socket.results.update({
            "Quest.get": {"stage": 50}, "Dialogue.state": {"open": False}, "Dialogue.close": {},
            "Player.state": {"pos": [0, 0, 0], "cell": {"name": "Hall of the Elements"}},
            "Player.spells": [{"spells": []}, {"spells": []}, {"spells": [{"name": "Lesser Ward"}]}],
            "Console.execute": {}})

        async def refuse(*a, **k):
            return {"opened": False, "reason": "activation-rejected"}

        async def stand(*a, **k):
            raise GameError("stop here")
        with patch.object(flows, "open_dialogue", refuse), patch.object(lecture, "scene_infos", lambda *a: asyncio.sleep(0, [])):
            reply = await self.tool("attend_lecture", scene_wait_s=0, lecture_wait_s=0, timeout_s=15)
        added = [p for p in self.called("Console.execute") if "addspell 00013018" in p.get("command", "")]
        self.assertEqual(len(added), 1)
        self.assertNotEqual(reply.get("reason"), "conversation-did-not-open")


class Hours(unittest.TestCase):
    def test_window(self):
        self.assertAlmostEqual(hour_window_offset(21.4, 20.2, 4), 1.2)
        self.assertIsNone(hour_window_offset(10, 20.2, 4))
        self.assertIsNone(hour_window_offset(1, 20, 4))     # 5 h past
        self.assertEqual(hour_window_offset(20.2, 20.2, 4), 0)
        self.assertAlmostEqual(hour_window_offset(0.5, 23, 4), 1.5)  # across midnight


class WaitUntilHour(Base):
    async def test_already_in_window_returns_at_once(self):
        self.methods("Game.time")
        self.socket.results["Game.time"] = {"hour": 21.4, "daysPassed": 5.9, "day": 6}
        reply = await self.tool("wait_until_hour", hour=20.2)
        self.assertTrue(reply["alreadyInWindow"])
        self.assertEqual(reply["advancedHours"], 0)
        self.assertEqual(self.called("Sleep.confirm"), [])


class Admission(unittest.TestCase):
    def test_test_from_text(self):
        self.assertEqual(admission.test_from_text("The standard spell for this test is the Firebolt.")[1][0], "Firebolt")
        self.assertEqual(admission.test_from_text("Show me Magelight")[0], 20)
        self.assertIsNone(admission.test_from_text("Welcome, what do you want?"))

    def test_chain_follows_text_and_never_complains(self):
        t1 = ["Why would I want to complain about the College?", "What is this place?", "Goodbye."]
        self.assertEqual(admission.pick_chain(t1, set()), 1)
        t2 = ["Why would I want to complain about the College?", "May I enter the College?", "Goodbye."]
        self.assertEqual(admission.pick_chain(t2, {"what is this place?"}), 1)
        self.assertIsNone(admission.pick_chain(t2, {"may i enter the college?"}))
        t3 = ["I want to unravel the mysteries of magic.", "I'll take your test."]
        self.assertEqual(admission.pick_chain(t3, set()), 0)
        self.assertEqual(admission.pick_chain(t3, {t3[0].casefold()}), 1)

    def test_fallback_pick_skips_complain(self):
        import re
        self.assertEqual(admission.pick_topic(["Why would I want to complain about the College?", "Hm"], re.compile("college", re.I)), 1)


class SafeSelect(unittest.IsolatedAsyncioTestCase):
    async def test_busy_waits_then_retries(self):
        calls = []

        async def native(method, **args):
            calls.append((method, args))
            if method == "Dialogue.select":
                if sum(1 for m, _ in calls if m == "Dialogue.select") < 2:
                    error = GameError("A line is still being spoken")
                    error.rpc_code = -32009
                    raise error
                return {"text": "ok", "cursor": 3}
            if method == "Dialogue.state":
                return {"open": True, "cursor": 2}
            return {}
        steps = []
        real = asyncio.sleep
        with patch("asyncio.sleep", lambda d: real(0)):
            picked = await admission.safe_select(native, {"index": 1}, steps)
        self.assertEqual(picked["text"], "ok")
        self.assertIn("Dialogue.waitIdle", [m for m, _ in calls])

    async def test_closed_menu_is_a_clear_error(self):
        async def native(method, **args):
            if method == "Dialogue.select":
                error = GameError("busy")
                error.rpc_code = -32009
                raise error
            return {"open": False}
        with self.assertRaisesRegex(GameError, "closed"):
            await admission.safe_select(native, {"index": 0}, [])


class VnFinish(Base):
    async def test_vn_next_finish_picks_past_the_last_line(self):
        self.methods("VN.overlay", "UI.listMenus", "Actor.releaseHolds")
        state = {"open": True, "speaker": "A", "line": "the end", "end": True,
                 "choices": [{"text": "Replay"}]}
        closed = {"open": False}
        self.socket.results["VN.overlay"] = [state, {"ok": True}, closed]
        reply = await self.tool("vn_next", finish=True)
        self.assertTrue(reply["finished"], reply)
        actions = [p.get("action") for p in self.called("VN.overlay")]
        self.assertEqual(actions[:2], ["read", "forward"])    # only Replay: one more Next, nothing replayed

    async def test_end_thread_reports_an_open_panel(self):
        self.methods("VN.overlay", "UI.listMenus", "UI.closeMenu", "Input.key")
        self.socket.results["VN.overlay"] = {"open": True}
        self.socket.results["UI.listMenus"] = [[]]
        with patch("skyrim_devtools.use.spellcast.ensure_foreground", lambda *a, **k: asyncio.sleep(0, {"foreground": True, "headless": True})):
            reply = await self.tool("ostim_end_thread", timeout_s=2)
        self.assertFalse(reply["ok"])
        self.assertTrue(reply["vnPanelStillOpen"])


if __name__ == "__main__":
    unittest.main()
