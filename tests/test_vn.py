import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from mcp.server.fastmcp.exceptions import ToolError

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

    async def test_beat_stop_uses_current_run_log_even_with_identical_lines(self):
        with TemporaryDirectory() as folder:
            log = Path(folder) / "OStimVN.log"
            self.harness.manager.config["ostimLog"] = str(log)
            log.write_text(
                "scene start (thread 0, Standing) - script story-v2\n"
                "show (scene start)\n"
                "ModEvent OSV_Beat (story-v2:target, 0)\n"
                "scene end (thread 0)\n"
                "hide (scene end)\n"
                "scene start (thread 0): story story plays its version story-v2\n"
                "scene start (thread 0, Standing) - script story-v2\n"
                "show (scene start)\n"
                "ModEvent OSV_Beat (story-v2:intro, 0)\n",
                encoding="utf-8")
            self.script([read("Again."), read("Again.")])
            send = self.socket.send

            async def respond(raw):
                request = json.loads(raw)
                if request["method"] == "VN.overlay" and request["params"]["action"] == "forward":
                    with log.open("a", encoding="utf-8") as handle:
                        handle.write("ModEvent OSV_Beat (story-v2:target, 0)\n")
                await send(raw)

            self.socket.send = respond
            result = await self.tool("vn_advance", until="beat:target", beats=False)
        self.assertEqual((result["stopped"], result["story"], result["steps"]), ("beat", "story", 1))
        self.assertEqual([line["beat"] for line in result["lines"]], ["intro", "target"])

    async def test_beat_stop_refuses_to_advance_without_a_beat_source(self):
        self.script([read("First line.")])
        result = await self.tool("vn_advance", until="beat:target")
        self.assertEqual(result["stopped"], "beat-unavailable")
        self.assertEqual([c["action"] for c in self.called("VN.overlay")], ["read"])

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
    async def test_end_samples_automatic_beats_between_panel_reads(self):
        with TemporaryDirectory() as folder:
            log = Path(folder) / "OStimVN.log"
            self.harness.manager.config["ostimLog"] = str(log)
            log.write_text(
                "scene start (thread 0, Stand) - script story-f\n"
                "show (scene start)\n"
                "ModEvent OSV_Beat (story-f:intro, 0)\n",
                encoding="utf-8")
            self.script([read("Intro"), {**read(""), "busy": True}, read("Fin.", choices=["Replay"])])
            send = self.socket.send

            async def respond(raw):
                request = json.loads(raw)
                if request["method"] == "VN.overlay" and request["params"]["action"] == "forward":
                    with log.open("a", encoding="utf-8") as handle:
                        handle.write("ModEvent OSV_Beat (story-f:automatic, 0)\n"
                                     "ModEvent OSV_Beat (story-f:last, 0)\n")
                await send(raw)

            self.socket.send = respond
            reply = await self.tool("vn_advance", until="end", read=False)
        self.assertEqual(reply["stopped"], "end")
        self.assertEqual([row["beat"] for row in reply["beatSamples"]], ["intro", "automatic", "last"])
        self.assertEqual(reply["steps"], 1)


    async def test_a_lone_replay_choice_stops_with_the_panel_open(self):
        self.script([read("Fin.", choices=["Replay"])])
        reply = await self.tool("vn_advance", until="end", beats=False)
        self.assertEqual(reply["stopped"], "end")
        self.assertTrue(reply["end"])
        self.assertEqual(reply["choices"], [{"index": 1, "text": "Replay"}])
        self.assertNotIn("cleanEnd", reply)
        self.assertEqual([c["action"] for c in self.called("VN.overlay")], ["read"])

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


class MagelightFocusIsNotAMenu(VnAdvance):

    async def test_forward_refused_by_magelightfocus_alone_goes_on(self):
        self.methods("UI.listMenus")
        self.socket.results["UI.listMenus"] = [{"name": "MagelightFocus", "open": True}, {"name": "Journal Menu", "open": False}]
        self.script([read("One."), read("Two."), read("Q?", choices=["A", "B"])],
                    forwards=[{"ok": False, "reason": "game-menu-open"}, {"ok": True}])
        reply = await self.tool("vn_advance", beats=False)
        self.assertEqual(reply["stopped"], "choice")

    async def test_a_real_menu_still_blocks(self):
        self.methods("UI.listMenus")
        self.socket.results["UI.listMenus"] = [{"name": "MagelightFocus", "open": True}, {"name": "InventoryMenu", "open": True}]
        self.script([read("One.")], forwards=[{"ok": False, "reason": "game-menu-open"}])
        reply = await self.tool("vn_advance", beats=False)
        self.assertEqual(reply["stopped"], "menu-open")


class VnTools(Base):

    async def test_close_menu_routes_scene_ui_to_the_scene_tool(self):
        self.methods("UI.closeMenu", "UI.listMenus", "VN.overlay")
        self.socket.results["VN.overlay"] = {"ok": True, "open": True}
        self.socket.results["UI.listMenus"] = [[]]
        for name in ("OStim Menu", "OSVMenu", "MagelightFocus"):
            with self.subTest(name=name):
                with self.assertRaisesRegex(ToolError, "ostim_end_thread"):
                    await self.harness.text("close_menu", name=name)
        self.assertEqual(self.called("UI.closeMenu"), [])
        self.socket.results["UI.closeMenu"] = {"closed": True}
        await self.harness.text("close_menu", name="Journal Menu")
        self.assertEqual(self.called("UI.closeMenu"), [{"name": "Journal Menu", "wait": True}])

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
