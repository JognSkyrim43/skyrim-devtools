import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from skyrim_devtools.use import player_mode, story_pending
from skyrim_devtools.use.manager import GameError
from support import Base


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

    def test_place_parsing(self):
        cases = {"[VN] Go down to the Midden to meet J'zargo.": "Midden",
                 "[VN] Meet Nirya in the Arcanaeum after 8 p.m.": "Arcanaeum",
                 "[VN] Ask Phinis about the recipe in Countenance": "Countenance",
                 "[VN] Go to the Hall of Attainment for dice before 5 a.m.": "Hall of Attainment",
                 "[VN] Meet Mirabelle at the Hall of the Elements": "Hall of the Elements",
                 "[VN] Go to Mirabelle's quarters tonight": "Mirabelle's quarters",
                 "[VN] Talk to Colette": None, "[VN] Ask Phinis about the recipe": None}
        for text, place in cases.items():
            self.assertEqual(story_pending.parse_place(text), place, text)

    def test_text_place_beats_wrong_marker(self):
        journal = {"quests": [{"title": "Q", "objectives": [{
            "text": "[VN] Meet Nirya in the Arcanaeum after 8 p.m.", "state": "displayed",
            "markers": [{"map": {"cell": "Hall of the Elements"}}]}]}]}
        item = story_pending.vn_objectives(journal, 9)[0]
        self.assertEqual((item["place"], item["placeSource"]), ("Arcanaeum", "text"))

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


if __name__ == "__main__":
    unittest.main()
