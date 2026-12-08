"""Batch 5 friction fixes: lone Replay is the story end, dialogue reply after a pick, go_to_location through another
town's exterior, ostim_wait timeout message, VN panel text on every screenshot."""
import asyncio
import base64
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from skyrim_devtools.use import places
from test_batch2 import Base
from test_batch4 import VnAdvance, read
from test_use import Harness


class ReplayIsTheEnd(VnAdvance):
    async def test_a_lone_replay_choice_ends_the_story_and_runs_the_clean_end_checks(self):
        self.methods("Actor.releaseHolds", "UI.listMenus")
        self.socket.results["Actor.releaseHolds"] = {"released": []}
        self.socket.results["UI.listMenus"] = [[]]
        panel = [read("Fin.", choices=["Replay"]), {"ok": True, "open": False}]
        self.script(panel)
        reply = await self.tool("vn_advance", until="end", beats=False)
        self.assertEqual(reply["stopped"], "end")
        self.assertTrue(reply["cleanEnd"]["clean"], reply)
        self.assertIn("Replay", reply["endChoiceNote"])
        self.assertEqual(self.called("VN.overlay")[-1]["action"], "read")

    async def test_finish_is_picked_when_offered(self):
        self.methods("Actor.releaseHolds", "UI.listMenus")
        self.socket.results["UI.listMenus"] = [[]]
        self.script([read("Fin.", choices=["Replay", "Finish"]), {"ok": True, "open": False}])
        reply = await self.tool("vn_advance", beats=False)
        self.assertEqual(reply["stopped"], "end")
        picks = [c for c in self.called("VN.overlay") if c["action"] == "pick"]
        self.assertEqual(picks[0]["text"], "Finish")

    async def test_ordinary_choices_still_stop(self):
        self.script([read("Q?", choices=["Replay the memory", "Leave"])])
        reply = await self.tool("vn_advance", beats=False)
        self.assertEqual(reply["stopped"], "choice")


class ReplyAfterPick(Base):
    async def test_the_reply_cursor_is_taken_before_the_click(self):
        self.methods("Dialogue.state", "Dialogue.select", "Dialogue.waitIdle")
        self.socket.results["Dialogue.state"] = {"open": True, "phase": "topics", "cursor": 7}
        self.socket.results["Dialogue.select"] = {"called": True, "cursor": 9}
        self.socket.results["Dialogue.waitIdle"] = {"status": "closed", "cursor": 10,
                                                      "lines": [{"speaker": "Brelyna", "text": "Hello."}]}
        await self.tool("dialogue_select", index=0)
        reply = await self.tool("dialogue_advance_until")
        self.assertEqual(self.called("Dialogue.waitIdle")[0]["since"], 7)
        self.assertEqual(reply["lines"][0]["text"], "Hello.")

    async def test_empty_collection_falls_back_to_the_last_line(self):
        self.methods("Dialogue.state", "Dialogue.waitIdle")
        self.socket.results["Dialogue.state"] = {"open": True, "cursor": 3, "phase": "topics",
                                                   "lastLine": {"speaker": "J'zargo", "role": "npc", "text": "Hm."}}
        self.socket.results["Dialogue.waitIdle"] = {"status": "topics", "selectable": True, "cursor": 3, "lines": [],
                                                      "topics": [{"index": 0, "text": "Bye"}]}
        reply = await self.tool("dialogue_advance_until")
        self.assertEqual(reply["lines"], [{"speaker": "J'zargo", "text": "Hm.", "role": "npc", "fromState": True}])
        self.assertIn("note", reply)


class UntilTopic(Base):
    async def test_picks_past_a_greeting_chain_until_the_vn_topic(self):
        self.methods("Dialogue.state", "Dialogue.waitIdle", "Dialogue.select")
        self.socket.results["Dialogue.state"] = {"open": True, "phase": "topics", "cursor": 1}
        self.socket.results["Dialogue.waitIdle"] = [
            {"status": "topics", "selectable": True, "cursor": 2, "lines": [],
             "topics": [{"index": 0, "text": "Goodbye."}, {"index": 1, "text": "How are you?"}]},
            {"status": "topics", "selectable": True, "cursor": 3, "lines": [],
             "topics": [{"index": 0, "text": "Goodbye."}, {"index": 1, "text": "[VN] Study together"}]}]
        reply = await self.tool("dialogue_advance_until", until_topic="[vn]")
        self.assertEqual(reply["picks"], ["How are you?"])
        self.assertEqual(reply["matched"], 1)
        self.assertEqual(self.called("Dialogue.select"), [{"index": 1}])


class GoToLocationArea(unittest.IsolatedAsyncioTestCase):
    def test_area_parsing(self):
        self.assertEqual(places.split_area("Frozen Hearth in Winterhold"), ("Frozen Hearth", "Winterhold"))
        self.assertEqual(places.split_area("Frozen Hearth"), ("Frozen Hearth", "Winterhold"))
        self.assertEqual(places.split_area("Some Cell", "Riften"), ("Some Cell", "Riften"))
        self.assertEqual(places.split_area("Hall of Attainment"), ("Hall of Attainment", None))

    async def test_walks_to_the_town_first_then_takes_the_door(self):
        state = {"town": False, "cell": {"formID": "A", "name": "Riverwood"}}
        door = {"refID": "000D00R", "loadDoor": True, "name": "Door", "distance": 300}

        async def native(method, **params):
            if method == "Player.state":
                return {"cell": state["cell"], "pos": [0, 0, 0]}
            if method == "Nav.nearby":
                return {"refs": [door] if state["town"] else []}
            if method == "Ref.get":
                return {"destination": {"cell": "Frozen Hearth", "cellEditorID": "WinterholdFrozenHearth", "interior": True},
                        "pos": [1, 1, 1]}
            if method == "Nav.places":
                return {"places": [{"name": "Winterhold", "location": "0001A2B3"}]}
            return {}

        walked = []

        async def walk(native_, manager, goal, budget, **k):
            walked.append(goal)
            if goal.get("place"):
                state["town"] = True
                state["cell"] = {"formID": "B", "name": "Winterhold"}
            return {"ok": True}

        async def take(native_, manager, door_, deadline, on_combat="stop"):
            return {"ok": True, "cell": {"name": "Frozen Hearth"}, "pos": [0, 0, 0]}

        with patch("skyrim_devtools.use.flows.walk_to_goal", walk), patch.object(places, "take_door", take):
            result = await places.go_to_location_impl(native, object(), "Frozen Hearth", 90, 3, True)
        self.assertTrue(result["ok"], result)
        self.assertEqual(walked, [{"place": "0001A2B3"}])
        self.assertEqual(result["steps"][0]["routeThrough"], "Winterhold")


class OStimWaitTimeout(unittest.TestCase):
    def test_timeout_says_what_it_waited_for(self):
        async def scenario(path):
            h = Harness()
            h.manager.config["ostimLog"] = str(path)
            path.write_text("scene start (thread 0, Old) - script invitation\nshow (scene start)\n"
                            "scene end (thread 0)\nhide (scene end)\n")
            await h.text("game_start", save="Fixture")
            reply = json.loads(await h.text("ostim_wait", action="start", timeout_s=0))
            self.assertFalse(reply["ok"])
            self.assertTrue(reply["timedOut"])
            self.assertIn("timeout", reply["message"])
            self.assertIn("ended", reply["message"])
            self.assertTrue(reply["mayBeEarlierRun"])
            await h.text("game_stop")
        with tempfile.TemporaryDirectory() as folder:
            asyncio.run(scenario(Path(folder) / "OStimVN.log"))


class ScreenshotPanelText(unittest.TestCase):
    def test_closed_panel_is_stated_and_open_panel_has_indexed_choices(self):
        from test_friction_batch1 import test_use

        async def scenario():
            h = Harness()
            await h.text("game_start")
            h.sockets[0].results["Screen.capture"] = {"format": "png", "width": 1, "height": 1,
                                                        "data": base64.b64encode(b"\x89PNG").decode()}
            h.sockets[0].results["VN.overlay"] = {"ok": True, "open": False}
            meta = json.loads((await h.tool("screenshot"))[1].text)
            self.assertEqual(meta["vnOverlay"], {"open": False})
            h.sockets[0].results["VN.overlay"] = {"ok": True, "open": True, "speaker": "Mira", "line": "Hi.",
                                                    "choices": [{"text": "A"}, "B"]}
            meta = json.loads((await h.tool("screenshot"))[1].text)
            self.assertEqual(meta["vnOverlay"]["choices"], [{"index": 1, "text": "A"}, {"index": 2, "text": "B"}])
            await h.text("game_stop")
        if "VN.overlay" not in test_use.METHODS:
            test_use.METHODS.append("VN.overlay")
        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()
