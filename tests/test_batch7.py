"""Batch 7 friction fixes (round G2): attend_lecture never waits for the lecture scene, vn_next uses vn_advance's
mechanism, dialogue_select verifies the expected topic, close=true / menuLeftOpen, college_admission, window
screenshot while the VN panel is open, journal_read settle."""
import asyncio
import json
import unittest
from unittest.mock import patch

from skyrim_devtools.use import admission, lecture
from skyrim_devtools.use.server import topic_mismatch
from test_batch2 import Base


class LectureScene(unittest.TestCase):
    def test_lecture_scene_is_never_waited_for(self):
        async def scenario():
            lecture_only = [{"editorID": "MG01LectureScene", "playing": True}]

            async def fake_infos(native, tolfdir):
                return lecture_only
            with patch.object(lecture, "scene_infos", fake_infos):
                done = await lecture.wait_for_scene_end(None, None, "0001C1A1", "any", 300, poll_s=0)
            self.assertTrue(done["ended"])
            self.assertEqual(done["lectureScene"], "MG01LectureScene")
            self.assertEqual(done["waitedS"] < 1, True)
        asyncio.run(scenario())

    def test_other_scene_still_blocks_with_any(self):
        async def scenario():
            async def fake_infos(native, tolfdir):
                return [{"editorID": "MG01DebateScene", "playing": True}]

            async def instant(_):
                return None
            with patch.object(lecture, "scene_infos", fake_infos), patch("asyncio.sleep", instant):
                late = await lecture.wait_for_scene_end(None, None, "0001C1A1", "any", 0, poll_s=0)
            self.assertFalse(late["ended"])
        asyncio.run(scenario())

    def test_defaults_are_short(self):
        import inspect
        self.assertIn("scene_wait_s: float = 45", inspect.getsource(lecture))


class TopicCheck(unittest.TestCase):
    SHOWN = [{"index": 0, "text": "Goodbye."}, {"index": 1, "text": "[VN] Meet Mirabelle"}]

    def test_match_and_mismatch(self):
        self.assertIsNone(topic_mismatch(self.SHOWN, 1, "meet mirabelle"))
        bad = topic_mismatch(self.SHOWN, 0, "Meet Mirabelle")
        self.assertEqual(bad["reason"], "topic-mismatch")
        self.assertEqual(bad["movedTo"], 1)
        self.assertEqual(topic_mismatch(self.SHOWN, 5, "x")["topicAtIndex"], None)


class DialogueSelectExpect(Base):
    async def test_wrong_index_clicks_nothing(self):
        self.methods("Dialogue.state", "Dialogue.select")
        self.socket.results["Dialogue.state"] = {"open": True, "phase": "topics", "cursor": 1, "topics": [
            {"index": 0, "text": "Goodbye."}, {"index": 1, "text": "[VN] Meet Mirabelle"}]}
        reply = await self.tool("dialogue_select", index=0, expect_text="Meet Mirabelle")
        self.assertEqual(reply["reason"], "topic-mismatch")
        self.assertEqual(self.called("Dialogue.select"), [])

    async def test_close_true_closes_after_the_pick(self):
        self.methods("Dialogue.state", "Dialogue.select", "Dialogue.close")
        self.socket.results["Dialogue.state"] = {"open": False, "phase": "closed", "cursor": 1, "topics": [
            {"index": 0, "text": "[VN] Meet Mirabelle"}]}
        self.socket.results["Dialogue.select"] = {"called": True, "text": "[VN] Meet Mirabelle", "index": 0, "cursor": 2}
        reply = await self.tool("dialogue_select", index=0, expect_text="meet", close=True)
        self.assertEqual(len(self.called("Dialogue.close")), 1)
        self.assertTrue(reply["closed"])

    async def test_open_menu_is_warned_about(self):
        self.methods("Dialogue.state", "Dialogue.select")
        self.socket.results["Dialogue.state"] = {"open": True, "phase": "topics", "cursor": 1, "topics": [
            {"index": 0, "text": "Hello"}]}
        self.socket.results["Dialogue.select"] = {"called": True, "text": "Hello", "index": 0, "cursor": 2}
        reply = await self.tool("dialogue_select", index=0)
        self.assertTrue(reply["menuLeftOpen"])
        self.assertIn("dialogue_close", reply["warning"])


class AdvanceUntilClose(Base):
    async def test_until_end_closes_when_it_stops_at_topics(self):
        self.methods("Dialogue.state", "Dialogue.waitIdle", "Dialogue.close")
        self.socket.results["Dialogue.state"] = [
            {"open": True, "phase": "topics", "cursor": 1}, {"open": True, "phase": "topics", "cursor": 1},
            {"open": False, "phase": "closed", "cursor": 2}, {"open": False, "phase": "closed", "cursor": 2}]
        self.socket.results["Dialogue.waitIdle"] = {"status": "topics", "selectable": True, "cursor": 2, "lines": [],
                                                    "topics": [{"index": 0, "text": "What now?"}]}
        reply = await self.tool("dialogue_advance_until", until="end")
        self.assertEqual(reply["stopped"], "choice")
        self.assertTrue(reply["closed"])
        self.assertEqual(len(self.called("Dialogue.close")), 1)

    async def test_default_choice_leaves_it_open_with_a_warning(self):
        self.methods("Dialogue.state", "Dialogue.waitIdle", "Dialogue.close")
        self.socket.results["Dialogue.state"] = {"open": True, "phase": "topics", "cursor": 1}
        self.socket.results["Dialogue.waitIdle"] = {"status": "topics", "selectable": True, "cursor": 2, "lines": [],
                                                    "topics": [{"index": 0, "text": "What now?"}]}
        reply = await self.tool("dialogue_advance_until")
        self.assertTrue(reply["menuLeftOpen"])
        self.assertEqual(self.called("Dialogue.close"), [])


class VnNext(Base):
    async def test_vn_next_presses_next_through_the_overlay(self):
        self.methods("VN.overlay")
        self.socket.results["VN.overlay"] = [
            {"open": True, "speaker": "A", "line": "one", "choices": []},     # read
            {"ok": True},                                                      # forward
            {"open": True, "speaker": "A", "line": "two", "choices": []}]      # read
        with patch("skyrim_devtools.use.ostim.json.loads", wraps=json.loads):
            reply = await self.tool("vn_next")
        self.assertTrue(reply["advanced"])
        self.assertEqual(reply["line"], "two")
        self.assertEqual([p.get("action") for p in self.called("VN.overlay")][:3], ["read", "forward", "read"])


class Admission(unittest.TestCase):
    def test_test_table_and_target_never_faralda(self):
        self.assertEqual(admission.test_for_stage(22)[0], "Firebolt")
        self.assertIsNone(admission.test_for_stage(10))
        refs = [{"refID": "00051190", "name": "Faralda target"}, {"refID": "000AAAA1", "name": "Practice Dummy"}]
        self.assertEqual(admission.pick_target(refs, "00051190", r"dummy|target")["refID"], "000AAAA1")
        self.assertIsNone(admission.pick_target(refs[:1], "00051190", r"dummy|target"))
        self.assertIsNone(admission.pick_target(refs, "00051190", None))

    def test_pick_topic_skips_farewell(self):
        import re
        pattern = re.compile("spell", re.I)
        self.assertEqual(admission.pick_topic(["Goodbye.", "Teach me the spell"], pattern), 1)
        self.assertEqual(admission.pick_topic(["Goodbye.", "Hm"], pattern), 1)
        self.assertIsNone(admission.pick_topic(["Goodbye."], pattern))


class AdmissionFlow(Base):
    async def test_already_admitted(self):
        self.methods("Quest.get", "World.findActors", "Ref.get")
        self.socket.results["Quest.get"] = {"stage": 30}
        reply = await self.tool("college_admission")
        self.assertEqual(reply["reason"], "already-admitted")

    async def test_firebolt_aims_away_from_faralda_and_waits_for_stage(self):
        from test_batch2 import NPC
        self.methods("Quest.get", "World.findActors", "Ref.get", "Player.spells", "Dialogue.state", "World.nearby",
                     "Console.execute", "Magic.castAt", "Combat.state", "Events.snapshot")
        self.socket.results.update({
            "Quest.get": [{"stage": 22}, {"stage": 22}, {"stage": 22}, {"stage": 30}],
            "World.findActors": {"refs": [{**NPC, "exact": True, "loaded": True}]},
            "Ref.get": NPC,
            "Player.spells": {"spells": [{"name": "Firebolt"}]},
            "Dialogue.state": {"open": False, "phase": "closed"},
            "World.nearby": {"refs": [{"refID": "0001C19F", "name": "Faralda"}]},
            "Console.execute": {}, "Magic.castAt": {"spell": "00012FCD"}, "Combat.state": {"player": {}}})
        reply = await self.tool("college_admission")
        self.assertIsNone(reply["target"])   # only Faralda was near: no target, engine cast
        self.assertEqual(reply["test"]["spell"], "Firebolt")
        self.assertTrue(reply["ok"], reply)
        self.assertIsNone(self.called("Magic.castAt")[0].get("refID"))


class WindowShot(Base):
    async def test_window_capture_used_while_the_panel_is_open(self):
        self.methods("VN.overlay", "Screen.capture")
        self.socket.results["VN.overlay"] = {"open": True, "speaker": "A", "line": "hi", "choices": []}
        self.socket.results["Screen.capture"] = {"format": "png", "data": "iVBORw0KGgo="}

        async def fake_capture(width, timeout=20):
            return b"\x89PNG-window", None
        from skyrim_devtools.use import winshot
        with patch.object(winshot, "capture_window", fake_capture):
            parts = await self.harness.tool("screenshot")
        text = " ".join(getattr(p, "text", "") for p in parts)
        self.assertIn('"source":"window"', text)
        self.assertEqual(self.called("Screen.capture"), [])


class JournalSettle(Base):
    async def test_wait_change_rereads_until_it_differs(self):
        self.methods("Journal.read")
        self.socket.results["Journal.read"] = [{"entries": ["old ask"]}, {"entries": ["old ask"]}, {"entries": ["new ask"]}]
        reply = await self.tool("journal_read", wait_change=True)
        self.assertTrue(reply["changed"])
        self.assertEqual(reply["entries"], ["new ask"])


if __name__ == "__main__":
    unittest.main()
