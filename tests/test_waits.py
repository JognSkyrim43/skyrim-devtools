import json
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from skyrim_devtools.use import flows
from skyrim_devtools.use.server import hour_window_offset
from support import Base, NPC


class IdleTracking(unittest.TestCase):

    def test_idle_grows_while_still_and_a_stage_change_restarts_it(self):
        idle = flows.IdleTracker()
        self.assertEqual(idle.update([0, 0, 0], 0.0), 0.0)
        self.assertEqual(idle.update([10, 0, 0], 30.0), 30.0)
        self.assertEqual(idle.update([10, 0, 0], 40.0, stage_changed=True), 0.0)
        self.assertEqual(idle.update([15, 0, 0], 50.0), 10.0)

    def test_moving_resets(self):
        idle = flows.IdleTracker()
        idle.update([0, 0, 0], 0.0)
        self.assertEqual(idle.update([200, 0, 0], 20.0), 0.0)

    def test_quest_event_matches_editor_id_or_hex(self):
        self.assertTrue(flows.quest_event_is({"quest": {"editorID": "MG01", "formID": "0001A2B3"}}, "mg01"))
        self.assertTrue(flows.quest_event_is({"quest": "0001A2B3"}, "0x0001a2b3"))
        self.assertFalse(flows.quest_event_is({"quest": {"editorID": "MG02"}}, "MG01"))


class FollowNpc(Base):

    def setup_follow(self):
        self.methods("Nav.goto", "Nav.status", "Nav.cancel", "World.findActors", "Ref.get")
        self.socket.results.update({
            "Ref.get": NPC,
            "Player.state": {"pos": [100, 0, 0], "cell": "Bridge"},
            "Nav.status": {"active": False, "last": None},
            "Nav.goto": {"id": 1}})

    async def test_an_npc_that_pauses_is_not_taken_for_arrived(self):
        self.setup_follow()
        reply = await self.tool("follow_npc", npc="0001C19F", timeout_s=5)
        # still for the whole 5 s but idle_s defaults to 20: keep following until the timeout
        self.assertEqual(reply["reason"], "timeout")
        self.assertTrue(reply["navCleared"])

    async def test_idle_npc_stops_the_follow_after_idle_s(self):
        self.setup_follow()
        clock = {"now": 0.0}
        real = time.monotonic

        def fake():
            clock["now"] += 1.0
            return real() + clock["now"]
        with patch.object(flows, "time", SimpleNamespace(monotonic=fake)):
            reply = await self.tool("follow_npc", npc="0001C19F", timeout_s=900, idle_s=5)
        self.assertEqual(reply["reason"], "npc-stopped")
        self.assertTrue(reply["ok"])


class DoorTravel(Base):

    async def test_door_to_cell_matches_by_editor_id_or_name(self):
        self.methods("Nav.nearby", "Ref.get")
        self.socket.results["Nav.nearby"] = {"refs": [
            {"refID": "000A0001", "name": "Door", "loadDoor": True, "distance": 100},
            {"refID": "000A0002", "name": "Door", "loadDoor": True, "distance": 200},
            {"refID": "000A0003", "name": "Statue", "distance": 50}]}
        infos = {"000A0001": {"destination": {"cellEditorID": "Elsewhere", "cell": "Elsewhere"}},
                 "000A0002": {"destination": {"cellEditorID": "WinterholdCollegeHallOfElements",
                                              "cell": "Hall of the Elements"}}}
        real = self.socket.send

        async def send(text):
            request = json.loads(text)
            if request["method"] == "Ref.get":
                self.socket.results["Ref.get"] = infos[request["params"]["refID"]]
            await real(text)
        self.socket.send = send

        async def native(method, **params):
            return await self.harness.manager.call(method, **params)
        door, scanned = await flows.door_to_cell(native, {"editorID": "x", "name": "Hall of the Elements"})
        self.assertEqual(door, "000A0002")
        self.assertEqual([d["door"] for d in scanned], ["000A0001", "000A0002"])
        none, scanned = await flows.door_to_cell(native, {"name": "Nowhere"})
        self.assertIsNone(none)
        self.assertEqual(scanned[0]["leadsTo"], "Elsewhere")

    async def test_wait_near_gives_up_when_loaded_but_far(self):
        self.methods("Ref.get")
        self.socket.playable = True
        self.socket.results["Ref.get"] = {"pos": [5000, 0, 0]}
        self.socket.results["Player.state"] = {"pos": [0, 0, 0], "cell": "X"}

        async def native(method, **params):
            return await self.harness.manager.call(method, **params)
        clock = {"t": 0.0}
        real = time.monotonic

        def fake():
            clock["t"] += 1.0
            return real() + clock["t"]
        with patch.object(flows, "time", SimpleNamespace(monotonic=fake)):
            began = real()
            arrival = await flows.wait_near(native, self.harness.manager, "0001C19F", 60)
        self.assertEqual(arrival["reason"], "npc-not-here")
        self.assertLess(real() - began, 5)


class Hours(unittest.TestCase):

    def test_window(self):
        self.assertAlmostEqual(hour_window_offset(21.4, 20.2, 4), 1.2)
        self.assertIsNone(hour_window_offset(10, 20.2, 4))
        self.assertIsNone(hour_window_offset(1, 20, 4))     # 5 h past
        self.assertEqual(hour_window_offset(20.2, 20.2, 4), 0)
        self.assertAlmostEqual(hour_window_offset(0.5, 23, 4), 1.5)  # across midnight


class NavResumesAfterCombat(Base):

    async def test_nav_wait_restarts_the_trip_when_the_enemies_are_dead(self):
        self.methods("Nav.goto", "Nav.status", "Combat.state")
        self.socket.results["Nav.goto"] = {"id": 5}
        self.socket.results["Nav.status"] = [
            {"active": False, "last": {"state": "failed", "reason": "combat"}},
            {"active": False, "last": {"state": "arrived"}}]
        self.socket.results["Combat.state"] = {"hostiles": [], "hostileTotal": 0, "player": {"health": {"pct": 100}}}
        await self.tool("nav_goto", goal={"refID": "0001C19F"}, on_combat="resume")
        self.assertEqual(self.called("Nav.goto")[0]["onCombat"], "stop")
        reply = await self.tool("nav_wait", timeout_s=5, poll_s=0.1)
        self.assertEqual(reply["state"], "arrived")
        self.assertEqual(reply["resumedAfterCombat"], 1)
        self.assertEqual(len(self.called("Nav.goto")), 2)


class ToolArgumentCoercion(Base):

    async def test_nav_goto_takes_a_ref_id_string(self):
        self.methods("Nav.goto")
        self.socket.results["Nav.goto"] = {"id": 1}
        await self.tool("nav_goto", goal="0001C19F")
        self.assertEqual(self.called("Nav.goto")[0]["goal"], {"refID": "0001C19F"})
        with self.assertRaises(Exception):
            await self.tool("nav_goto", goal="Riverwood")

    async def test_wait_for_story_takes_bool_int_and_string(self):
        from skyrim_devtools.use import flows
        self.assertEqual([flows.story_filter(v) for v in (True, 1, "true", "Intro", False, 0, "false", None, 7)],
                         ["*", "*", "*", "Intro", None, None, None, None, "7"])
        # the pydantic layer no longer refuses a bool or an int
        for value in (True, 1):
            try:
                await self.tool("dialogue_select", index=0, wait_for_story=value)
            except Exception as error:  # no conversation in the fake game: anything but the argument validation
                self.assertNotIn("validation", str(error).lower())


class ConsoleCoc(Base):

    async def test_coc_to_a_bad_cell_id_reports_that_nothing_moved(self):
        self.methods("Player.state")
        self.socket.results["Player.state"] = {"pos": [1, 2, 3], "cell": {"formID": "0000ABCD"}}
        reply = await self.tool("console_batch", commands=["coc NoSuchCell"])
        self.assertIn("no such cell", reply["results"][0]["note"])

    async def test_coc_that_changes_the_cell_has_no_note(self):
        self.methods("Player.state")
        self.socket.results["Player.state"] = [{"pos": [1, 2, 3], "cell": {"formID": "0000ABCD"}},
                                               {"pos": [9, 9, 9], "cell": {"formID": "00001234"}}]
        reply = await self.tool("console_batch", commands=["coc WhiterunBanneredMare"])
        self.assertNotIn("note", reply["results"][0])


if __name__ == "__main__":
    unittest.main()
