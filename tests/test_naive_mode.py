import json
import unittest
from pathlib import Path
from types import SimpleNamespace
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


class NaiveModeToggle(unittest.IsolatedAsyncioTestCase):

    async def toggle(self, env, **args):
        from test_use import Harness
        with patch.dict("os.environ", {"SKYRIM_USE_NAIVE": env}):
            harness = Harness()
        self.addCleanup(harness.timelines.cleanup)
        return json.loads(await harness.text("naive_mode", **args)), harness

    async def test_a_runtime_switch_can_be_turned_off_again(self):
        on, harness = await self.toggle("", on=True)
        self.assertTrue(on["enabled"] and not on["locked"])
        off = json.loads(await harness.text("naive_mode", on=False))
        self.assertFalse(off["enabled"])
        await harness.server.player_mode.stop_monitor()

    async def test_a_server_started_with_the_env_var_refuses_to_turn_it_off(self):
        state, harness = await self.toggle("1")
        self.assertTrue(state["enabled"] and state["locked"])
        with self.assertRaisesRegex(Exception, "enforced at launch"):
            await harness.text("naive_mode", on=False)
        self.assertTrue(json.loads(await harness.text("naive_mode"))["enabled"])
        await harness.server.player_mode.stop_monitor()


class VanillaRouteTests(unittest.IsolatedAsyncioTestCase):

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


if __name__ == "__main__":
    unittest.main()
