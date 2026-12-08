import asyncio
import json
import unittest
from unittest.mock import patch

from skyrim_devtools.use import admission, flows
from skyrim_devtools.use.manager import GameError
from skyrim_devtools.use.server import pick_next_topic, topic_mismatch
from support import Base


class TopicsNeverRepeat(Base):

    def test_pick_skips_taken_farewell_and_prefers_unseen(self):
        shown = [{"index": 0, "text": "Goodbye."}, {"index": 1, "text": "What is this place?"},
                 {"index": 2, "text": "Who are you?", "neverSaid": True}]
        self.assertEqual(pick_next_topic(shown, [])["index"], 2)
        self.assertEqual(pick_next_topic(shown, ["who are you?"])["index"], 1)
        self.assertIsNone(pick_next_topic(shown, ["Who are you?", "What is this place?"]))

    async def test_stops_with_the_list_when_no_new_topic_is_left(self):
        self.methods("Dialogue.state", "Dialogue.waitIdle", "Dialogue.select")
        self.socket.results["Dialogue.state"] = {"open": True, "phase": "topics", "cursor": 1}
        topics = [{"index": 0, "text": "Goodbye."}, {"index": 1, "text": "What is this place?"}]
        self.socket.results["Dialogue.waitIdle"] = [
            {"status": "topics", "selectable": True, "cursor": 2, "lines": [], "topics": topics}] * 4
        reply = await self.tool("dialogue_advance_until", until_topic="[VN]", max_picks=6)
        self.assertEqual(reply["stopped"], "no-new-topic")
        self.assertEqual(reply["picks"], ["What is this place?"])
        self.assertEqual(len(self.called("Dialogue.select")), 1)


STATE = {"open": True, "speaker": {"refId": "0001C19F", "name": "Colette"},
         "topics": [{"index": 0, "text": "[VN] Ask about the flickering ward"}, {"index": 1, "text": "[VN] Ask about the ward"},
                    {"index": 2, "text": "Goodbye."}]}


class TopicMatching(unittest.TestCase):

    def test_exact_then_best_then_ambiguous(self):
        self.assertEqual(flows.resolve_topic(STATE, "[VN] Ask about the ward")["how"], "exact")
        self.assertEqual(flows.resolve_topic(STATE, "[VN] Ask about the ward")["index"], 1)
        self.assertEqual(flows.resolve_topic(STATE, "flickering")["how"], "unique")
        two = {"topics": [{"index": 0, "text": "[VN] Ask her about the ward"}, {"index": 1, "text": "[VN] Ask him about the ward"}]}
        found = flows.resolve_topic(two, "about the ward")
        self.assertEqual(len(found["ambiguous"]), 2)
        self.assertIsNone(flows.resolve_topic(STATE, "dragons"))
        self.assertEqual(flows.resolve_topic(STATE, "[VN]").get("ambiguous") is not None, True)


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


class DialogueRetry(Base):

    GREETING = {"open": True, "status": "topics", "speaker": {"refId": "0001C19F", "name": "Faralda"}, "cursor": 1,
                "topics": [{"index": 0, "text": "Not yet, but I will."}], "lines": []}

    VN = {"open": True, "status": "topics", "speaker": {"refId": "0001C19F", "name": "Faralda"}, "cursor": 2,
          "topics": [{"index": 0, "text": "[VN] Rig the dice game"}], "lines": []}

    async def test_dialogue_select_retries_a_missing_vn_topic_once(self):
        self.methods("Dialogue.state", "Dialogue.select", "Dialogue.close", "Dialogue.waitIdle", "Dialogue.ready",
                     "Dialogue.start")
        self.socket.results["Dialogue.state"] = [self.GREETING, self.GREETING, self.VN, self.VN, self.VN, self.VN, self.VN]
        self.socket.results["Dialogue.waitIdle"] = self.VN
        self.socket.errors["Dialogue.select"] = {"code": -32010, "message": "No topic entry matches"}
        real = self.socket.send

        async def send(text):
            if json.loads(text)["method"] == "Dialogue.close":
                self.socket.errors.pop("Dialogue.select", None)
                self.socket.results["Dialogue.select"] = {"called": True, "text": "[VN] Rig the dice game", "index": 0}
            await real(text)
        self.socket.send = send

        async def reopened(manager, native, ref_id, **k):
            return {"opened": True}
        with patch.object(flows, "open_dialogue", reopened):
            reply = await self.tool("dialogue_select", text="[VN] Rig the dice")
        self.assertTrue(reply["retried"]["reopened"])
        self.assertTrue(reply["called"])
        self.assertEqual(len(self.called("Dialogue.close")) >= 1, True)

    async def test_dialogue_select_refuses_ambiguity_and_lists_candidates(self):
        self.methods("Dialogue.state", "Dialogue.select")
        two = {"open": True, "topics": [{"index": 0, "text": "[VN] Ask her about the ward"},
                                        {"index": 1, "text": "[VN] Ask him about the ward"}]}
        self.socket.results["Dialogue.state"] = two
        self.socket.errors["Dialogue.select"] = {"code": -32010, "message": "Several topic entries match"}
        reply = await self.tool("dialogue_select", text="about the ward")
        self.assertEqual(reply["reason"], "ambiguous-topic")
        self.assertEqual(len(reply["candidates"]), 2)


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


if __name__ == "__main__":
    unittest.main()
