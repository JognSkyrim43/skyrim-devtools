"""Batch 3 friction fixes: foreign foreground windows, no silent save reload on travel, find_door / go_to_location,
a bounded attend_lecture that takes its own topics, the hang dump closing its viewer."""
import asyncio
import json
import unittest
from unittest.mock import patch

from skyrim_devtools.use import flows, focus, hang, lecture, places
from test_batch2 import Base

GAME, POPUP = 100, 200


class Win:
    """Windows as tuples; a popup that gives the foreground away only once minimised."""

    def __init__(self, yields_when_minimized=True, image="pickerhost.exe"):
        self.table = {GAME: (GAME, 7, 70, "Skyrim Special Edition", True, False),
                      POPUP: (POPUP, 8, 80, "We've got an update for you", True, False)}
        self.front, self.image = POPUP, image
        self.yields, self.minimized, self.calls = yields_when_minimized, False, []

    def windows(self): return list(self.table.values())
    def describe(self, h): return self.table.get(h, (0, 0, 0, "", False, False))
    def image_name(self, pid): return "skyrimse.exe" if pid == 7 else self.image
    def foreground(self): return self.describe(self.front)
    def is_hung(self, h): return False
    def is_iconic(self, h): return False
    def current_thread(self): return 1
    def attach(self, a, b, on): return True

    def show_async(self, h, command):
        self.calls.append(("show", h, command))
        if h == POPUP and command == focus.SW_MINIMIZE:
            self.minimized = True

    def set_foreground(self, h):
        if h == GAME and self.minimized and self.yields:
            self.front = GAME
        return self.front == h


class FocusForeign(unittest.TestCase):
    def test_minimises_a_foreign_popup_and_says_which(self):
        api = Win()
        result = focus.focus_window(api, sleep=lambda s: None)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["method"], "minimized-foreign-window")
        self.assertEqual(result["minimized"]["image"], "pickerhost.exe")
        self.assertIn(("show", POPUP, focus.SW_MINIMIZE), api.calls)

    def test_a_stubborn_window_is_named_in_the_hint_and_never_killed(self):
        result = focus.focus_window(Win(yields_when_minimized=False), sleep=lambda s: None)
        self.assertFalse(result["ok"])
        self.assertEqual(result["blockedBy"]["title"], "We've got an update for you")
        self.assertIn("pickerhost.exe", result["hint"])
        self.assertEqual(result["foregroundImage"], "pickerhost.exe")

    def test_the_desktop_shell_is_not_minimised(self):
        api = Win(yields_when_minimized=False, image="explorer.exe")
        focus.focus_window(api, sleep=lambda s: None)
        self.assertNotIn(("show", POPUP, focus.SW_MINIMIZE), api.calls)


class HangViewer(unittest.TestCase):
    def test_closes_only_viewer_windows_that_show_the_dump(self):
        closed = []

        class Api:
            def windows(self):
                return [(1, 5, 0, "threaddump-1.log - Notepad", True, False),
                        (2, 5, 0, "notes.txt - Notepad", True, False),
                        (3, 6, 0, "threaddump-1.log - Chrome", True, False)]
            def image_name(self, pid): return "notepad.exe" if pid == 5 else "chrome.exe"
            def post_close(self, h): closed.append(h)

        self.assertEqual(hang.close_dump_viewers("threaddump-1.log", api=Api(), wait=1, sleep=lambda s: None), 1)
        self.assertEqual(closed, [1])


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


class GoTo(Base):
    def door(self, ref, dist, cell, interior=True):
        return ({"refID": ref, "name": cell, "distance": dist, "loadDoor": True},
                {"refID": ref, "destination": {"resolved": True, "cell": cell, "interior": interior}, "pos": [0, 0, 0]})

    async def test_find_door_lists_the_matching_door_without_moving(self):
        self.methods("Nav.nearby", "Ref.get", "Player.state")
        d1, i1 = self.door("00083929", 5000, "Hall of Attainment")
        d2, i2 = self.door("00046BEC", 300, "Arcanaeum")
        self.socket.results["Nav.nearby"] = {"refs": [d2, d1]}
        infos = {"00083929": i1, "00046BEC": i2}
        real = self.socket.send

        async def send(text):
            request = json.loads(text)
            if request["method"] == "Ref.get":
                self.socket.results["Ref.get"] = infos[request["params"]["refID"]]
            await real(text)
        self.socket.send = send
        reply = json.loads(await self.harness.text("find_door", name="Hall of Attainment"))
        self.assertTrue(reply["ok"])
        self.assertEqual([d["door"] for d in reply["doors"]], ["00083929"])

    async def test_go_to_location_reports_what_it_saw_when_nothing_leads_there(self):
        self.methods("Nav.nearby", "Ref.get", "Player.state")
        d2, i2 = self.door("00046BEC", 300, "Arcanaeum")
        self.socket.results["Nav.nearby"] = {"refs": [d2]}
        self.socket.results["Ref.get"] = i2
        self.socket.results["Player.state"] = {"cell": {"formID": "1", "name": "Courtyard", "interior": False}}
        reply = json.loads(await self.harness.text("go_to_location", name="Hall of Attainment", timeout_s=5))
        self.assertEqual(reply["reason"], "no-door-found")
        self.assertEqual(reply["doorsSeen"][0]["leadsTo"], "Arcanaeum")


class Lecture(Base):
    def prepare(self):
        self.methods("Quest.get", "Dialogue.state", "Dialogue.select", "Dialogue.waitIdle", "Dialogue.close",
                     "Player.spells", "Combat.face", "Player.state", "Ref.get", "UI.hudHistory", "Combat.equip",
                     "Combat.draw", "Combat.state", "Console.execute", "Input.control")
        self.socket.playable = True
        self.socket.results["Quest.get"] = {"stage": 50}
        self.socket.results["Player.state"] = {"pos": [0, 0, 0], "cell": {"formID": "1", "name": "Hall of the Elements"}}
        self.socket.results["Ref.get"] = {"pos": [0, 0, 0]}

    async def test_takes_the_ward_topic_itself_when_the_spell_is_missing(self):
        self.prepare()
        self.socket.results["Dialogue.state"] = [
            {"open": True, "topics": [{"text": "Hello"}, {"text": "I don't know any Ward spells."}], "cursor": 1},
            {"open": False}]
        self.socket.results["Dialogue.select"] = {"text": "I don't know any Ward spells.", "index": 1}
        self.socket.results["Player.spells"] = [{"spells": []}, {"spells": [{"name": "Lesser Ward"}]}]
        self.socket.results["UI.hudHistory"] = {"cursor": 1, "entries": []}
        with patch.object(lecture, "ensure_foreground", _fg), patch.object(lecture.flows, "reply_after_select",
                                                                             _noop):
            reply = await self.tool("attend_lecture", timeout_s=10, lecture_wait_s=0)
        self.assertEqual(self.called("Dialogue.select")[0], {"text": "I don't know any Ward spells."})
        self.assertEqual(reply["conversation"], ["I don't know any Ward spells."])
        self.assertEqual(reply["reason"], "subtitle-not-seen")
        self.assertEqual(reply["stuckAt"], "wait-for-cue")

    async def test_without_the_spell_or_a_conversation_it_fails_fast_naming_the_step(self):
        self.prepare()
        self.socket.results["Dialogue.state"] = {"open": False}
        self.socket.results["Player.spells"] = {"spells": []}
        with patch.object(lecture.flows, "open_dialogue", _closed):
            reply = await self.tool("attend_lecture", timeout_s=10, lecture_wait_s=0, allow_console_spell=False)
        self.assertEqual(reply["reason"], "conversation-did-not-open")
        self.assertEqual(reply["stuckAt"], "conversation")


async def _fg(manager, focus):
    return {"foreground": True, "headless": False}


async def _noop(*args, **kwargs):
    return {}


async def _closed(*args, **kwargs):
    return {"opened": False, "reason": "out-of-reach"}


if __name__ == "__main__":
    unittest.main()
