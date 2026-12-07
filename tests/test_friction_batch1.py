"""Round A friction fixes: stale plugin errors, naive mode off, cast_spell, forward waits, talk_to scenes,
travel offsets, tutorial suppression, screenshot overlay text."""
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
import unittest

import test_use
from skyrim_devtools.use import player_mode, playtest, spellcast
from skyrim_devtools.use.flows import scene_hint
from skyrim_devtools.use.manager import GameError
from test_use import Harness, run


class PureHelpers(unittest.TestCase):
    def test_hour_reached_stops_a_wait_even_when_days_passed_lags(self):
        before = {"hour": 9.0, "daysPassed": 10.375}
        self.assertTrue(playtest.hour_reached(before, {"hour": 12.01, "daysPassed": 10.375}, 3))
        self.assertFalse(playtest.hour_reached(before, {"hour": 11.5, "daysPassed": 10.375}, 3))
        # across midnight
        self.assertTrue(playtest.hour_reached({"hour": 23.0}, {"hour": 1.0}, 2))
        # a day-long wait relies on GameDaysPassed only
        self.assertFalse(playtest.hour_reached(before, {"hour": 9.0}, 24))

    def test_cast_summary_needs_a_hit_on_the_target(self):
        events = [
            {"type": "spellCast", "data": {"caster": {"id": "00000014"}, "spell": {"id": "00012FD0"}}},
            {"type": "hit", "data": {"aggressor": {"id": "00000014"}, "target": {"id": "00051999"},
                                     "source": {"id": "00012FD0"}}},
        ]
        summary = spellcast.summarize(events, 0x12FD0, 0x51190)
        self.assertTrue(summary["castObserved"])
        self.assertFalse(summary["hitTarget"])
        self.assertFalse(spellcast.landed(summary, 0x51190))
        events.append({"type": "hit", "data": {"aggressor": {"id": "00000014"}, "target": {"id": "00051190"},
                                               "source": {"id": "00012FD0"}}})
        events.append({"type": "questStage", "data": {"quest": {"id": "0001F258"}, "stage": 30}})
        summary = spellcast.summarize(events, 0x12FD0, 0x51190)
        self.assertTrue(spellcast.landed(summary, 0x51190))
        self.assertEqual(summary["questStages"][0]["stage"], 30)
        # no target: a cast is enough
        self.assertTrue(spellcast.landed(spellcast.summarize(events[:1], None, None), None))

    def test_scene_hint_names_scene_quest_and_flag(self):
        hint = scene_hint({"sceneInfo": {"formID": "000206C5", "questEditorID": "MG01", "questStage": 50}}, "Onmund")
        self.assertIn("000206C5", hint)
        self.assertIn("MG01", hint)
        self.assertIn("in_scene=true", hint)


class NaiveModeOff(unittest.IsolatedAsyncioTestCase):
    async def test_naive_mode_can_be_turned_off_and_setup_tools_stay_allowed(self):
        with __import__("tempfile").TemporaryDirectory() as tmp:
            recorder = SimpleNamespace(directory=Path(tmp), path=Path(tmp) / "run.jsonl")
            mode = player_mode.PlayerMode(recorder, enabled=True)
            for name in ("game_profile", "load_save", "game_save", "list_saves", "reload", "wait_until_hour"):
                mode.check(name, {})
            with self.assertRaisesRegex(GameError, "naive_mode on=false"):
                mode.check("console", {"command": "tgm"})
            with self.assertRaises(GameError):
                mode.check("cast_spell", {"spell": "Firebolt", "mode": "papyrus"})
            mode.check("cast_spell", {"spell": "Firebolt", "mode": "input"})
            mode.enabled = False
            mode.check("console", {"command": "tgm"})


class ToolFlows(unittest.TestCase):
    def setUp(self):
        self.saved = list(test_use.METHODS)

    def tearDown(self):
        test_use.METHODS[:] = self.saved

    def test_naive_mode_tool_turns_off(self):
        async def scenario():
            h = Harness()
            on = json.loads(await h.text("naive_mode", on=True))
            self.assertTrue(on["enabled"])
            off = json.loads(await h.text("naive_mode", on=False))
            self.assertFalse(off["enabled"])
        run(scenario())

    def test_cast_spell_falls_back_to_papyrus_and_reports_the_hit(self):
        test_use.METHODS.extend(["Combat.equip", "Combat.draw", "Combat.cast", "Magic.aimAt", "Magic.castAt", "Ref.get"])

        async def scenario():
            h = Harness()
            await h.text("game_start", save="Fixture")
            socket = h.sockets[0]
            socket.results["Ref.get"] = {"refID": "00051190", "name": "Stone", "type": "activator"}
            socket.results["Combat.equip"] = {"equipped": {"formID": "00012FD0", "name": "Firebolt"}}
            socket.results["Combat.cast"] = {"magickaBefore": 100}
            socket.results["Magic.castAt"] = {"spell": {"formID": "00012FD0"}, "cast": True}
            original_sleep = spellcast.asyncio.sleep

            async def fast(_):
                await original_sleep(0)
            spellcast.asyncio.sleep = fast
            real_send = socket.send

            async def send(text):
                await real_send(text)
                request = json.loads(text)
                if request["method"] == "Magic.castAt" and request["params"].get("offsetZ") == 60:
                    h.manager._on_event({"type": "hit", "seq": 1, "epoch": 1, "data": {
                        "aggressor": {"id": "00000014"}, "target": {"id": "00051190"}, "source": {"id": "00012FD0"}}})
            socket.send = send
            try:
                result = json.loads(await h.text("cast_spell", spell="Firebolt", target="00051190", timeout_s=1))
            finally:
                spellcast.asyncio.sleep = original_sleep
            self.assertTrue(result["ok"])
            self.assertEqual(result["via"], "papyrus")
            # the first engine cast (aimed at the upper half) clips something; the next one, aimed higher, lands
            self.assertEqual([a["mode"] for a in result["attempts"]], ["input", "papyrus", "papyrus"])
            self.assertEqual([a.get("offsetZ") for a in result["attempts"][1:]], [0, 60])
            self.assertFalse(result["attempts"][0]["hitTarget"])
            self.assertFalse(result["attempts"][1]["hitTarget"])
            self.assertTrue(result["attempts"][2]["hitTarget"])
            await h.text("game_stop")
        run(scenario())

    def test_wait_refuses_while_a_menu_is_open_and_names_it(self):
        test_use.METHODS.extend(["Game.time"])

        async def scenario():
            h = Harness()
            await h.text("game_start", save="Fixture")
            h.sockets[0].menus = {"Dialogue Menu"}
            with self.assertRaises(Exception) as caught:
                await h.text("wait_until_hour", hour=12)
            self.assertIn("Dialogue Menu", str(caught.exception))
            await h.text("game_stop")
        run(scenario())

    def test_tutorial_popups_are_closed_when_they_open(self):
        async def scenario():
            h = Harness()
            await h.text("game_start", save="Fixture")
            h.manager._on_event({"type": "menuOpenClose", "seq": 2, "epoch": 1,
                                 "data": {"menu": "Tutorial Menu", "opening": True}})
            await asyncio.sleep(0.6)
            self.assertIn(("UI.closeMenu", {"name": "Tutorial Menu"}), h.sockets[0].calls)
            state = json.loads(await h.text("suppress_tutorials", on=False))
            self.assertFalse(state["suppress"])
            self.assertEqual(state["closed"], 1)
            await h.text("game_stop")
        run(scenario())

    def test_screenshot_carries_the_vn_overlay_text(self):
        test_use.METHODS.append("VN.overlay")

        async def scenario():
            import base64
            h = Harness()
            await h.text("game_start")
            h.sockets[0].results["Screen.capture"] = {"format": "png", "width": 1, "height": 1,
                                                        "data": base64.b64encode(b"\x89PNG").decode()}
            h.sockets[0].results["VN.overlay"] = {"ok": True, "speaker": "Mirabelle", "line": "Welcome."}
            content = await h.tool("screenshot")
            meta = json.loads(content[1].text)
            self.assertEqual(meta["vnOverlay"]["speaker"], "Mirabelle")
            await h.text("game_stop")
        run(scenario())


if __name__ == "__main__":
    unittest.main()
