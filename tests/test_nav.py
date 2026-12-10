import asyncio
import json
import time
import unittest
from unittest.mock import patch

from skyrim_devtools.use import combat, flows, places, player_mode
from support import Base, NPC


class Doors(unittest.TestCase):

    def test_matches_names_in_any_order_and_prefers_the_exact_cell(self):
        dest = {"cell": "Hall of Attainment", "cellEditorID": "WinterholdHallofAttainment"}
        self.assertEqual(places.name_matches("hall of attainment", dest), 3)
        self.assertEqual(places.name_matches("Attainment", dest), 1)
        self.assertEqual(places.name_matches("attainment hall", dest), 1)
        self.assertEqual(places.name_matches("Arcanaeum", dest), 0)

    def test_best_door_picks_the_exact_one_over_a_nearer_partial(self):
        doors = [{"door": "A", "dest": {"cell": "Hall of Attainment Cellar"}, "distance": 10},
                 {"door": "B", "dest": {"cell": "Hall of Attainment"}, "distance": 900}]
        self.assertEqual(places.best_door(doors, "Hall of Attainment")["door"], "B")


class GoToLocationArea(unittest.IsolatedAsyncioTestCase):

    def test_area_parsing(self):
        self.assertEqual(places.split_area("Frozen Hearth in Winterhold"), ("Frozen Hearth", "Winterhold"))
        self.assertEqual(places.split_area("Frozen Hearth"), ("Frozen Hearth", "Winterhold"))
        self.assertEqual(places.split_area("Some Cell", "Riften"), ("Some Cell", "Riften"))
        self.assertEqual(places.split_area("Hall of Attainment"), ("Hall of Attainment", None))


class ClearTheWay(unittest.TestCase):

    def test_stall_detection(self):
        self.assertTrue(combat.approach_stalled([500, 498, 497]))
        self.assertFalse(combat.approach_stalled([500, 400, 300]))
        self.assertFalse(combat.approach_stalled([500, 499]))

    def test_picks_the_closed_door_toward_the_target(self):
        doors = [{"refID": "A", "pos": [0, 200, 0], "open": True}, {"refID": "B", "pos": [300, 0, 0]},
                 {"refID": "C", "pos": [-300, 0, 0]}, {"refID": "D", "pos": [200, 0, 0], "locked": True},
                 {"refID": "E", "pos": [100, 0, 0], "loadDoor": True}]
        door = combat.pick_blocking_door([0, 0, 0], [900, 0, 0], doors)
        self.assertEqual(door["refID"], "B")
        self.assertIsNone(combat.pick_blocking_door([0, 0, 0], [900, 0, 0], doors[3:]))


class CombatNoTeleport(unittest.IsolatedAsyncioTestCase):

    async def test_take_door_reports_combat_and_never_teleports(self):
        calls = []

        async def native(method, **params):
            calls.append(method)
            if method == "Player.state":
                return {"cell": {"formID": "1"}, "pos": [0, 0, 0], "inCombat": True}
            if method == "Combat.state":
                return {"hostiles": [{"refID": "000E1", "name": "Draugr", "distance": 300, "health": {"pct": 100}}],
                        "hostileTotal": 1, "player": {"health": {"pct": 80}}}
            return {}

        async def walk(*a, **k):
            return {"ok": False, "reason": "combat", "navigation": {"state": "failed", "reason": "combat"}}

        import time
        with patch("skyrim_devtools.use.flows.walk_to_goal", walk):
            out = await places.take_door(native, object(), "000AAAAA", time.monotonic() + 30)
        self.assertEqual(out["reason"], "combat")
        self.assertEqual(out["combat"]["hostiles"][0]["name"], "Draugr")
        self.assertNotIn("Player.teleport", calls)
        self.assertNotIn("Ref.activate", calls)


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
        real_sleep = asyncio.sleep

        async def fast(delay, *args):
            return await real_sleep(0, *args)
        with patch("skyrim_devtools.use.flows.walk_to_goal", walk), patch.object(places, "input_ready", return_value=True),                 patch("asyncio.sleep", fast):
            await places.take_door(native, manager, "000AAAAA", time.monotonic() + 3)
        self.assertNotIn("Player.teleport", calls)
        self.assertIn("Ref.activate", calls)


class TravelNoSilentReload(Base):

    FAR = {"refID": "00012345", "type": "object", "pos": [1, 2, 3], "sameSpace": False, "loaded": False,
           "cell": {"formID": "00000AAA", "editorID": "", "name": "", "interior": False}}

    async def test_far_unloaded_exterior_is_refused_before_moving(self):
        self.methods("Ref.get", "Player.teleport")
        self.socket.playable = True
        self.socket.results["Ref.get"] = self.FAR
        reply = await self.tool("travel_to_ref", ref_id="00012345")
        self.assertEqual(reply["reason"], "far-exterior-target")
        self.assertEqual(self.called("Player.teleport"), [])

    async def test_a_save_load_during_the_trip_is_reported_not_hidden(self):
        self.methods("Ref.get", "Player.teleport", "Player.state")
        self.socket.playable = True
        near = {**self.FAR, "sameSpace": True}
        self.socket.results["Ref.get"] = near
        self.socket.results["Player.state"] = {"cell": {"formID": "00000BBB"}, "pos": [0, 0, 0]}
        real = self.socket.send

        async def send(text):
            if json.loads(text)["method"] == "Player.teleport":
                self.socket.epoch += 1  # the game loads a save (the player died)
            await real(text)
        self.socket.send = send
        reply = await self.tool("travel_to_ref", ref_id="00012345", timeout_s=3)
        self.assertEqual(reply["reason"], "save-reloaded")
        self.assertEqual(reply["loadEpochAfter"], reply["loadEpochBefore"] + 1)
        self.assertIn("player dies", reply["hint"])


class TravelToInteriorNpc(Base):
    async def test_enters_cell_before_reading_actual_position_and_rejects_lower_floor(self):
        cell = {**NPC["cell"], "interior": True}
        npc = {**NPC, "cell": cell, "pos": [405, 600, 280]}
        self.methods("World.findActors", "Ref.get", "Player.teleport", "Player.state", "Nav.plan", "Dialogue.state")
        self.socket.results.update({
            "Ref.get": {**npc, "pos": [0, 0, 0], "loaded": False},
            "Player.state": {"cell": {"formID": "00000AAA"}, "pos": [0, 0, 0]},
            "Dialogue.state": {"open": False},
        })

        async def enter(native, manager, destination, timeout_s):
            self.assertEqual(destination, cell)
            self.socket.results["Ref.get"] = npc
            self.socket.results["Player.state"] = {"cell": cell, "pos": [800, 600, 280]}
            return {"ok": True}

        send = self.socket.send

        async def respond(raw):
            request = json.loads(raw)
            params = request.get("params", {})
            if request["method"] == "Nav.plan":
                self.assertEqual(params["from"], npc["pos"])
                first = not self.called("Nav.plan")
                self.socket.results["Nav.plan"] = {"complete": True, "goalOnMesh": True, "length": 150,
                    "goalLevelZ": 35 if first else 280, "points": [[params["x"], params["y"], params["z"]]]}
            if request["method"] == "Player.teleport":
                self.socket.results["Player.state"] = {"cell": cell, "pos": [params["x"], params["y"], params["z"]]}
            await send(raw)

        self.socket.send = respond
        with patch.object(flows, "enter_cell", enter):
            result = await self.tool("travel_to_npc", npc=NPC["refID"], mode="teleport", offset=400)
        self.assertTrue(result["ok"], result)
        self.assertEqual(len(self.called("Nav.plan")), 2)
        self.assertEqual([params["z"] for params in self.called("Player.teleport")], [300])
        self.assertLess(result["distance"], 160)


class WalkToMarker(Base):

    async def test_a_marker_in_another_cell_with_no_door_is_refused(self):
        self.methods("Quest.targets", "Nav.nearby", "Ref.get", "Nav.goto", "Nav.status", "Nav.cancel")
        self.socket.playable = True
        self.socket.results["Player.state"] = {"pos": [0, 0, 0], "cell": "Courtyard"}
        marker = {"refID": "000A0009", "sameSpace": False, "cell": "Hall of Attainment", "interior": True}
        self.socket.results["Quest.targets"] = {"targets": [{"quest": "MG01", "tracked": True, "text": "Meet",
                                                             "target": marker, "tracking": marker}]}
        self.socket.results["Nav.nearby"] = {"refs": []}
        reply = await self.tool("walk_to_quest_marker")
        self.assertEqual(reply["reason"], "marker-in-another-cell")
        self.assertEqual(self.called("Nav.goto"), [])


class NavFallbacks(unittest.TestCase):

    def test_ladder_hint(self):
        hint = places.ladder_hint({"state": "failed", "stuck": {"blockers": ["Ladder 00055DA5"]}}, {"refID": "0010F73A"})
        self.assertIn("travel_to_ref 0010F73A", hint)
        self.assertIsNone(places.ladder_hint({"state": "failed", "reason": "timeout"}))
        self.assertIsNotNone(places.ladder_hint({"state": "failed", "reason": "height gap -832"}))

    def test_teleport_refused_across_cells_or_without_navmesh(self):
        here = {"cell": {"formID": "A"}}
        near = {"cell": {"formID": "A"}, "pos": [0, 0, 0]}
        self.assertIsNone(flows.teleport_refusal(here, near, None))
        self.assertIsNone(flows.teleport_refusal(here, near, {"found": True}))
        self.assertEqual(flows.teleport_refusal(here, {**near, "cell": {"formID": "B"}}, None), "target-in-another-cell")
        self.assertEqual(flows.teleport_refusal(here, near, {"found": False, "goalOnMesh": False}), "no-navmesh-point")
        self.assertIsNone(flows.teleport_refusal(here, near, {"found": False, "goalOnMesh": True}))
        self.assertEqual(flows.teleport_refusal(here, {"cell": {"formID": "A"}}, None), "target-has-no-position")

    def test_marker_pick_prefers_named_then_story_objective(self):
        farkas = {"quest": "C00", "text": "Kill the bandit", "tracked": True}
        story = {"quest": "R1_03c", "text": "[VN] Go down to the Midden", "tracked": True}
        untracked = {"quest": "X", "text": "x", "tracked": False}
        chosen, others = player_mode.pick_marker_target([farkas, story, untracked], "")
        self.assertEqual(chosen["quest"], "R1_03c")
        self.assertEqual([o["quest"] for o in others], ["C00"])
        self.assertEqual(player_mode.pick_marker_target([farkas, story], "C00")[0]["quest"], "C00")
        self.assertEqual(player_mode.pick_marker_target([untracked], "")[0]["quest"], "X")
        self.assertEqual(player_mode.pick_marker_target([], "")[0], None)


if __name__ == "__main__":
    unittest.main()
