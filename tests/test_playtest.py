import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from skyrim_devtools.use import playtest, spellcast, story_driver
from test_use import Harness, run
import test_use


class PlaytestHelpers(unittest.IsolatedAsyncioTestCase):

    def test_travel_filter_keeps_errors_and_query_output(self):
        lines = ["GetStage >> 0.00", "Perk Rank >> 1", "GetActorValue: Variable10 >> 0.00",
                 "Could not find location", "reference failed >> invalid"]
        self.assertEqual(playtest.console_output("player.moveto 19", lines), (lines[-2:], 3))
        self.assertEqual(playtest.console_output("getstage Quest", lines), (lines, 0))
        self.assertEqual(playtest.console_output("coc SomeCell", lines, raw=True), (lines, 0))

    def test_cast_resolves_placed_refs_and_reports_ambiguity(self):
        roles = [{"role": "lead", "characterId": "Game.esm|000100", "optional": False}]
        far = {"refID": "00000199", "distance": None, "loaded": False, "busy": False}
        local = {"refID": "FF000100", "distance": 50, "loaded": True, "busy": False}
        self.assertEqual(playtest.choose_cast(roles, {"Game.esm|000100": [far, local]}, {}),
                         ({"Game.esm|000100": "FF000100"}, []))
        chosen, problems = playtest.choose_cast(roles, {"Game.esm|000100": [far, {**far, "refID": "00000198"}]}, {})
        self.assertEqual(chosen, {})
        self.assertEqual(problems[0]["reason"], "ambiguous")

    async def test_wait_game_time_crosses_midnight_and_restores_fractional_timescale(self):
        before = {"day": 8, "hour": 23.9, "daysPassed": 3.99, "timescale": 20.125}
        after = {"day": 9, "hour": 0.05, "daysPassed": 4.001, "timescale": 1000}
        clock = iter([before, after])
        changes = []

        async def native(method, **params):
            if method == "Events.snapshot":
                return {"playable": True, "loadEpoch": 1}
            if method == "Game.time":
                return next(clock)
            changes.append(params["value"])
            return {**after, "timescale": params["value"]}

        manager = SimpleNamespace(session_id="live")
        result = await playtest.game_clock(native, manager)(until_hour=0.05)
        self.assertEqual(changes, [1000, 20.125])
        self.assertTrue(result["ok"])
        self.assertEqual(result["time"]["day"], 9)

    async def test_wait_restores_after_cancellation(self):
        changes = []
        running = asyncio.Event()
        clock = {"day": 8, "hour": 15, "daysPassed": 8, "timescale": 20}

        async def native(method, **params):
            if method == "Events.snapshot":
                return {"playable": True, "loadEpoch": 1}
            if method == "Game.time":
                return clock
            changes.append(params["value"])
            running.set()
            return {**clock, "timescale": params["value"]}

        wait_task = asyncio.create_task(playtest.game_clock(native, SimpleNamespace(session_id="live"))(hours=1))
        await running.wait()
        wait_task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await wait_task
        self.assertEqual(changes, [1000, 20])

    async def test_popup_sweep_uses_here_and_stops_at_unrecognized_confirmation(self):
        here = {"open": True, "text": "Where should the story begin?", "cancellable": True,
                "cancelIndex": 1, "buttons": [{"index": 0, "text": "Here"}, {"index": 1, "text": "Cancel"}]}
        confirmation = {"open": True, "text": "Continue this action?",
                        "buttons": [{"index": 0, "text": "Confirm"}, {"index": 1, "text": "Maybe"}]}
        native = AsyncMock(side_effect=[here, {"text": "Here"}, confirmation])
        result = await playtest.sweep_message_boxes(native, 4)
        self.assertFalse(result["ok"])
        self.assertEqual(result["dismissed"], [{"text": here["text"], "button": "Here"}])
        self.assertEqual(result["blocked"], confirmation)
        self.assertEqual(native.await_args_list[1].kwargs["messageText"], here["text"])

    def test_story_step_waits_for_matching_arrival(self):
        parse = story_driver.step_parser("choose", "example")
        self.assertIsNone(parse("page: debug: next: example 'wrong' -> 'other'"))
        self.assertIsNone(parse("page: debug: choose: example 'one' -> 'two', moving"))
        self.assertIsNone(parse("page: debug: choose: now at 'other'"))
        self.assertEqual(parse("page: debug: choose: now at 'two' (2 choices)"),
                         {"kind": "moved", "from": "one", "beat": "two", "choices": 2})


class PlaytestTools(unittest.IsolatedAsyncioTestCase):

    async def asyncSetUp(self):
        self.harness = Harness()
        await self.harness.text("game_start", save="Fixture")
        self.socket = self.harness.sockets[0]
        self.addAsyncCleanup(self.harness.manager.stop)

    def methods(self, *names):
        self.harness.manager.methods.update({name: {} for name in names})

    async def test_story_start_correlates_a_resolved_version_by_thread_and_cursor(self):
        self.methods("Console.selection")
        with TemporaryDirectory() as folder:
            log = Path(folder) / "OStimVN.log"
            self.harness.manager.config["ostimLog"] = str(log)
            log.write_text("scene start (thread 0, Stand) - script earlier\nshow (scene start)\n", encoding="utf-8")
            commands = []
            send = self.socket.send

            async def respond(raw):
                request = json.loads(raw)
                command = request.get("params", {}).get("command", "")
                if command.startswith("OSVCall start "):
                    commands.append(command)
                    key = command.split()[-1]
                    self.socket.results["Console.execute"] = {"lines": [f"OSVCall: StartScriptNearby({key}) = 0"]}
                    with log.open("a", encoding="utf-8") as handle:
                        handle.write(
                            "scene start (thread 0): metadata [osv:script=example-f,osv:run=new]\n"
                            "scene start (thread 0, Stand) - script example-f\n"
                            "ModEvent OSV_Beat (example-f:intro, 0)\n")
                await send(raw)

            self.socket.send = respond
            for kwargs in ({}, {"version": "example-f"}, {"variant": "f"}):
                result = json.loads(await self.harness.text("osv_story", story="example", timeout_s=0.1, **kwargs))
                self.assertTrue(result["ok"], result)
                self.assertEqual((result["story"], result["version"], result["beat"]), ("example", "example-f", "intro"))
            self.assertEqual(commands, ["OSVCall start example", "OSVCall start example-f", "OSVCall start example-f"])

    async def test_camera_releases_cinematic_before_orbit_and_resumes_after_external_exit(self):
        self.methods("Camera.state", "Camera.cinematic", "Camera.orbit", "Camera.restore")
        self.socket.results["Camera.state"] = {"orbit": False}
        self.socket.results["Camera.cinematic"] = [
            {"available": True, "value": True},   # active before the orbit
            {"available": True, "value": -1},     # ordinary player scene, no watched thread
            {"available": True},                  # stop
            {"available": True, "value": False},  # released
            {"available": True, "value": False},  # still off after external exit
            {"available": True},                  # start
            {"available": True, "value": True},   # resumed
        ]
        self.socket.results["Camera.orbit"] = {"ok": True, "following": False}
        self.socket.results["Camera.restore"] = {"restored": True, "changed": False, "mode": "thirdPerson"}
        orbit = json.loads(await self.harness.text("camera_orbit", ref_id="14", follow=False))
        first = json.loads(await self.harness.text("camera_restore"))
        second = json.loads(await self.harness.text("camera_restore"))
        self.assertFalse(orbit["following"])
        self.assertTrue(first["cinematicResumed"])
        self.assertEqual(second, {"restored": True, "changed": False, "mode": "thirdPerson"})
        camera_calls = [(name, args.get("action")) for name, args in self.socket.calls if name.startswith("Camera.")]
        self.assertEqual(camera_calls, [
            ("Camera.state", None), ("Camera.cinematic", "active"), ("Camera.cinematic", "watched"),
            ("Camera.cinematic", "stop"), ("Camera.cinematic", "active"), ("Camera.orbit", None),
            ("Camera.restore", None), ("Camera.cinematic", "active"), ("Camera.cinematic", "resume"),
            ("Camera.cinematic", "active"), ("Camera.restore", None),
        ])

    async def test_close_menu_without_name_pins_the_top_menu_and_does_nothing_when_empty(self):
        self.methods("UI.topMenu", "UI.closeMenu")
        self.socket.results["UI.topMenu"] = [{"menu": "InventoryMenu"}, {"menu": None}]
        self.socket.results["UI.closeMenu"] = {"menu": "InventoryMenu", "open": False, "changed": True}
        result = json.loads(await self.harness.text("close_menu"))
        empty = json.loads(await self.harness.text("close_menu"))
        self.assertTrue(result["changed"])
        self.assertFalse(empty["changed"])
        self.assertEqual([args for method, args in self.socket.calls if method == "UI.closeMenu"],
                         [{"name": "InventoryMenu", "wait": True, "topOnly": True}])

    async def test_story_routes_choices_from_a_decision_through_end(self):
        self.socket.results["Console.execute"] = [
            {"lines": ["OSVCall: playing: 'example' (story 'example')"]},
            {"lines": ["page: debug: next: ignored (example at 'first', 3 choices: use choose <i>)"]},
            {"lines": ["page: debug: choose: example 'first' -> 'second', moving",
                       "page: debug: choose: still moving after 20 s",
                       "ModEvent OSV_Beat (example:second, 0)"]},
            {"lines": ["page: debug: next: ignored (example at 'second', 2 choices: use choose <i>)"]},
            {"lines": ["page: debug: choose: example 'second' -> 'last'"]},
            {"lines": ["page: debug: next: the script ended at 'last'"]},
        ]
        reply = json.loads(await self.harness.text("osv_story", choices=["2", 1]))
        self.assertTrue(reply["ok"], reply)
        self.assertTrue(reply["ended"])
        self.assertEqual(reply["choicesUsed"], 2)
        self.assertEqual([step["op"] for step in reply["trail"]], ["next", "choose 2", "next", "choose 1", "next"])

    async def test_no_story_running_answers_at_once_unless_a_wait_is_asked_for(self):
        self.socket.results["Console.execute"] = {"lines": ["OSVCall: playing: ''"]}
        began = time.monotonic()
        reply = json.loads(await self.harness.text("osv_story"))
        self.assertLess(time.monotonic() - began, 5)
        self.assertFalse(reply["ok"])
        self.assertEqual(reply["reason"], "no-story-running")

    async def test_story_stops_before_sending_an_out_of_range_choice(self):
        self.socket.results["Console.execute"] = [
            {"lines": ["OSVCall: playing: 'example' (story 'example')"]},
            {"lines": ["page: debug: next: example 'start' -> 'decision' (2 choices)"]},
        ]
        reply = json.loads(await self.harness.text("osv_story", choices=[2]))
        self.assertEqual(reply["reason"], "choice-out-of-range")
        self.assertEqual(reply["choicesUsed"], 0)
        self.assertEqual([step["op"] for step in reply["trail"]], ["next"])

    async def test_pause_on_fx_waits_for_transition_and_sends_no_extra_next(self):
        self.socket.results["Console.execute"] = [
            {"lines": ["OSVCall: playing: 'example' (story 'example')"]},
            {"lines": ["page: debug: next: example 'start' -> 'fx_light_off', moving",
                       "ModEvent OSV_Beat (example:fx_light_off, 0)"]},
        ]
        reply = json.loads(await self.harness.text("osv_story", pause_on_fx=True, until_beat="later"))
        self.assertTrue(reply["ok"], reply)
        self.assertEqual((reply["stoppedAt"], reply["beat"]), ("fx", "fx_light_off"))
        commands = [args["command"] for method, args in self.socket.calls if method == "Console.execute"]
        self.assertEqual(commands, ["OSVCall playing", "OSVCall next"])

    async def test_empty_story_steps_report_no_visible_choice_without_advancing(self):
        self.methods("VN.overlay")
        self.socket.results["Console.execute"] = {"lines": ["OSVCall: playing: 'example'"]}
        self.socket.results["VN.overlay"] = {"open": True, "choices": []}
        reply = json.loads(await self.harness.text("osv_story", steps=[]))
        self.assertEqual(reply["reason"], "no-choice-showing")
        self.assertEqual(reply["trail"], [])
        commands = [args["command"] for method, args in self.socket.calls if method == "Console.execute"]
        self.assertEqual(commands, ["OSVCall playing"])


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


class ToolFlows(unittest.TestCase):

    def setUp(self):
        self.saved = list(test_use.METHODS)

    def tearDown(self):
        test_use.METHODS[:] = self.saved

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
                if request["method"] == "Magic.castAt" and request["params"].get("offsetZ") == 40:
                    h.manager._on_event({"type": "hit", "seq": 1, "epoch": 1, "data": {
                        "aggressor": {"id": "00000014"}, "target": {"id": "00051190"}, "source": {"id": "00012FD0"}}})
            socket.send = send
            try:
                result = json.loads(await h.text("cast_spell", spell="Firebolt", target="00051190", timeout_s=1))
            finally:
                spellcast.asyncio.sleep = original_sleep
            self.assertTrue(result["ok"])
            self.assertEqual(result["via"], "papyrus")
            # the first engine cast (aimed at the middle) clips something; the next one, aimed higher, lands
            self.assertEqual([a["mode"] for a in result["attempts"]], ["input", "papyrus", "papyrus"])
            self.assertEqual([a.get("offsetZ") for a in result["attempts"][1:]], [0, 40])
            self.assertFalse(result["attempts"][0]["hitTarget"])
            self.assertFalse(result["attempts"][1]["hitTarget"])
            self.assertTrue(result["attempts"][2]["hitTarget"])
            await h.text("game_stop")
        run(scenario())


if __name__ == "__main__":
    unittest.main()
