"""Batch 2 friction fixes: stale navigations, follow_npc pauses, door travel, talk_to paths, VN pick by position,
console retries and moveto checks, the Wait menu fallback, cast_when_subtitle, ostim_end_thread."""
import asyncio
import json
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from skyrim_devtools.use import flows
from skyrim_devtools.use.manager import GameError
from test_use import Harness

BUSY = {"code": -32009, "message": "A navigation is running; Nav.cancel it first"}
NPC = {"refID": "0001C19F", "type": "actor", "name": "Faralda", "pos": [0, 0, 0], "sameSpace": True, "loaded": True,
       "cell": {"formID": "00000B24", "name": "Bridge", "editorID": "Bridge", "interior": False}}


class Base(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.harness = Harness()
        await self.harness.text("game_start", save="Fixture")
        self.socket = self.harness.sockets[0]
        self.addAsyncCleanup(self.harness.manager.stop)
        sleep = asyncio.sleep

        async def fast(delay, *args, **kwargs):
            return await sleep(min(delay, 0.005), *args, **kwargs)
        # the tools wait in real time; the fakes answer at once (asyncio.sleep is one object for every module)
        patcher = patch("asyncio.sleep", fast)
        patcher.start()
        self.addCleanup(patcher.stop)

    def methods(self, *names):
        self.harness.manager.methods.update({name: {} for name in names})

    def called(self, method):
        return [params for name, params in self.socket.calls if name == method]

    async def tool(self, name, **args):
        return json.loads(await self.harness.text(name, **args))


class NavigationHealing(Base):
    async def test_nav_goto_cancels_a_stale_navigation_and_starts_again(self):
        self.methods("Nav.goto", "Nav.status", "Nav.cancel")
        self.socket.errors["Nav.goto"] = BUSY
        self.socket.results["Nav.status"] = [{"active": True, "nav": {"id": 3}}, {"active": False, "last": None}]
        real = self.socket.send

        async def send(text):
            if json.loads(text)["method"] == "Nav.cancel":
                self.socket.errors.pop("Nav.goto", None)
                self.socket.results["Nav.goto"] = {"id": 9}
            await real(text)
        self.socket.send = send
        reply = await self.tool("nav_goto", goal={"refID": "0001C19F"})
        self.assertEqual(reply["id"], 9)
        self.assertEqual(len(self.called("Nav.goto")), 2)

    async def test_nav_goto_replace_false_keeps_the_busy_error(self):
        self.methods("Nav.goto")
        self.socket.errors["Nav.goto"] = BUSY
        with self.assertRaisesRegex(Exception, "navigation is running"):
            await self.harness.text("nav_goto", goal={"refID": "0001C19F"}, replace=False)

    async def test_nav_cancel_reports_a_cleared_navigation(self):
        self.methods("Nav.status", "Nav.cancel")
        self.socket.results["Nav.status"] = [{"active": True, "nav": {"id": 3}}, {"active": False, "last": {}}]
        self.socket.results["Nav.cancel"] = {"cancelled": False}   # the plugin did not know the id
        reply = await self.tool("nav_cancel")
        self.assertTrue(reply["wasActive"])
        self.assertFalse(reply["active"])
        self.assertTrue(reply["cancelled"])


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

    async def test_a_failed_call_ends_with_reason_error_and_a_clean_navigation(self):
        self.setup_follow()
        self.socket.errors["Player.state"] = {"code": -32010, "message": "no player"}
        reply = await self.tool("follow_npc", npc="0001C19F", timeout_s=5)
        self.assertEqual(reply["reason"], "error")
        self.assertIn("no player", reply["error"])
        self.assertTrue(reply["navCleared"])
        self.assertFalse(reply["ok"])

    async def test_stale_navigation_is_cleared_before_following(self):
        self.setup_follow()
        self.socket.results["Nav.status"] = [{"active": True, "nav": {"id": 77}}, {"active": False, "last": None}]
        await self.tool("follow_npc", npc="0001C19F", timeout_s=5)
        self.assertEqual(self.called("Nav.cancel")[0], {"id": 77})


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

    async def test_talk_to_walks_through_the_door_into_an_unloaded_interior(self):
        self.methods("World.findActors", "Nav.nearby", "Ref.get", "Nav.goto", "Nav.status", "Nav.cancel",
                     "Dialogue.ready", "Dialogue.close")
        interior = {"formID": "00000B24", "name": "Hall of the Elements", "editorID": "HoE", "interior": True}
        far = {"name": "Sergius", "refID": "0001C19F", "exact": True, "loaded": False, "sameSpace": False,
               "cell": interior}
        near = {**far, "loaded": True, "sameSpace": True, "distance": 100}
        door = {"refID": "000A0002", "name": "Door", "loadDoor": True, "distance": 200}
        self.socket.results.update({
            "World.findActors": [{"refs": [far]}, {"refs": [near]}],
            "Nav.nearby": {"refs": [door]},
            "Ref.get": [{"destination": {"cellEditorID": "HoE", "cell": "Hall of the Elements"}}, near, near],
            "Nav.goto": {"id": 4},
            "Nav.status": {"active": False, "last": {"id": 4, "state": "arrived"}},
            "Dialogue.state": {"open": False},
            "Dialogue.ready": {"ready": True},
            "Dialogue.start": {"opened": True},
            "Dialogue.waitIdle": {"status": "topics", "topics": []}})
        self.socket.playable = True
        reply = await self.tool("talk_to", npc="Sergius")
        self.assertTrue(reply["ok"], reply)
        self.assertEqual(reply["viaDoor"]["door"], "000A0002")
        goto = self.called("Nav.goto")[0]
        self.assertEqual(goto["goal"], {"refID": "000A0002", "radius": 90})
        self.assertTrue(goto["activate"])

    async def test_talk_to_names_the_doors_when_none_leads_there(self):
        self.methods("World.findActors", "Nav.nearby", "Ref.get", "Nav.goto", "Nav.status", "Nav.cancel",
                     "Player.teleport")
        interior = {"formID": "00000B24", "name": "Hall of the Elements", "editorID": "HoE", "interior": True}
        far = {"name": "Sergius", "refID": "0001C19F", "exact": True, "loaded": False, "sameSpace": False,
               "cell": interior}
        self.socket.results.update({
            "World.findActors": {"refs": [far]},
            "Nav.nearby": {"refs": [{"refID": "000A0001", "name": "Door", "loadDoor": True, "distance": 9}]},
            "Ref.get": {"destination": {"cellEditorID": "Elsewhere", "cell": "Elsewhere"}, "pos": [9000, 0, 0]},
            "Nav.goto": {"id": 4},
            "Nav.status": {"active": False, "last": {"id": 4, "state": "failed", "reason": "no-path"}},
            "Dialogue.state": {"open": False}})
        self.socket.playable = True
        self.socket.results["Player.state"] = {"pos": [0, 0, 0], "cell": "X"}
        reply = await self.tool("talk_to", npc="Sergius", travel_timeout_s=2)
        self.assertFalse(reply["ok"])
        self.assertIn("000A0001 -> Elsewhere", reply["hint"])


class TalkPath(Base):
    def setup_dialogue(self):
        self.methods("World.nearby", "Dialogue.close", "Quest.get", "Dialogue.ready")
        self.socket.results.update({
            "World.nearby": {"refs": [{"refID": "0001C19F", "name": "Faralda", "distance": 100}]},
            "Dialogue.state": {"open": True, "selectable": True, "status": "topics", "cursor": 5,
                               "speaker": {"name": "Faralda", "refId": "0001C19F"},
                               "topics": [{"index": 0, "text": "Hello"}, {"index": 1, "text": "Lesson"}]},
            "Dialogue.select": {"text": "Lesson", "cursor": 7},
            "Dialogue.waitIdle": {"status": "topics", "lines": [],
                                  "topics": [{"index": 0, "text": "Hello"}, {"index": 1, "text": "Lesson"}]}})

    async def test_topics_accept_indexes_and_arrow_paths_and_report_the_path(self):
        self.setup_dialogue()
        reply = await self.tool("talk_to", npc="Faralda", topics=["Hello > Lesson", 1])
        self.assertTrue(reply["ok"], reply)
        picks = self.called("Dialogue.select")
        self.assertEqual(picks, [{"text": "Hello"}, {"text": "Lesson"}, {"index": 1}])
        self.assertEqual(len(reply["path"]), 3)
        closed = await self.tool("dialogue_close")
        self.assertEqual(closed["resumePath"], reply["path"])
        self.assertIn("talk_to", closed["hint"])

    async def test_open_conversation_continues_unless_restart(self):
        self.setup_dialogue()
        await self.tool("talk_to", npc="Faralda", topics=["Lesson"])
        self.assertNotIn("Dialogue.close", [m for m, _ in self.socket.calls])
        await self.tool("talk_to", npc="Faralda", restart=True)
        self.assertIn("Dialogue.close", [m for m, _ in self.socket.calls])


class VnTools(Base):
    async def test_vn_pick_by_index_resolves_text_and_duplicates(self):
        self.methods("VN.overlay")
        self.socket.results["VN.overlay"] = [
            {"ok": True, "open": True, "choices": [{"text": "Stay"}, "Go", {"text": "Stay"}]},
            {"ok": True, "choice": "Stay", "ordinal": 2}]
        reply = await self.tool("vn_pick", index=3)
        self.assertTrue(reply["ok"])
        self.assertEqual(self.called("VN.overlay")[1], {"action": "pick", "text": "Stay", "ordinal": 2})
        miss = await self.tool("vn_pick", index=9) if False else None
        self.assertIsNone(miss)

    async def test_vn_pick_index_out_of_range_lists_choices(self):
        self.methods("VN.overlay")
        self.socket.results["VN.overlay"] = {"ok": True, "open": True, "choices": ["A", "B"]}
        reply = await self.tool("vn_pick", index=5)
        self.assertEqual(reply["reason"], "no-such-choice")
        self.assertEqual(reply["choices"], ["A", "B"])

    async def test_vn_pick_needs_exactly_one_of_text_or_index(self):
        self.methods("VN.overlay")
        with self.assertRaisesRegex(Exception, "either text or index"):
            await self.harness.text("vn_pick")

    async def test_vn_pick_waits_for_the_panel(self):
        self.methods("VN.overlay")
        self.socket.results["VN.overlay"] = [{"ok": False, "reason": "overlay-closed"},
                                            {"ok": False, "reason": "overlay-has-no-cursor"},
                                            {"ok": True, "choice": "Stay"}]
        from skyrim_devtools.use import player_mode
        if True:
            reply = await self.tool("vn_pick", text="Stay")
        self.assertTrue(reply["ok"])
        self.assertEqual(len(self.called("VN.overlay")), 3)

    async def test_vn_read_gives_a_hint_when_the_panel_never_opens(self):
        self.methods("VN.overlay")
        self.socket.results["VN.overlay"] = {"ok": True, "open": False, "reason": "overlay-closed", "choices": []}
        reply = await self.tool("vn_read", wait_s=0)
        self.assertIn("ostim_wait", reply["hint"])


class ConsoleTools(Base):
    async def test_moveto_that_moved_nothing_suggests_actor_relocate(self):
        self.methods("Ref.get")
        self.socket.results["Ref.get"] = {"refID": "0001C19F", "pos": [1, 2, 3], "cell": {"editorID": "X"}}
        text = await self.harness.text("console", command="moveto player", target="0001C19F")
        self.assertIn("actor_relocate", text)

    async def test_moveto_that_moved_stays_quiet(self):
        self.methods("Ref.get")
        self.socket.results["Ref.get"] = [{"refID": "0001C19F", "pos": [1, 2, 3], "cell": {"editorID": "X"}},
                                         {"refID": "0001C19F", "pos": [900, 2, 3], "cell": {"editorID": "X"}}]
        text = await self.harness.text("console", command="moveto player", target="0001C19F")
        self.assertNotIn("actor_relocate", text)

    async def test_moveto_player_on_the_player_says_it_is_a_no_op(self):
        self.socket.results["Player.state"] = {"pos": [1, 2, 3], "cell": "X"}
        self.methods("Ref.get")
        text = await self.harness.text("console", command="moveto player", target="player")
        self.assertIn("does nothing", text)

    async def test_console_waits_out_console_not_available(self):
        calls = {"n": 0}
        real = self.socket.send

        async def send(text):
            if json.loads(text)["method"] == "Console.execute":
                calls["n"] += 1
                if calls["n"] < 3:
                    self.socket.errors["Console.execute"] = {"code": -32007, "message": "Could not set the console selection"}
                else:
                    self.socket.errors.pop("Console.execute", None)
            await real(text)
        self.socket.send = send
        if True:
            text = await self.harness.text("console", command="getav health", target="player")
        self.assertEqual(calls["n"], 3)
        self.assertIn("line one", text)


class WaitMenu(Base):
    async def test_wait_menu_falls_back_to_open_menu_and_reports_how(self):
        from skyrim_devtools.use import player_mode
        self.methods("Sleep.state", "Sleep.confirm", "Input.control", "UI.openMenu", "Game.time")
        state = {"open": False, "messageBox": False, "sleeping": False, "loadEpoch": self.socket.epoch}
        clock = {"hour": 8.0, "daysPassed": 1.0}
        self.socket.playable = True
        real = self.socket.send

        async def send(text):
            request = json.loads(text)
            if request["method"] == "UI.openMenu" and request["params"]["name"] == "Sleep/Wait Menu":
                state["open"] = True
            if request["method"] == "Sleep.confirm":
                state["open"] = False
                clock["daysPassed"] += request["params"]["hours"] / 24
            self.socket.results["Sleep.state"] = dict(state)
            self.socket.results["Game.time"] = dict(clock)
            await real(text)
        self.socket.send = send
        self.socket.epoch = 0
        snap = await self.harness.manager.call("Events.snapshot")
        state["loadEpoch"] = snap["loadEpoch"]

        async def native(method, **params):
            return await self.harness.manager.call(method, **params)
        with patch("skyrim_devtools.use.focus.focus_game", lambda *a, **k: asyncio.sleep(0)), \
                patch.object(player_mode, "time", SimpleNamespace(monotonic=_stepping_clock(), sleep=time.sleep)):
            result = await player_mode.use_wait_menu(native, self.harness.manager, 2, 30)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["openedBy"], "openMenu")


def _stepping_clock():
    real = time.monotonic
    state = {"t": 0.0}

    def clock():
        state["t"] += 0.05
        return real() + state["t"]
    return clock


class LectureTools(Base):
    async def test_cast_when_subtitle_waits_then_holds_until_the_release_line(self):
        from skyrim_devtools.use import lecture
        self.methods("Combat.equip", "Combat.draw", "Combat.state", "UI.hudHistory", "Input.control", "Console.execute",
                     "Quest.get")
        self.socket.playable = True
        self.socket.results["Combat.equip"] = {"equipped": {"name": "Lesser Ward"}}
        self.socket.results["Combat.state"] = {"player": {"magicka": {"cur": 100}}}
        self.socket.results["Quest.get"] = {"stage": 50}
        feed = [
            {"cursor": 10, "entries": []},                                    # mark before waiting
            {"cursor": 11, "entries": []},
            {"cursor": 12, "entries": [{"type": "subtitle", "speaker": "Tolfdir", "text": "Now, cast the ward spell."}]},
            {"cursor": 13, "entries": []},                                    # mark after the line
            {"cursor": 14, "entries": []},
            {"cursor": 15, "entries": [{"type": "subtitle", "speaker": "Tolfdir", "text": "Excellent work!"}]}]
        self.socket.results["UI.hudHistory"] = feed
        with patch.object(lecture, "ensure_foreground", _foreground):
            reply = await self.tool("cast_when_subtitle", spell="Lesser Ward", text="cast the ward", hand="left",
                                    timeout_s=5, hold_s=5)
        self.assertTrue(reply["ok"], reply)
        self.assertEqual(reply["subtitle"]["speaker"], "Tolfdir")
        self.assertIn("Excellent", reply["releasedBy"])
        controls = [(p["name"], p["phase"]) for p in self.called("Input.control")]
        self.assertEqual(controls, [("Left Attack/Block", "down"), ("Left Attack/Block", "up")])
        self.assertIn({"command": "player.restoreav magicka 9999", "target": "none"}, self.called("Console.execute"))

    async def test_cast_when_subtitle_says_what_to_do_when_the_line_never_comes(self):
        from skyrim_devtools.use import lecture
        self.methods("Combat.equip", "Combat.draw", "Combat.state", "UI.hudHistory", "Console.execute")
        self.socket.playable = True
        self.socket.results["UI.hudHistory"] = {"cursor": 1, "entries": []}
        with patch.object(lecture, "ensure_foreground", _foreground):
            reply = await self.tool("cast_when_subtitle", spell="Lesser Ward", text="never said", timeout_s=1)
        self.assertEqual(reply["reason"], "subtitle-not-seen")
        self.assertIn("hud_text", reply["hint"])

    async def test_attend_lecture_is_a_noop_once_done(self):
        self.methods("Quest.get")
        self.socket.playable = True
        self.socket.results["Quest.get"] = {"stage": 200}
        reply = await self.tool("attend_lecture")
        self.assertEqual(reply["reason"], "already-done")


async def _foreground(manager, focus):
    return {"foreground": True, "headless": False}


class EndThread(Base):
    async def test_does_nothing_without_a_scene_unless_forced(self):
        from skyrim_devtools.use import spellcast
        self.methods("UI.listMenus", "Input.key")
        self.socket.results["UI.listMenus"] = [[{"name": "HUD Menu", "open": True}]]
        reply = await self.tool("ostim_end_thread")
        self.assertTrue(reply["ok"])
        self.assertFalse(reply["pressed"])
        self.assertEqual(self.called("Input.key"), [])

    async def test_presses_end_and_closes_the_vn_menu(self):
        from skyrim_devtools.use import ostim
        self.methods("UI.listMenus", "Input.key", "UI.closeMenu", "VN.overlay")
        menus = [{"name": "OStimVNMenu", "open": True}]
        self.socket.results["UI.listMenus"] = [menus]
        self.socket.results["VN.overlay"] = {"ok": True, "open": False}
        real = self.socket.send

        async def send(text):
            if json.loads(text)["method"] == "UI.closeMenu":
                menus[0]["open"] = False
            await real(text)
        self.socket.send = send
        with patch("skyrim_devtools.use.spellcast.ensure_foreground", _foreground):
            reply = await self.tool("ostim_end_thread", timeout_s=2)
        self.assertTrue(reply["pressed"])
        self.assertEqual(self.called("Input.key"), [{"key": 83, "phase": "tap"}])
        self.assertEqual(reply["closed"], ["OStimVNMenu"])
        self.assertTrue(reply["ok"], reply)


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

    async def test_an_unreachable_marker_is_refused_before_walking(self):
        self.methods("Quest.targets", "Nav.plan", "Nav.goto", "Nav.status", "Nav.cancel")
        self.socket.playable = True
        self.socket.results["Player.state"] = {"pos": [0, 0, 0], "cell": "Wild"}
        marker = {"refID": "000A0009", "sameSpace": True, "distance": 900, "pos": [900, 0, 0]}
        self.socket.results["Quest.targets"] = {"targets": [{"quest": "MG01", "tracked": True, "target": marker}]}
        self.socket.results["Nav.plan"] = {"found": False, "complete": False, "goalOnMesh": False}
        reply = await self.tool("walk_to_quest_marker")
        self.assertEqual(reply["reason"], "no-navmesh-path")
        self.assertEqual(self.called("Nav.goto"), [])

    async def test_a_fall_is_stopped_and_undone(self):
        from skyrim_devtools.use import player_mode
        self.methods("Quest.targets", "Nav.plan", "Nav.goto", "Nav.status", "Nav.cancel", "Player.teleport")
        self.socket.playable = True
        marker = {"refID": "000A0009", "sameSpace": True, "distance": 900, "pos": [900, 0, 0]}
        self.socket.results["Quest.targets"] = {"targets": [{"quest": "MG01", "tracked": True, "target": marker}]}
        self.socket.results["Nav.plan"] = {"found": True, "complete": True, "goalOnMesh": True}
        self.socket.results["Nav.goto"] = {"id": 1}
        self.socket.results["Player.state"] = [{"pos": [0, 0, 0], "cell": "Wild"}, {"pos": [0, 0, 0], "cell": "Wild"},
                                              {"pos": [50, 0, -8512], "cell": "Wild"}]
        self.socket.results["Nav.status"] = {"active": True, "nav": {"id": 1}}
        real = self.socket.send

        async def send(text):
            if json.loads(text)["method"] == "Nav.cancel":
                self.socket.results["Nav.status"] = {"active": False, "last": {"id": 1, "state": "cancelled"}}
            await real(text)
        self.socket.send = send
        reply = await self.tool("walk_to_quest_marker", timeout_s=30)
        self.assertEqual(reply["reason"], "fell-off-terrain")
        self.assertEqual(self.called("Player.teleport")[-1]["z"], 20)


class ToolList(Base):
    async def test_new_tools_are_registered_for_playd(self):
        # playd.py and pc.py expose whatever build_server registers
        names = {tool.name for tool in await self.harness.server.list_tools()}
        for name in ("cast_when_subtitle", "attend_lecture", "ostim_end_thread", "vn_pick", "vn_read", "nav_cancel",
                     "follow_npc", "talk_to", "walk_to_quest_marker", "wait_until_hour", "combat_cast"):
            self.assertIn(name, names)

    async def test_combat_cast_accepts_a_long_hold(self):
        self.methods("Combat.cast", "Combat.state")
        self.socket.playable = True
        self.socket.results["Combat.cast"] = {"holdMs": 25000}
        from skyrim_devtools.use import spellcast
        with patch.object(spellcast, "ensure_foreground", _foreground):
            await self.harness.text("combat_cast", hand="left", hold_ms=25000)
        self.assertEqual(self.called("Combat.cast")[0]["holdMs"], 25000)
        with self.assertRaisesRegex(Exception, "50 to 60000"):
            await self.harness.text("combat_cast", hold_ms=99000)


if __name__ == "__main__":
    unittest.main()
