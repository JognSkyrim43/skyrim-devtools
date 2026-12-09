import unittest

from skyrim_devtools.use import focus
from support import Base
from test_focus import FakeWin32, GAME, OTHER


class TravelToUnloadedRef(Base):

    async def test_unloaded_ref_without_a_cell_says_what_to_pass_and_does_not_move(self):
        self.methods("Ref.get", "Player.teleport")
        self.socket.playable = True
        self.socket.errors["Ref.get"] = {"code": -32010, "message": "No such reference"}
        reply = await self.tool("travel_to_ref", ref_id="0010F73A")
        self.assertEqual(reply["reason"], "ref-not-loaded")
        self.assertIn("cell=", reply["hint"])
        self.assertEqual(self.called("Player.teleport"), [])


class NavGotoQuest(Base):

    TARGETS = {"targets": [
        {"quest": "MG01", "formID": "00001001", "alias": 3, "objective": 10, "text": "Meet Faralda"},
        {"quest": "MG02", "formID": "00001002", "alias": 1, "objective": 20, "text": "Meet Colette"}]}

    async def test_an_empty_goal_reports_which_quest_it_took(self):
        self.methods("Quest.targets", "Nav.goto")
        self.socket.playable = True
        self.socket.results["Quest.targets"] = self.TARGETS
        self.socket.results["Nav.goto"] = {"started": True}
        reply = await self.tool("nav_goto", goal={"questTarget": ""})
        self.assertEqual(reply["questUsed"]["quest"], "MG01")
        self.assertEqual(reply["questUsed"]["otherQuests"], ["MG02"])

    async def test_a_partial_name_that_matches_two_quests_is_refused(self):
        self.methods("Quest.targets", "Nav.goto")
        self.socket.playable = True
        self.socket.results["Quest.targets"] = self.TARGETS
        with self.assertRaises(Exception) as raised:
            await self.tool("nav_goto", goal={"questTarget": "Meet"})
        self.assertIn("matches 2 quests", str(raised.exception))
        self.assertEqual(self.called("Nav.goto"), [])

    async def test_the_quest_argument_pins_the_goal_to_that_editor_id(self):
        self.methods("Quest.targets", "Nav.goto")
        self.socket.playable = True
        self.socket.results["Quest.targets"] = {"targets": self.TARGETS["targets"][1:]}
        self.socket.results["Nav.goto"] = {"started": True}
        reply = await self.tool("nav_goto", goal={"questTarget": ""}, quest="MG02")
        self.assertEqual(self.called("Nav.goto")[0]["goal"]["questTarget"], "MG02")
        self.assertEqual(reply["questUsed"]["alias"], 1)


class FocusAlreadyInFront(unittest.TestCase):

    def test_reads_the_foreground_without_touching_the_window(self):
        api = FakeWin32(foreground=GAME)
        status = focus.focus_status_now(api)
        self.assertTrue(status["ok"])
        self.assertEqual(api.calls, [])
        self.assertFalse(focus.focus_status_now(FakeWin32(foreground=OTHER))["ok"])
