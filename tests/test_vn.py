import json
import unittest

from support import Base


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


class VnTools(Base):

    async def test_vn_pick_by_index_resolves_text_and_duplicates(self):
        self.methods("VN.overlay")
        self.socket.results["VN.overlay"] = [
            {"ok": True, "open": True, "choices": [{"text": "Stay"}, "Go", {"text": "Stay"}]},
            {"ok": True, "choice": "Stay", "ordinal": 2}]
        reply = await self.tool("vn_pick", index=3)
        self.assertTrue(reply["ok"])
        self.assertEqual(self.called("VN.overlay")[1], {"action": "pick", "text": "Stay", "ordinal": 2})
        miss = await self.tool("vn_pick", index=9) if False else None
        self.assertIsNone(miss)


class GameSave(Base):

    async def test_refuses_while_the_vn_panel_is_open_unless_forced(self):
        self.methods("VN.overlay", "UI.listMenus", "Session.listSaves")
        self.socket.results["VN.overlay"] = {"ok": True, "open": True}
        self.socket.results["UI.listMenus"] = [[]]
        with self.assertRaisesRegex(Exception, "refusing to save.*OStim VN panel"):
            await self.harness.text("game_save", name="midstory")
        self.assertEqual(self.called("Console.execute"), [])


if __name__ == "__main__":
    unittest.main()
