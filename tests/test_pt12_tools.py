import asyncio
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from skyrim_devtools.use import playtest, story_driver
from test_use import Harness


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

    async def test_dialogue_ref_id_alias_and_unknown_argument_diagnostic(self):
        self.socket.results["Dialogue.state"] = {"open": False}
        self.socket.results["Dialogue.start"] = {"opened": True, "refId": "0001C19F"}
        result = json.loads(await self.harness.text("dialogue_start", refId="0X1c19f"))
        self.assertTrue(result["opened"])
        self.assertIn(("Dialogue.start", {"refID": "0001C19F"}), self.socket.calls)
        with self.assertRaisesRegex(Exception, "Valid arguments: operation, key, value"):
            await self.harness.text("osv_call", op="flag", key="example")

    async def test_setup_moves_placed_cast_then_clears_selection_and_sets_flags(self):
        self.methods("World.actorRefs", "Console.selection", "Actor.moveTo", "Actor.releaseHolds",
                     "Ref.get", "Dialogue.ready", "World.findActors", "Quest.get")
        cast = "Skyrim.esm|012345"
        placed = "00012346"
        cell = {"formID": "00000BB3"}
        position = {"cell": cell, "pos": [1, 2, 3]}
        moved_actor = {"refID": placed, "cell": cell, "pos": [1, 2, 23]}
        quest = {"formID": "FE000800"}
        catalog = {"example": {"cast": {"player": {}, "partner": {"id": cast}}}}
        self.harness.manager.config["ostimWebPort"] = 8790
        self.socket.results.update({
            "World.actorRefs": {cast: [{"refID": placed, "distance": None, "loaded": False, "busy": False}]},
            "World.findActors": {"refs": [{**moved_actor, "exact": True, "loaded": False}]},
            "Console.selection": {"refID": "00000014"},
            "Player.state": [{"sex": "male"}, {"sex": "female"}, position],
            "Actor.moveTo": {**position, "held": True},
            "Ref.get": moved_actor,
            "Dialogue.ready": {"ready": True},
            "Quest.get": [{**quest, "stage": 0}, {**quest, "stage": 10}],
            "Console.execute": [{"lines": []}, {"lines": []}, {"lines": []},
                                {"lines": ["OSVCall: flag example.flag = 1"]}],
        })
        with patch("skyrim_devtools.use.ostim.web_read", return_value=catalog):
            result = json.loads(await self.harness.text("osv_setup", story="example", sex="female",
                                                        npcs=["Faralda"], stages={"MQ101": 10},
                                                        flags={"example.flag": 1}))
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["moved"][cast]["arrived"])
        self.assertTrue(result["moved"]["Faralda"]["held"])
        self.assertEqual(result["moved"][cast]["distance"], 20)
        self.assertEqual(result["flags"], {"example.flag": 1})
        commands = [params for method, params in self.socket.calls if method == "Console.execute"]
        self.assertEqual([params["command"] for params in commands],
                         ["player.sexchange", "setstage FE000800 10", "prid 14", "OSVCall flag example.flag 1"])
        moves = [params for method, params in self.socket.calls if method == "Actor.moveTo"]
        self.assertEqual(moves, [{"refID": placed, "destinationID": "00000014", "hold": True,
                                  "loadEpoch": self.socket.epoch}])

    async def test_quick_state_combines_native_and_optional_flag_reads(self):
        self.methods("Game.time", "Console.selection", "UI.messageBox")
        self.socket.results.update({
            "Player.state": {"sex": "female", "cell": {"formID": "00011234"},
                             "locationChain": [{"formID": "00076F3A"}, {"formID": "0001676B"}]},
            "Game.time": {"day": 9, "hour": 6},
            "Console.selection": {"refID": "00000014"},
            "UI.messageBox": {"open": True, "text": "Example"},
            "Console.execute": {"lines": ["OSVCall: flag example.flag = 0"]},
        })
        result = json.loads(await self.harness.text("quick_state", flags=["example.flag"]))
        self.assertEqual(result["locationChain"][-1]["formID"], "0001676B")
        self.assertEqual(result["selectedRef"], "00000014")
        self.assertEqual(result["messageBox"]["text"], "Example")
        self.assertEqual(result["flags"], {"example.flag": 0})

    async def test_story_batches_steps_from_an_active_version(self):
        self.socket.results["Console.execute"] = [
            {"lines": ["OSVCall: playing: 'example-f' (story 'example')"]},
            {"lines": ["page: debug: next: example-f 'start' -> 'decision' (2 choices)"]},
            {"lines": ["page: debug: choose: example-f 'decision' -> 'done'"]},
        ]
        result = json.loads(await self.harness.text("osv_story", steps=["next", "choose 1"], until_beat="done"))
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["beat"], "done")
        self.assertEqual([step["op"] for step in result["trail"]], ["next", "choose 1"])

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

    async def test_story_stops_before_sending_an_out_of_range_choice(self):
        self.socket.results["Console.execute"] = [
            {"lines": ["OSVCall: playing: 'example' (story 'example')"]},
            {"lines": ["page: debug: next: example 'start' -> 'decision' (2 choices)"]},
        ]
        reply = json.loads(await self.harness.text("osv_story", choices=[2]))
        self.assertEqual(reply["reason"], "choice-out-of-range")
        self.assertEqual(reply["choicesUsed"], 0)
        self.assertEqual([step["op"] for step in reply["trail"]], ["next"])

    async def test_story_waits_for_start_prompt_and_retries_first_next_through_a_block(self):
        self.methods("UI.isMenuOpen", "UI.messageBox", "UI.messageBoxSelect", "Actor.releaseHolds")
        prompt = "Where should the story begin?"
        self.socket.results.update({
            "UI.isMenuOpen": [{"open": False}, {"open": False}, {"open": True}, {"open": False}],
            "UI.listMenus": [[{"name": "Tutorial Menu", "open": False}]],
            "UI.messageBox": {"open": True, "text": prompt, "buttons": [{"text": "Here"}]},
            "UI.messageBoxSelect": {"text": "Here"},
            "Actor.releaseHolds": {"released": ["00012346"]},
            "Console.execute": [
                {"lines": ["OSVCall: playing: ''"]},
                {"lines": ["OSVCall: playing: 'example' (story 'example')"]},
                {"lines": []},
                {"lines": ["page: debug: next: ignored (example at 'sequence')"]},
                {"lines": ["page: debug: next: the script ended at 'sequence'"]},
            ],
        })
        with tempfile.TemporaryDirectory() as scratch:
            log = Path(scratch) / "OStimVN.log"
            log.touch()
            self.harness.manager.config["ostimLog"] = str(log)
            with patch.object(story_driver, "FIRST_NEXT_GRACE_S", 0.01):
                reply = json.loads(await self.harness.text("osv_story", choices=[], start_prompt="Here", timeout_s=3))
        self.assertTrue(reply["ended"], reply)
        self.assertEqual(reply["waits"][0]["for"], "active-story")
        self.assertEqual([popup["menu"] for popup in reply["popups"]], ["MessageBoxMenu", "Tutorial Menu"])
        self.assertEqual(reply["trail"][0]["attempts"], 3)
        self.assertEqual(reply["trail"][0]["waitedOn"], ["director-blocked", "first-next-retry"])
        self.assertEqual(reply["released"], {"released": ["00012346"]})

    async def test_setup_rejects_stale_arrival_and_releases_holds(self):
        self.methods("Console.selection", "Actor.moveTo", "Actor.releaseHolds", "World.findActors",
                     "Ref.get", "Dialogue.ready")
        placed = "00012346"
        start = {"cell": {"formID": "00000BB3"}, "pos": [1, 2, 3]}
        self.socket.results.update({
            "Console.selection": {"refID": "00000014"},
            "World.findActors": {"refs": [{**start, "refID": placed, "exact": True, "loaded": False}]},
            "Actor.moveTo": {**start, "held": True},
            "Ref.get": [start, {**start, "pos": [401, 2, 3]}],
            "Dialogue.ready": {"ready": True},
            "Player.state": start,
        })
        reply = json.loads(await self.harness.text("osv_setup", npcs=["Faralda"]))
        self.assertFalse(reply["ok"], reply)
        self.assertEqual(reply["moved"]["Faralda"]["distance"], 400)
        self.assertFalse(reply["moved"]["Faralda"]["arrived"])
        self.assertEqual([name for name, _ in self.socket.calls].count("Actor.releaseHolds"), 2)

    async def test_talk_to_walks_to_an_unloaded_named_actor_and_offers_hud_cursor(self):
        self.methods("World.findActors", "UI.hudHistory", "Nav.goto", "Nav.status", "Nav.cancel",
                     "Dialogue.ready", "Dialogue.close")
        epoch = self.socket.epoch
        ref = "00012346"
        subtitle = {"type": "subtitle", "speaker": "Faralda", "text": "Come back after dark."}
        self.socket.results.update({
            "World.findActors": {"refs": [{"name": "Faralda", "refID": ref, "exact": True, "loaded": False,
                                          "sameSpace": False, "cell": {"formID": "00000B24"}}]},
            "Dialogue.state": {"open": False},
            "Dialogue.ready": {"ready": True},
            "Dialogue.start": {"opened": True},
            "Dialogue.waitIdle": {"status": "topics", "topics": []},
            "Nav.goto": {"id": 8},
            "Nav.status": {"active": False, "last": {"id": 8, "state": "arrived"}},
            "UI.hudHistory": [{"loadEpoch": epoch, "cursor": 20, "entries": []},
                              {"loadEpoch": epoch, "cursor": 21, "entries": [subtitle]}],
        })
        reply = json.loads(await self.harness.text("talk_to", npc="Faralda", close=True))
        self.assertTrue(reply["ok"], reply)
        goal = next(params["goal"] for method, params in self.socket.calls if method == "Nav.goto")
        self.assertEqual(goal, {"refID": ref, "radius": 150})
        hud = json.loads(await self.harness.text("hud_text", since=reply["hudCursor"]))
        self.assertEqual(hud["entries"], [subtitle])
        self.assertEqual(hud["cursor"]["seq"], 21)
        self.assertIn(("UI.hudHistory", {"mark": False, "since": 20, "limit": 50}), self.socket.calls)

    async def test_vn_pick_passes_the_optional_occurrence(self):
        self.methods("VN.overlay")
        self.socket.results["VN.overlay"] = {"ok": True, "choice": "Stay", "ordinal": 2}
        await self.harness.text("vn_pick", text="Stay")
        await self.harness.text("vn_pick", text="Stay", ordinal=2)
        self.assertIn(("VN.overlay", {"action": "pick", "text": "Stay"}), self.socket.calls)
        self.assertIn(("VN.overlay", {"action": "pick", "text": "Stay", "ordinal": 2}), self.socket.calls)

    async def test_sleep_walks_into_the_requested_cell_and_lists_unusable_beds(self):
        self.methods("Sleep.beds", "Sleep.activate", "Nav.goto", "Nav.status", "Nav.cancel")
        self.socket.results.update({
            "Nav.goto": {"id": 7},
            "Nav.status": {"active": False, "last": {"id": 7, "state": "arrived"}},
            "Sleep.beds": {"beds": [
                {"refID": "00000200", "distance": 60, "usable": True},
                {"refID": "00000100", "distance": 40, "usable": True},
                {"refID": "00000090", "distance": 20, "usable": False, "reason": "bed-owned"},
            ]},
            "Sleep.activate": {"activated": False, "reason": "bed-occupied"},
        })
        reply = json.loads(await self.harness.text("sleep_in_bed", hours=8, cell="WinterholdCollegeHallOfCountenance"))
        self.assertEqual(reply["reason"], "no-usable-bed")
        self.assertEqual([bed["refID"] for bed in reply["candidates"]], ["00000100", "00000200", "00000090"])
        self.assertEqual(reply["candidates"][-1]["reason"], "bed-owned")
        actions = [method for method, _ in self.socket.calls]
        self.assertLess(actions.index("Nav.goto"), actions.index("Sleep.beds"))

    async def test_actor_death_requires_confirmation_and_checks_the_engine(self):
        self.methods("Actor.testDeath", "World.findActors", "Ref.get")
        ref = "00012346"
        self.socket.results.update({
            "World.findActors": {"refs": [{"refID": ref, "exact": True, "loaded": True}]},
            "Actor.testDeath": {"ok": False, "dead": False},
            "Ref.get": {"dead": True},
        })
        with self.assertRaisesRegex(Exception, "test_save=true"):
            await self.harness.text("actor_test_death", npc="Brelyna", test_save=False)
        reply = json.loads(await self.harness.text("actor_test_death", npc="Brelyna", test_save=True))
        self.assertTrue(reply["dead"] and reply["ok"], reply)
        self.assertEqual([name for name, _ in self.socket.calls].count("Actor.testDeath"), 1)

    async def test_quest_call_routes_editor_and_hex_ids(self):
        self.methods("Quest.call")
        self.socket.results["Quest.call"] = {"value": None}
        kwargs = {"script": "GO_HelperScript", "function": "DumpCollegeBooking", "args": [184942613]}
        for quest in ("GO_Helper", "0Xfe012800"):
            self.assertEqual(json.loads(await self.harness.text("quest_call", quest=quest, **kwargs)), {"value": None})
        self.assertIn(("Quest.call", {"editorID": "GO_Helper", **kwargs}), self.socket.calls)
        self.assertIn(("Quest.call", {"formID": "FE012800", **kwargs}), self.socket.calls)

    async def test_bed_sleep_tries_a_second_bed_and_returns_the_reported_wake(self):
        self.methods("Sleep.beds", "Sleep.activate", "Sleep.state", "Sleep.confirm", "Game.time",
                     "Nav.goto", "Nav.status", "Nav.cancel")
        epoch = self.socket.epoch
        self.socket.results.update({
            "Sleep.beds": {"beds": [
                {"refID": "00000100", "distance": 40, "usable": True},
                {"refID": "00000200", "distance": 150, "usable": True},
            ]},
            "Sleep.activate": [{"activated": False, "reason": "bed-occupied"}, {"activated": True}],
            "Nav.goto": {"id": 17},
            "Nav.status": {"active": False, "last": {"id": 17, "state": "arrived"}},
            "Sleep.state": [
                {"open": True, "sleeping": True, "messageBox": False, "wakeSerial": 7, "loadEpoch": epoch},
                {"open": False, "wakeSerial": 8, "interrupted": False, "loadEpoch": epoch},
            ],
            "Sleep.confirm": {"wakeSerial": 7},
            "Game.time": [{"hour": 22, "daysPassed": 8.916667}, {"hour": 7, "daysPassed": 9.291667}],
        })
        reply = json.loads(await self.harness.text("sleep_in_bed", hours=9))
        self.assertTrue(reply["ok"], reply)
        self.assertEqual(reply["refID"], "00000200")
        self.assertEqual(reply["attempts"][0]["reason"], "bed-occupied")
        self.assertEqual(reply["advancedHours"], 9)
        self.assertEqual(reply["wakeTime"]["hour"], 7)
        self.assertIn(("Sleep.confirm", {"hours": 9, "loadEpoch": epoch}), self.socket.calls)

    async def test_bed_sleep_never_confirms_the_wait_menu(self):
        self.methods("Sleep.beds", "Sleep.activate", "Sleep.state", "Sleep.confirm")
        epoch = self.socket.epoch
        self.socket.results.update({
            "Sleep.beds": {"beds": [{"refID": "00024B7C", "distance": 40, "usable": True}]},
            "Sleep.activate": {"activated": True},
            "Sleep.state": {"open": True, "sleeping": False, "messageBox": False, "loadEpoch": epoch},
        })
        reply = json.loads(await self.harness.text("sleep_in_bed", ref="24b7c", hours=9))
        self.assertEqual(reply["reason"], "sleep-menu-blocked")
        self.assertIn(("Sleep.beds", {"refID": "00024B7C", "loadEpoch": epoch}), self.socket.calls)
        self.assertNotIn("Sleep.confirm", [method for method, _ in self.socket.calls])
