"""Batch 6 friction fixes (round F): follow_npc through leader pauses, attend_lecture waits for the debate scene,
dialogue until_topic never repeats a topic, go_to_location reports combat instead of teleporting, combat_fight clears
a door in the way, nav_wait resumes after combat."""
import asyncio
import unittest
from unittest.mock import patch

from skyrim_devtools.use import combat, flows, lecture, places
from skyrim_devtools.use.server import pick_next_topic
from test_batch2 import Base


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


class FollowThroughPause(Base):
    async def test_a_long_pause_with_a_stage_change_is_not_npc_stopped(self):
        from test_batch2 import NPC
        self.methods("Nav.goto", "Nav.status", "Nav.cancel", "World.findActors", "Ref.get")
        self.socket.results.update({"Ref.get": NPC, "Player.state": {"pos": [100, 0, 0], "cell": "Bridge"},
                                    "Nav.status": {"active": False, "last": None}, "Nav.goto": {"id": 1}})
        reply = await self.tool("follow_npc", npc="0001C19F", timeout_s=5)
        self.assertEqual(reply["reason"], "timeout")
        self.assertIn("why", reply)

    def test_idle_s_default_is_45(self):
        import inspect
        from skyrim_devtools.use import server
        self.assertIn("idle_s: float = 45", inspect.getsource(flows))


class LectureWaitsForDebate(unittest.TestCase):
    def test_blocking_scene_matches_debate_only(self):
        infos = [{"editorID": "MG01LectureScene", "playing": True}, {"editorID": "MG01DebateScene", "playing": True}]
        self.assertEqual(lecture.blocking_scene(infos, lecture.DEBATE_SCENE)["editorID"], "MG01DebateScene")
        self.assertIsNone(lecture.blocking_scene(infos[:1], lecture.DEBATE_SCENE))
        self.assertIsNotNone(lecture.blocking_scene(infos[:1], "any"))
        self.assertIsNone(lecture.blocking_scene([{"editorID": "DebateX", "playing": False}], lecture.DEBATE_SCENE))

    def test_wait_ends_when_the_scene_is_gone(self):
        async def scenario():
            seq = [[{"editorID": "MG01DebateScene", "playing": True}], [{"editorID": "MG01DebateScene", "playing": True}], []]

            async def fake_infos(native, tolfdir):
                return seq.pop(0)

            async def instant(_):
                return None
            with patch.object(lecture, "scene_infos", fake_infos), patch("asyncio.sleep", instant):
                done = await lecture.wait_for_scene_end(None, None, "0001C1A1", lecture.DEBATE_SCENE, 60, poll_s=0)
            self.assertTrue(done["ended"])
            self.assertEqual(done["scenes"], ["MG01DebateScene"])
            seq[:] = [[{"editorID": "MG01DebateScene", "playing": True}]] * 50
            with patch.object(lecture, "scene_infos", fake_infos), patch("asyncio.sleep", instant):
                late = await lecture.wait_for_scene_end(None, None, "0001C1A1", lecture.DEBATE_SCENE, 0, poll_s=0)
            self.assertFalse(late["ended"])
        asyncio.run(scenario())


class TopicsNeverRepeat(Base):
    def test_pick_skips_taken_farewell_and_prefers_unseen(self):
        shown = [{"index": 0, "text": "Goodbye."}, {"index": 1, "text": "What is this place?"},
                 {"index": 2, "text": "Who are you?", "neverSaid": True}]
        self.assertEqual(pick_next_topic(shown, [])["index"], 2)
        self.assertEqual(pick_next_topic(shown, ["who are you?"])["index"], 1)
        self.assertIsNone(pick_next_topic(shown, ["Who are you?", "What is this place?"]))

    async def test_stops_with_the_list_when_no_new_topic_is_left(self):
        self.methods("Dialogue.state", "Dialogue.waitIdle", "Dialogue.select")
        self.socket.results["Dialogue.state"] = {"open": True, "phase": "topics", "cursor": 1}
        topics = [{"index": 0, "text": "Goodbye."}, {"index": 1, "text": "What is this place?"}]
        self.socket.results["Dialogue.waitIdle"] = [
            {"status": "topics", "selectable": True, "cursor": 2, "lines": [], "topics": topics}] * 4
        reply = await self.tool("dialogue_advance_until", until_topic="[VN]", max_picks=6)
        self.assertEqual(reply["stopped"], "no-new-topic")
        self.assertEqual(reply["picks"], ["What is this place?"])
        self.assertEqual(len(self.called("Dialogue.select")), 1)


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

    async def test_on_combat_policy_is_passed_to_the_walk(self):
        seen = {}

        async def native(method, **params):
            return {"cell": {"formID": "1"}, "pos": [0, 0, 0]}

        async def walk(*a, **k):
            seen.update(k)
            return {"ok": True}

        import time
        manager = type("M", (), {"call": staticmethod(lambda *a, **k: asyncio.sleep(0, {}))})()
        with patch("skyrim_devtools.use.flows.walk_to_goal", walk), patch.object(places, "input_ready", return_value=True):
            await places.take_door(native, manager, "000AAAAA", time.monotonic() + 3, "fight")
        self.assertEqual(seen["on_combat"], "fight")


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

    async def test_nav_wait_reports_the_enemy_when_one_lives(self):
        self.methods("Nav.goto", "Nav.status", "Combat.state")
        self.socket.results["Nav.goto"] = {"id": 5}
        self.socket.results["Nav.status"] = {"active": False, "last": {"state": "failed", "reason": "combat"}}
        self.socket.results["Combat.state"] = {"hostiles": [{"refID": "E1", "name": "Draugr", "distance": 200}],
                                               "hostileTotal": 1, "player": {"health": {"pct": 100}}}
        await self.tool("nav_goto", goal={"refID": "0001C19F"}, on_combat="resume")
        reply = await self.tool("nav_wait", timeout_s=5, poll_s=0.1)
        self.assertEqual(reply["combat"]["hostiles"][0]["name"], "Draugr")
        self.assertEqual(len(self.called("Nav.goto")), 1)


if __name__ == "__main__":
    unittest.main()
