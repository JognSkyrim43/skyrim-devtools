"""Batch 9 friction fixes (round I): hard caps on vn/story waits, a story-pending hint, [VN] topic retry and exact /
best topic match, attend_lecture waits through the debate and needs the Hall of the Elements, journal auto-settle,
the Midden ladder fallback, teleport / fast-travel reporting."""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from skyrim_devtools.use import flows, lecture, places, player_mode, story_pending
from skyrim_devtools.use.manager import GameError
from test_batch2 import Base
from test_use import Harness, run

JOURNAL = {"quests": [{"title": "Practicals", "objectives": [
    {"text": "[VN] Go to the Hall of Attainment for dice before 5 a.m.", "state": "displayed",
     "markers": [{"map": {"name": "Hall of Attainment", "cell": "Hall of Attainment"}}]},
    {"text": "Report to Tolfdir", "state": "displayed", "markers": []}]}]}


class PendingParsing(unittest.TestCase):
    def test_hours(self):
        self.assertEqual(story_pending.hour_window("Go there before 5 a.m.")["before"], 5.0)
        self.assertEqual(story_pending.hour_window("Ask me again after ten tonight")["after"], 22.0)
        self.assertIsNone(story_pending.hour_window("Go to the forge"))
        window = {"after": 20.2, "before": 5.0, "text": "x"}
        self.assertTrue(story_pending.in_window(window, 23))
        self.assertTrue(story_pending.in_window(window, 2))
        self.assertFalse(story_pending.in_window(window, 12))
        self.assertIsNone(story_pending.in_window(None, 12))

    def test_objectives_and_summary(self):
        items = story_pending.vn_objectives(JOURNAL, 17.5)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["place"], "Hall of Attainment")
        self.assertEqual(items[0]["hours"]["before"], 5.0)
        self.assertIn("waits for", story_pending.describe(items, 17.5))
        self.assertIn("nothing is booked", story_pending.describe([], 17.5))

    def test_place_from_text_without_marker(self):
        journal = {"quests": [{"title": "Q", "objectives": [{"text": "[VN] Try the recipe at the forge (dangerous Midden)",
                                                             "state": "displayed"}]}]}
        self.assertEqual(len(story_pending.vn_objectives(journal)), 1)

    def test_log_state(self):
        with tempfile.TemporaryDirectory() as root:
            log = Path(root) / "OStimVN.log"
            self.assertEqual(story_pending.log_state(log)["state"], None)
            log.write_text("nothing here\n", encoding="utf-8")
            self.assertEqual(story_pending.log_state(log)["state"], "none")
            log.write_text("scene start (thread 3, SceneA) - script osvg-02\nshow (scene start)\n", encoding="utf-8")
            self.assertEqual(story_pending.log_state(log)["state"], "running")
            with log.open("a", encoding="utf-8") as handle:
                handle.write("hide (end)\nscene end (thread 3)\n")
            state = story_pending.log_state(log)
            self.assertEqual(state["state"], "ended")
            self.assertEqual(state["story"], "osvg-02")


class WaitCaps(Base):
    async def test_overlay_call_never_waits_more_than_60_s(self):
        clock = [0.0]

        def fake_monotonic():
            clock[0] += 20
            return clock[0]

        async def native(method, **params):
            if method == "VN.overlay":
                return {"open": False}
            if method == "Game.time":
                return {"hour": 17.5}
            if method == "Journal.read":
                return JOURNAL
            raise GameError(method)
        with patch.object(player_mode.time, "monotonic", fake_monotonic):
            result = await player_mode.overlay_call(native, 100000, action="read")
        self.assertTrue(clock[0] <= 400, clock)          # a handful of polls, not an hour of them
        self.assertIn("storyPending", result)
        self.assertTrue(result["storyPending"]["pending"])
        self.assertIn("Hall of Attainment", result["hint"])

    async def test_wait_for_on_a_panel_menu_is_capped(self):
        self.methods("Events.snapshot")
        self.socket.results["Events.snapshot"] = {"menus": [], "playable": True, "loadEpoch": 1}
        reply = await self.tool("wait_for", menu_open="OStimVN Menu", timeout_s=0.3)
        self.assertFalse(reply["ok"])
        self.assertEqual(reply["reason"], "timeout")
        self.assertIn("60", reply["hint"])

    async def test_vn_state_without_a_panel_says_ended_and_what_is_booked(self):
        h = Harness()
        await h.text("game_start")
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "OStimVN.log"
            path.write_text("scene start (thread 3, SceneA) - script osvg-02\nshow (scene start)\nhide (end)\n"
                            "scene end (thread 3)\n", encoding="utf-8")
            h.manager.config["ostimLog"] = str(path)
            socket = h.sockets[0]
            h.manager.methods.update({"Journal.read": {}, "Game.time": {}})
            socket.results["Journal.read"] = JOURNAL
            socket.results["Game.time"] = {"hour": 17.5}
            send = socket.send

            async def respond(raw):
                request = json.loads(raw)
                if request["method"] == "Console.execute":
                    ticket = request["params"]["command"].split()[-1]
                    socket.results["Console.execute"] = {"lines": ["Syntax error"]}
                    with path.open("a", encoding="utf-8") as handle:
                        handle.write(f'[info] OSVCall: test {ticket} {json.dumps({"ok": False, "reason": "overlay-unavailable"})}\n')
                await send(raw)
            socket.send = respond
            reply = json.loads(await h.text("vn_state", wait_s=0))
            await h.manager.stop()
        self.assertEqual(reply["reason"], "overlay-unavailable")
        self.assertEqual(reply["storyState"], "story-ended")
        self.assertEqual(reply["storyPending"]["objectives"][0]["place"], "Hall of Attainment")
        self.assertIn("never wait for a panel", reply["hint"])

    async def test_story_pending_tool(self):
        self.methods("Journal.read", "Game.time")
        self.socket.results["Journal.read"] = JOURNAL
        self.socket.results["Game.time"] = {"hour": 23.0}
        reply = await self.tool("story_pending")
        self.assertTrue(reply["pending"])
        self.assertIsNone(reply["objectives"][0]["inWindow"])   # "before 5 a.m." is a deadline only


STATE = {"open": True, "speaker": {"refId": "0001C19F", "name": "Colette"},
         "topics": [{"index": 0, "text": "[VN] Ask about the flickering ward"}, {"index": 1, "text": "[VN] Ask about the ward"},
                    {"index": 2, "text": "Goodbye."}]}


class TopicMatching(unittest.TestCase):
    def test_exact_then_best_then_ambiguous(self):
        self.assertEqual(flows.resolve_topic(STATE, "[VN] Ask about the ward")["how"], "exact")
        self.assertEqual(flows.resolve_topic(STATE, "[VN] Ask about the ward")["index"], 1)
        self.assertEqual(flows.resolve_topic(STATE, "flickering")["how"], "unique")
        two = {"topics": [{"index": 0, "text": "[VN] Ask her about the ward"}, {"index": 1, "text": "[VN] Ask him about the ward"}]}
        found = flows.resolve_topic(two, "about the ward")
        self.assertEqual(len(found["ambiguous"]), 2)
        self.assertIsNone(flows.resolve_topic(STATE, "dragons"))
        self.assertEqual(flows.resolve_topic(STATE, "[VN]").get("ambiguous") is not None, True)


class DialogueRetry(Base):
    GREETING = {"open": True, "status": "topics", "speaker": {"refId": "0001C19F", "name": "Faralda"}, "cursor": 1,
                "topics": [{"index": 0, "text": "Not yet, but I will."}], "lines": []}
    VN = {"open": True, "status": "topics", "speaker": {"refId": "0001C19F", "name": "Faralda"}, "cursor": 2,
          "topics": [{"index": 0, "text": "[VN] Rig the dice game"}], "lines": []}

    async def test_dialogue_select_retries_a_missing_vn_topic_once(self):
        self.methods("Dialogue.state", "Dialogue.select", "Dialogue.close", "Dialogue.waitIdle", "Dialogue.ready",
                     "Dialogue.start")
        self.socket.results["Dialogue.state"] = [self.GREETING, self.GREETING, self.VN, self.VN, self.VN, self.VN, self.VN]
        self.socket.results["Dialogue.waitIdle"] = self.VN
        self.socket.errors["Dialogue.select"] = {"code": -32010, "message": "No topic entry matches"}
        real = self.socket.send

        async def send(text):
            if json.loads(text)["method"] == "Dialogue.close":
                self.socket.errors.pop("Dialogue.select", None)
                self.socket.results["Dialogue.select"] = {"called": True, "text": "[VN] Rig the dice game", "index": 0}
            await real(text)
        self.socket.send = send

        async def reopened(manager, native, ref_id, **k):
            return {"opened": True}
        with patch.object(flows, "open_dialogue", reopened):
            reply = await self.tool("dialogue_select", text="[VN] Rig the dice")
        self.assertTrue(reply["retried"]["reopened"])
        self.assertTrue(reply["called"])
        self.assertEqual(len(self.called("Dialogue.close")) >= 1, True)

    async def test_dialogue_select_refuses_ambiguity_and_lists_candidates(self):
        self.methods("Dialogue.state", "Dialogue.select")
        two = {"open": True, "topics": [{"index": 0, "text": "[VN] Ask her about the ward"},
                                        {"index": 1, "text": "[VN] Ask him about the ward"}]}
        self.socket.results["Dialogue.state"] = two
        self.socket.errors["Dialogue.select"] = {"code": -32010, "message": "Several topic entries match"}
        reply = await self.tool("dialogue_select", text="about the ward")
        self.assertEqual(reply["reason"], "ambiguous-topic")
        self.assertEqual(len(reply["candidates"]), 2)

    async def test_dialogue_select_best_match_by_index(self):
        self.methods("Dialogue.state", "Dialogue.select")
        self.socket.results["Dialogue.state"] = STATE
        self.socket.errors["Dialogue.select"] = {"code": -32010, "message": "x"}
        real = self.socket.send

        async def send(text):
            msg = json.loads(text)
            if msg["method"] == "Dialogue.select" and msg["params"].get("index") is not None:
                self.socket.errors.pop("Dialogue.select", None)
                self.socket.results["Dialogue.select"] = {"called": True, "text": "x", "index": msg["params"]["index"]}
            await real(text)
        self.socket.send = send
        reply = await self.tool("dialogue_select", text="flickering")
        self.assertTrue(reply["called"])
        self.assertEqual(reply["index"], 0)


class TalkToRetry(Base):
    async def test_talk_to_closes_and_retalks_when_the_vn_topic_is_missing(self):
        self.methods("Dialogue.state", "Dialogue.select", "Dialogue.close", "Dialogue.waitIdle", "World.findActors",
                     "Ref.get", "Dialogue.ready", "Dialogue.start")
        npc = {"refID": "0001C19F", "type": "actor", "name": "Onmund", "pos": [0, 0, 0], "sameSpace": True, "loaded": True,
               "distance": 100, "cell": {"formID": "1", "name": "Hall", "editorID": "Hall", "interior": True}}
        greeting = {**DialogueRetry.GREETING, "speaker": {"refId": "0001C19F", "name": "Onmund"}}
        vn = {**DialogueRetry.VN, "speaker": {"refId": "0001C19F", "name": "Onmund"}}
        self.socket.results.update({
            "World.findActors": {"refs": [{**npc, "exact": True}]}, "Ref.get": npc,
            "Dialogue.state": [{"open": False}, {"open": False}, greeting, vn, vn],
            "Dialogue.waitIdle": [greeting, vn, vn, vn],
            "Dialogue.select": {"called": True, "text": "[VN] Rig the dice game", "index": 0},
            "Dialogue.close": {"open": False}})

        async def opened(*a, **k):
            return {"opened": True}
        with patch.object(flows, "open_dialogue", opened):
            reply = await self.tool("talk_to", npc="Onmund", topics=["[VN] Rig the dice game"])
        self.assertIn("retried", reply)
        self.assertTrue(reply["retried"]["reopened"])
        self.assertEqual(self.called("Dialogue.select")[0], {"text": "[VN] Rig the dice game"})


class LectureDebate(Base):
    def test_ward_step_detection(self):
        self.assertFalse(lecture.at_ward_step([{"formID": "000206C5", "playing": True}], 30))
        self.assertTrue(lecture.at_ward_step([{"formID": "0009152B", "playing": True}], 30))
        self.assertTrue(lecture.at_ward_step([], 50))
        self.assertFalse(lecture.at_ward_step([], 200))
        self.assertFalse(lecture.at_ward_step([], None))

    def test_hall_check(self):
        self.assertTrue(lecture.is_hall({"name": "Hall of the Elements"}))
        self.assertTrue(lecture.is_hall("Hall of the Elements"))
        self.assertFalse(lecture.is_hall({"name": "College of Winterhold Courtyard"}))

    async def test_waits_through_the_debate_to_the_ward_step(self):
        calls = []
        stages = [30, 30, 30, 50]

        async def infos(native, tolfdir):
            calls.append(1)
            return [{"formID": "000206C5", "playing": True}]

        async def stage(native, quest):
            return stages.pop(0) if len(stages) > 1 else stages[0]
        with patch.object(lecture, "scene_infos", infos), patch.object(lecture, "quest_stage", stage):
            found = await lecture.wait_for_ward_step(None, "0001C1A1", 60, poll_s=0)
        self.assertTrue(found["reached"])
        self.assertEqual(found["via"], "stage 50")
        self.assertEqual(len(calls), 4)

    async def test_gives_up_with_a_reason(self):
        async def infos(native, tolfdir):
            return [{"formID": "000206C5", "playing": True}]

        async def stage(native, quest):
            return 30
        with patch.object(lecture, "scene_infos", infos), patch.object(lecture, "quest_stage", stage):
            found = await lecture.wait_for_ward_step(None, "0001C1A1", 0, poll_s=0)
        self.assertFalse(found["reached"])

    def prepare(self, cell="Hall of the Elements"):
        self.methods("Quest.get", "Dialogue.state", "Dialogue.select", "Dialogue.close", "Player.spells", "Player.state",
                     "Ref.get", "Combat.face")
        self.socket.results.update({"Quest.get": {"stage": 30}, "Dialogue.state": {"open": False},
                                    "Player.spells": {"spells": [{"name": "Lesser Ward"}]},
                                    "Player.state": {"pos": [0, 0, 0], "cell": {"name": cell}}, "Ref.get": {"pos": [0, 0, 0]}})

    async def test_not_in_the_hall_fails_fast(self):
        self.prepare("College of Winterhold Courtyard")
        reply = await self.tool("attend_lecture", timeout_s=10, lecture_wait_s=0)
        self.assertEqual(reply["reason"], "not-in-hall")
        self.assertIn("Hall of the Elements", reply["hint"])

    async def test_debate_phase_is_waited_out_not_cast(self):
        self.prepare()

        async def infos(native, tolfdir):
            return [{"formID": "000206C5", "playing": True}]
        with patch.object(lecture, "scene_infos", infos):
            reply = await self.tool("attend_lecture", timeout_s=10, lecture_wait_s=5, ward_wait_s=0.0001,
                                    scene_wait_s=0, wait_scene="")
        # ward_wait_s must be > 0 to wait: the shortest wait ends at once and fails, never casting or picking topics
        self.assertEqual(reply.get("reason"), "debate-not-finished", reply)
        self.assertEqual(self.called("Dialogue.select"), [])
        self.assertEqual(self.called("Input.control"), [])


class JournalAuto(Base):
    async def test_journal_read_settles_after_a_stage_set(self):
        self.methods("Journal.read", "Console.execute", "Quest.get")
        self.socket.results["Journal.read"] = [{"entries": ["old"]}, {"entries": ["old"]}, {"entries": ["new"]}]
        self.socket.results["Console.execute"] = {"lines": []}
        await self.harness.manager.call("Console.execute", command="setstage MG02 200", target="none")
        reply = await self.tool("journal_read")
        self.assertTrue(reply["autoSettled"])
        self.assertTrue(reply["changed"])
        self.assertEqual(reply["entries"], ["new"])

    async def test_journal_read_is_plain_without_a_change(self):
        self.methods("Journal.read")
        self.socket.results["Journal.read"] = {"entries": ["x"]}
        reply = await self.tool("journal_read")
        self.assertNotIn("autoSettled", reply)
        self.assertEqual(len(self.called("Journal.read")), 1)

    async def test_auto_settle_can_be_turned_off(self):
        self.methods("Journal.read", "Console.execute")
        self.socket.results["Journal.read"] = {"entries": ["x"]}
        self.socket.results["Console.execute"] = {"lines": []}
        await self.harness.manager.call("Console.execute", command="setstage MG02 200", target="none")
        reply = await self.tool("journal_read", auto_settle=False)
        self.assertNotIn("autoSettled", reply)


class NavFallbacks(unittest.TestCase):
    def test_ladder_hint(self):
        hint = places.ladder_hint({"state": "failed", "stuck": {"blockers": ["Ladder 00055DA5"]}}, {"refID": "0010F73A"})
        self.assertIn("travel_to_ref 0010F73A", hint)
        self.assertIsNone(places.ladder_hint({"state": "failed", "reason": "timeout"}))
        self.assertIsNotNone(places.ladder_hint({"state": "failed", "reason": "height gap -832"}))

    def test_midden_note(self):
        self.assertIn("0010F73A", places.LADDER_NOTES["midden"])


class FastTravelMap(Base):
    async def test_failed_fast_travel_closes_the_map(self):
        self.methods("UI.messageBox", "Player.state", "Input.control", "UI.isMenuOpen", "Map.fastTravelSelect", "UI.closeMenu")
        self.socket.results.update({"UI.messageBox": {"open": False}, "Player.state": {"cell": "X", "pos": [0, 0, 0]},
                                    "Input.control": {}, "UI.isMenuOpen": {"open": True},
                                    "Map.fastTravelSelect": {"status": "loading-markers"}, "UI.closeMenu": {}})
        with patch.object(player_mode.time, "monotonic", iter(x * 4.0 for x in range(1000)).__next__):
            reply = await self.tool("fast_travel", to="Saarthal", timeout_s=5)
        self.assertEqual(reply["reason"], "map-markers-unavailable")
        self.assertTrue(reply["mapClosed"])
        self.assertEqual(len(self.called("UI.closeMenu")), 1)


if __name__ == "__main__":
    unittest.main()
