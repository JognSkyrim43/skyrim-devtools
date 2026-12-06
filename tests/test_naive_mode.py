import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from skyrim_devtools.use import player_mode, vanilla
from skyrim_devtools.use.manager import GameError


class GuardTests(unittest.TestCase):
    def test_naive_refuses_bypasses(self):
        guard = player_mode.PlayerMode(SimpleNamespace(directory=Path("."), path=Path("test.jsonl")), enabled=True)
        for name, args in [
            ("console", {"command": "setstage MG02 200"}),
            ("rpc_call", {"method": "Console.execute"}),
            ("quest_get", {"editor_id": "MG02"}),
            ("quest_check", {"quest": "MG02", "set_stage": 200}),
            ("game_start", {"setup": ["tgm"]}),
            ("wait_for", {"method": "Quest.get"}),
            ("press_key", {"key": "Grave"}),
            ("press_key", {"key": "41"}),
            ("open_menu", {"name": "Console"}),
            ("travel_to_ref", {"ref_id": "14"}),
            ("activate", {"force": True}),
            ("nav_goto", {"goal": {"questTarget": "MG02"}}),
            ("dialogue_wait", {"after_quest": {"stage": 200}}),
            ("osv_story", {}),
        ]:
            with self.subTest(name=name, args=args), self.assertRaisesRegex(GameError, "naive mode"):
                guard.check(name, args)
        for name in ("journal_read", "vanilla_advance", "wait_hours", "sleep_in_bed", "vn_pick", "walk_to_quest_marker"):
            guard.check(name, {})
        guard.check("press_control", {"name": "Quick Map"})
        guard.check("nav_goto", {"goal": {"refID": "1234"}})

    def test_dawn_after_sleep(self):
        for hour, expected in [(0, 6), (5.9, 1), (6, 24), (6.2, 24), (22, 8), (23.5, 7)]:
            self.assertEqual(player_mode.hours_to_dawn(hour), expected)


class WaitTests(unittest.IsolatedAsyncioTestCase):
    async def test_wait_uses_menu_and_clock(self):
        menu = {"open": True, "sleeping": False, "messageBox": False, "loadEpoch": 9}
        calls = []
        async def native(method, **kwargs):
            calls.append((method, kwargs))
            if method == "Events.snapshot":
                return {"playable": True, "loadEpoch": 9, "menus": []}
            if method == "Game.time":
                return {"daysPassed": 10.125 if "Sleep.confirm" in [name for name, _ in calls] else 10}
            if method == "Sleep.state":
                opened = "Sleep.confirm" not in [name for name, _ in calls]
                return {**menu, "open": opened}
            return {}

        with patch.object(player_mode, "input_ready", return_value=True), patch.object(player_mode.asyncio, "sleep"):
            result = await player_mode.use_wait_menu(native, SimpleNamespace(session_id="test"), 3, 10)
        self.assertTrue(result["ok"])
        self.assertEqual(result["advancedHours"], 3)
        self.assertIn(("Input.control", {"name": "Wait", "retry_on_disconnect": False}), calls)
        self.assertIn(("Sleep.confirm", {"hours": 3, "sleeping": False, "loadEpoch": 9,
                                        "retry_on_disconnect": False}), calls)

    async def test_rest_preserves_popup_and_cursor_history(self):
        native = AsyncMock(side_effect=[
            {"cursor": 25, "loadEpoch": 2}, {"loadEpoch": 2, "entries": [
                {"type": "notification", "text": "Letter added"}, {"type": "subtitle", "text": "Hello"}]},
            {"open": True, "text": "Continue?"},
        ])
        action = AsyncMock(return_value={"ok": True})
        result = await player_mode.rest_evidence(native, action)
        self.assertEqual(result["notifications"], [{"type": "notification", "text": "Letter added"}])
        self.assertEqual(result["popup"]["text"], "Continue?")
        self.assertEqual(native.await_args_list[1].kwargs["since"], 25)


class VanillaRouteTests(unittest.IsolatedAsyncioTestCase):
    async def test_audited_milestones(self):
        for quest, start, target, expected in [
            ("MG02", 10, "done", [20, 25, 30, 40, 50, 60, 70, 200]),
            ("MG03", 20, 60, [30, 60]),
            ("MG04", 10, "done", [15, 20, 30, 40, 50, 200]),
            ("MG05", 20, "done", [25, 30, 40, 50, 200]),
        ]:
            with self.subTest(quest=quest):
                observed = start
                item_stages = []
                encounter = []
                forced = []
                async def native(method, **kw):
                    nonlocal observed
                    if method == "Events.snapshot":
                        return {"loadEpoch": 1}
                    if method == "Form.get":
                        return {"interior": True}
                    if method == "World.centerOnCell":
                        return {"destination": {"interior": True}}
                    if method == "Vanilla.routeState":
                        return {"stage": observed, "running": True}
                    if method == "Vanilla.routeCollect":
                        item_stages.append(observed)
                        return {"items": []}
                    if method == "Ref.get":
                        self.assertEqual(kw["refID"], vanilla.CONTAINMENT_TOWN_ANCHOR)
                        return {"cell": {"formID": "00001F2F"}, "pos": [1, 2, 3]}
                    if method == "Player.teleport":
                        self.assertEqual(kw["refID"], vanilla.CONTAINMENT_TOWN_ANCHOR)
                        encounter.append("arrive")
                        return {}
                    if method == "Vanilla.resolveContainment":
                        self.assertEqual(observed, 40)
                        self.assertEqual(encounter, ["arrive"])
                        encounter.append("resolve")
                        observed = 50
                        return {"creatures": 10}
                    if method == "Vanilla.routeStage":
                        forced.append(kw["stage"])
                        self.assertEqual(kw["expectedStage"], observed)
                        self.assertFalse(kw["retry_on_disconnect"])
                        observed = kw["stage"]
                        return {"stage": observed}
                    self.fail(method)
                with tempfile.TemporaryDirectory() as tmp:
                    player = player_mode.PlayerMode(SimpleNamespace(directory=Path(tmp), path=Path("test.jsonl")))
                    with patch.object(vanilla.flows, "wait_for_arrival", new_callable=AsyncMock) as arrival, \
                            patch.object(vanilla.asyncio, "sleep"):
                        arrival.return_value = {"ok": True}
                        result = await vanilla.advance(native, SimpleNamespace(session_id="one"), player, quest, target)
                    evidence = [json.loads(line) for line in player.transcript.read_text(encoding="utf-8").splitlines()]
                self.assertTrue(result["ok"])
                self.assertEqual(result["stages"], expected)
                self.assertEqual(item_stages, [30] if quest in {"MG02", "MG03"} else [])
                if quest == "MG05":
                    self.assertNotIn(50, forced)
                    self.assertEqual(encounter, ["arrive", "resolve"])
                    self.assertEqual(result["encounter"]["creatures"], 10)
                self.assertEqual(evidence[1]["data"]["planned"], expected)
                self.assertEqual([e["data"]["to"] for e in evidence if e["type"] == "vanilla-stage"], expected)

    async def test_containment_stalls_if_vanilla_never_credits_deaths(self):
        native = AsyncMock(side_effect=[
            {"cell": {"formID": "00001F2F"}, "pos": [1, 2, 3]}, {}, {"creatures": 10}
        ])
        state = AsyncMock(return_value={"stage": 40})
        with patch.object(vanilla.flows, "wait_for_arrival", new_callable=AsyncMock) as arrival, \
                patch.object(vanilla.time, "monotonic", side_effect=[0, 21]):
            arrival.return_value = {"ok": True}
            result = await vanilla.resolve_containment(native, None, state, {"quest": "MG05", "loadEpoch": 1})
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "containment-objective-not-completed")

    async def test_custom_quest_cannot_reach_game(self):
        native = AsyncMock()
        player = SimpleNamespace(evidence=AsyncMock())
        with self.assertRaisesRegex(GameError, "No audited vanilla route"):
            await vanilla.advance(native, None, player, "OSVGuildCollege", "done")
        native.assert_not_awaited()
        player.evidence.assert_awaited_once()

