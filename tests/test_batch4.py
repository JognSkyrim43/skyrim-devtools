"""Batch 4 friction fixes: vn_advance, dialogue_advance_until, game_save mid-story refusal, actor_relocate hold_s,
go_to_location walking."""
import asyncio
import json
import unittest
from unittest.mock import patch

from skyrim_devtools.use import places
from test_batch2 import Base, NPC


def read(line, speaker="Mira", choices=(), end=False, forward=True):
    return {"ok": True, "open": True, "speaker": speaker, "line": line, "choices": list(choices),
            "end": end, "canForward": forward}


class VnAdvance(Base):
    def script(self, reads, forwards=None):
        self.methods("VN.overlay")
        self.socket.results["VN.overlay"] = []
        replies = []

        async def respond(raw):
            request = json.loads(raw)
            if request["method"] == "VN.overlay":
                if request["params"]["action"] == "read":
                    result = reads.pop(0) if len(reads) > 1 else reads[0]
                else:
                    result = (forwards or [{"ok": True}]).pop(0) if len(forwards or []) > 1 else (forwards or [{"ok": True}])[0]
                self.socket.results["VN.overlay"] = result
            await send(raw)
        send = self.socket.send
        self.socket.send = respond

    async def test_stops_at_a_choice_with_indexed_options_and_collects_lines(self):
        self.script([read("One."), read("Two."), read("Three.", choices=["Stay", "Go"])])
        reply = await self.tool("vn_advance", beats=False)
        self.assertEqual(reply["stopped"], "choice")
        self.assertEqual([l["text"] for l in reply["lines"]], ["One.", "Two.", "Three."])
        self.assertEqual(reply["choices"], [{"index": 1, "text": "Stay"}, {"index": 2, "text": "Go"}])
        self.assertEqual(reply["steps"], 2)

    async def test_a_busy_scene_is_waited_for(self):
        self.script([read("One."), read("Two.", choices=["A"])],
                    forwards=[{"ok": False, "reason": "next-not-visible"}, {"ok": True}])
        reply = await self.tool("vn_advance", beats=False)
        self.assertEqual(reply["stopped"], "choice")

    async def test_end_runs_the_clean_end_checks(self):
        self.methods("Actor.releaseHolds", "UI.listMenus")
        self.socket.results["Actor.releaseHolds"] = {"released": ["0001C19F"]}
        self.socket.results["UI.listMenus"] = [[]]
        panel = [read("Fin.", end=True), read("Fin.", end=True), {"ok": True, "open": False}]
        self.script(panel)
        reply = await self.tool("vn_advance", until="end", beats=False)
        self.assertEqual(reply["stopped"], "end")
        end = reply["cleanEnd"]
        self.assertTrue(end["pressedFinalNext"])
        self.assertTrue(end["panelClosed"] and end["menusClosed"] and end["actorsReleased"])
        self.assertEqual(end["releasedNow"], ["0001C19F"])
        self.assertTrue(end["clean"])

    async def test_a_closed_panel_before_any_line_is_not_a_story(self):
        self.script([{"ok": True, "open": False, "reason": "overlay-closed"}])
        reply = await self.tool("vn_advance", wait_s=0, beats=False)
        self.assertEqual(reply["stopped"], "panel-not-open")
        self.assertFalse(reply["ok"])

    async def test_bad_until_is_refused(self):
        with self.assertRaisesRegex(Exception, "until is"):
            await self.harness.text("vn_advance", until="never")


class DialogueUntil(Base):
    async def test_collects_lines_and_stops_at_topics(self):
        self.methods("Dialogue.state", "Dialogue.waitIdle", "Dialogue.advance")
        self.socket.results["Dialogue.state"] = {"open": True, "phase": "speaking", "cursor": 4}
        self.socket.results["Dialogue.waitIdle"] = [
            {"status": "idle", "lines": [{"speaker": "Tolfdir", "text": "Ah."}], "cursor": 5, "waitingToAdvance": True},
            {"status": "topics", "selectable": True, "cursor": 6, "lines": [{"speaker": "Tolfdir", "text": "So."}],
             "topics": [{"index": 0, "text": "Yes"}, {"index": 1, "text": "No"}]}]
        reply = await self.tool("dialogue_advance_until")
        self.assertEqual(reply["stopped"], "choice")
        self.assertEqual([l["text"] for l in reply["lines"]], ["Ah.", "So."])
        self.assertEqual([t["text"] for t in reply["topics"]], ["Yes", "No"])
        self.assertEqual(self.called("Dialogue.waitIdle")[0]["since"], 4)
        self.assertEqual(len(self.called("Dialogue.advance")), 1)

    async def test_stops_at_end_when_closed(self):
        self.methods("Dialogue.state", "Dialogue.waitIdle")
        self.socket.results["Dialogue.state"] = {"open": True, "phase": "speaking", "cursor": 0}
        self.socket.results["Dialogue.waitIdle"] = {"status": "closed", "lines": [{"speaker": "A", "text": "Bye."}], "cursor": 1}
        reply = await self.tool("dialogue_advance_until", until="end")
        self.assertEqual(reply["stopped"], "end")
        self.assertTrue(reply["ok"])


class GameSave(Base):
    async def test_refuses_while_the_vn_panel_is_open_unless_forced(self):
        self.methods("VN.overlay", "UI.listMenus", "Session.listSaves")
        self.socket.results["VN.overlay"] = {"ok": True, "open": True}
        self.socket.results["UI.listMenus"] = [[]]
        with self.assertRaisesRegex(Exception, "refusing to save.*OStim VN panel"):
            await self.harness.text("game_save", name="midstory")
        self.assertEqual(self.called("Console.execute"), [])

    async def test_refuses_during_an_ostim_scene_menu(self):
        self.methods("UI.listMenus")
        self.socket.results["UI.listMenus"] = [[{"name": "OStimMenu", "open": True}, {"name": "OStimNetHud", "open": True}]]
        with self.assertRaisesRegex(Exception, "OStim scene is running.*OStimMenu"):
            await self.harness.text("game_save", name="midscene")

    async def test_clean_state_saves_as_before(self):
        self.methods("UI.listMenus", "Session.listSaves")
        self.socket.results["UI.listMenus"] = [[{"name": "OStimNetHud", "open": True}]]
        from skyrim_devtools.use import saves
        self.assertEqual(await saves.running_story(self.harness.manager), [])


class RelocateHold(Base):
    async def test_hold_s_holds_then_releases_the_actor(self):
        self.methods("Actor.moveTo", "Actor.releaseHolds", "Ref.get", "Player.state")
        dest = {"cell": {"formID": "00000B24"}, "pos": [0, 0, 0]}
        self.socket.results["Actor.moveTo"] = {"refID": "0001C19F", "destinationID": "00000014", **dest}
        self.socket.results["Ref.get"] = {**NPC, "cell": {"formID": "00000B24"}, "pos": [0, 0, 0]}
        self.socket.results["Player.state"] = {"cell": {"formID": "00000B24"}, "pos": [0, 0, 0]}
        with patch("skyrim_devtools.use.flows.actor_readiness", return_value={"ready": True}):
            reply = await self.tool("actor_relocate", ref_id="0001C19F", hold_s=1)
        self.assertEqual(self.called("Actor.moveTo")[0]["hold"], True)
        self.assertEqual(reply["holdS"], 1)
        for _ in range(300):
            await asyncio.sleep(0.01)
            if self.called("Actor.releaseHolds"):
                break
        self.assertEqual(self.called("Actor.releaseHolds"), [{"refIDs": ["0001C19F"]}])

    async def test_hold_s_out_of_range(self):
        with self.assertRaisesRegex(Exception, "hold_s"):
            await self.harness.text("actor_relocate", ref_id="0001C19F", hold_s=0)


class DoorWalk(unittest.IsolatedAsyncioTestCase):
    async def test_a_timed_out_walk_near_the_door_is_activated_not_teleported(self):
        calls = []

        async def native(method, **params):
            calls.append(method)
            if method == "Player.state":
                return {"cell": {"formID": "1"}, "pos": [100, 0, 0]}
            if method == "Ref.get":
                return {"cell": {"formID": "1"}, "pos": [0, 0, 0]}
            return {}

        async def walk(*a, **k):
            self.assertTrue(k["run"])
            return {"ok": False, "reason": "travel-timeout"}

        manager = type("M", (), {"call": staticmethod(lambda *a, **k: asyncio.sleep(0, {}))})()
        with patch("skyrim_devtools.use.flows.walk_to_goal", walk), patch.object(places, "input_ready", return_value=True):
            import time
            await places.take_door(native, manager, "000AAAAA", time.monotonic() + 3)
        self.assertNotIn("Player.teleport", calls)
        self.assertIn("Ref.activate", calls)


if __name__ == "__main__":
    unittest.main()
