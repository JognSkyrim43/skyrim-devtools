import asyncio
import base64
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from skyrim_devtools.use import flows
from skyrim_devtools.use.manager import GameError, GameManager
from skyrim_devtools.use.perception import crop_rect, zoomed_fov
from skyrim_devtools.use.server import build_server, dig, perf_verdict
from skyrim_devtools.use.timeline import Recorder

SESSION = "a" * 32
TOKEN = "b" * 64
METHODS = ["Console.execute", "Events.list", "Events.snapshot", "Events.subscribe", "Events.unsubscribe",
           "Input.key", "Session.close", "Session.getInfo", "Session.listSaves", "Session.loadSave",
           "Session.ping", "UI.closeMenu", "UI.listMenus", "UI.openMenu", "Screen.capture", "Player.state",
           "World.inspect", "Screen.project", "Camera.lookAt", "Camera.state", "Camera.set", "Setting.set",
           "Setting.get", "Dialogue.select", "Dialogue.waitIdle", "Dialogue.start", "Dialogue.state"]


class FakeSocket:
    def __init__(self):
        self.inbox = asyncio.Queue()
        self.calls = []
        self.menus = {"Main Menu"}
        self.playable = False
        self.epoch = 0
        self.dead = False
        self.closed = False
        self.results = {}
        self.errors = {}

    def __aiter__(self):
        return self

    async def __anext__(self):
        item = await self.inbox.get()
        if item is None:
            raise StopAsyncIteration
        return item

    def push(self, message):
        self.inbox.put_nowait(json.dumps(message))

    def kill(self):
        self.dead = True
        self.inbox.put_nowait(None)

    async def close(self):
        self.closed = True
        self.inbox.put_nowait(None)

    async def send(self, text):
        if self.dead:
            raise OSError("link down")
        request = json.loads(text)
        method, params = request["method"], request["params"]
        self.calls.append((method, params))
        reply = {"jsonrpc": "2.0", "id": request["id"]}
        if method in self.errors:
            reply["error"] = self.errors[method]
        elif method in self.results:
            result = self.results[method]
            # A list is a sequence of replies; its last one repeats.
            reply["result"] = (result.pop(0) if len(result) > 1 else result[0]) if isinstance(result, list) else result
        elif method == "Session.getInfo":
            reply["result"] = {"protocol": 2, "dataLoaded": True, "loadEpoch": self.epoch, "headless": True,
                               "capabilities": ["input"], "methods": [{"name": m, "thread": "any", "timeoutMs": 1} for m in METHODS]}
        elif method == "Events.list":
            reply["result"] = [{"type": "menuOpenClose"}, {"type": "console"}, {"type": "loadGame"}]
        elif method == "Events.snapshot":
            reply["result"] = {"seq": len(self.calls), "loadEpoch": self.epoch, "playable": self.playable,
                               "menus": [{"name": m, "ready": True} for m in sorted(self.menus)], "foreground": False,
                               "loadCompleted": self.playable, "loadSucceeded": True, "lastSave": None}
        elif method == "Session.loadSave":
            self.epoch += 1
            self.playable = True
            self.menus = set()
            reply["result"] = {"loadEpoch": self.epoch}
        elif method == "UI.openMenu":
            self.menus.add(params["name"])
            self.push({"jsonrpc": "2.0", "method": "event", "params": {
                "type": "menuOpenClose", "seq": 1, "epoch": self.epoch, "data": {"menu": params["name"], "opening": True}}})
            reply["result"] = {"menu": params["name"], "open": True}
        elif method == "UI.listMenus":
            reply["result"] = [{"name": m, "open": m in self.menus} for m in ("Main Menu", "InventoryMenu")]
        elif method == "Console.execute":
            reply["result"] = {"command": params["command"], "lines": ["line one", "line two"]}
        elif method == "Session.ping":
            reply["result"] = {"pong": True}
        elif method == "Player.state":
            reply["result"] = {"location": {"cell": "Fixture"}}
        else:
            reply["result"] = {}
        self.push(reply)


class FakeTunnel:
    returncode = None

    def terminate(self):
        self.returncode = 0

    async def wait(self):
        return 0


class FakeHost:
    local_port = 1

    def __init__(self):
        self.status = {"phase": "running", "reason": "", "exitCode": None}
        self.commands = []
        self.stopped = False
        self.stop_result = {"phase": "stopped", "exitCode": 0, "reason": ""}
        self.crash_logs = []
        self.grace = None
        self.health = {"running": False}
        self.stale = []
        self.logon = {"active": True, "state": "Active", "account": "tester"}

    async def command(self, action, session_id="", mode="", grace=None, force=False):
        if action == "logon":
            return dict(self.logon)
        self.commands.append((action, mode))
        if action == "start":
            started = {"sessionId": SESSION, "token": TOKEN, "port": 4000}
            if self.stale:
                started["staleCleared"] = list(self.stale)
            return started
        if action == "health":
            if isinstance(self.health, Exception):
                raise self.health
            return dict(self.health)
        if action == "crashes":
            return list(self.crash_logs)
        if action == "evidence":
            return {"crashLogs": list(self.crash_logs)}
        return dict(self.status)

    async def wait_ready(self, session_id):
        return self.status

    async def stop(self, session_id, grace=12):
        self.stopped = True
        self.grace = grace
        return dict(self.stop_result)

    async def tunnel(self, port):
        return FakeTunnel()


class Harness:
    def __init__(self, keepalive=60):
        self.host = FakeHost()
        self.sockets = []

        async def connect(port, token):
            socket = FakeSocket()
            if self.sockets:
                socket.playable = self.sockets[-1].playable
                socket.menus = set(self.sockets[-1].menus)
            self.sockets.append(socket)
            return socket

        self.manager = GameManager({}, host=self.host, connect=connect, keepalive=keepalive)
        self.timelines = tempfile.TemporaryDirectory()
        self.recorder = Recorder(self.timelines.name)
        self.server = build_server(self.manager, self.recorder)

    async def tool(self, tool_name, **args):
        result = await self.server.call_tool(tool_name, args)
        return result[0] if isinstance(result, tuple) else result

    async def text(self, tool_name, **args):
        content = await self.tool(tool_name, **args)
        return content[0].text


def run(coro):
    return asyncio.run(coro)


class UseTests(unittest.TestCase):
    def test_start_snapshot_console_stop(self):
        async def scenario():
            h = Harness()
            started = json.loads(await h.text("game_start", save="Fixture"))
            self.assertEqual(started["phase"], "running")
            self.assertEqual(h.host.commands[0], ("start", "headless"))
            self.assertIn(("Session.loadSave", {"name": "Fixture", "wait": True}), h.sockets[0].calls)
            subscribed = [c for c in h.sockets[0].calls if c[0] == "Events.subscribe"][0][1]["types"]
            self.assertEqual(subscribed, ["menuOpenClose", "loadGame"])
            snap = json.loads(await h.text("snapshot"))
            self.assertTrue(snap["playable"])
            self.assertEqual(await h.text("console", command="GetAV Health", target="player"), "line one\nline two")
            stopped = json.loads(await h.text("game_stop"))
            self.assertEqual(stopped["phase"], "stopped")
            self.assertTrue(h.host.stopped)
            with self.assertRaises(Exception):
                await h.text("snapshot")
        run(scenario())

    def test_start_refused_when_logon_session_is_disconnected(self):
        async def scenario():
            h = Harness()
            h.host.logon = {"active": False, "state": "Disc", "account": "tester"}
            with self.assertRaises(Exception) as caught:
                await h.text("game_start")
            self.assertIn("logon session is not active (state Disc)", str(caught.exception))
            self.assertNotIn(("start", "headless"), h.host.commands)
            self.assertEqual(h.sockets, [])
        run(scenario())

    def test_load_waits_for_the_new_epoch_and_fade(self):
        async def scenario():
            h = Harness()
            await h.text("game_start", save="Fixture")
            reads = []
            async def snapshot(method, **params):
                if method == "Events.snapshot":
                    reads.append(method)
                    if len(reads) == 1:
                        return {"playable": True, "loadEpoch": 1, "menus": []}
                    if len(reads) == 2:
                        return {"playable": True, "loadEpoch": 2, "uiBusy": True, "menus": []}
                    if len(reads) == 3:
                        return {"playable": True, "loadEpoch": 2, "menus": [{"name": "Fader Menu", "ready": False}]}
                return await call(method, **params)
            call = h.manager.call
            h.manager.call = snapshot
            loaded = json.loads(await h.text("load_save", name="Fixture"))
            self.assertTrue(loaded["playable"])
            self.assertEqual(loaded["loadEpoch"], 2)
            self.assertEqual(len(reads), 4)
            await h.text("game_stop")
        run(scenario())

    def test_console_batch_preserves_order_and_target(self):
        async def scenario():
            h = Harness()
            await h.text("game_start", save="Fixture")
            payload = json.loads(await h.text("console_batch", commands=["getstage Quest", "@player getav health"]))
            self.assertTrue(payload["ok"])
            first, second = payload["results"]
            self.assertEqual((first["target"], second["target"]), ("none", "player"))
            calls = [params for method, params in h.sockets[0].calls if method == "Console.execute"]
            self.assertEqual([p["command"] for p in calls], ["getstage Quest", "getav health"])
            with self.assertRaisesRegex(Exception, "single line"):
                await h.text("console_batch", commands=["getstage Quest", "foo\nbar"])
            self.assertEqual(sum(method == "Console.execute" for method, _ in h.sockets[0].calls), 2)
            await h.text("game_stop")
        run(scenario())

    def test_console_batch_passes_hex_targets_without_prid(self):
        async def scenario():
            h = Harness()
            await h.text("game_start", save="Fixture")
            await h.text("console_batch", target="0x14", commands=["getav health", "@FE012ABC GetDisabled"])
            calls = [params for method, params in h.sockets[0].calls if method == "Console.execute"]
            self.assertEqual(calls, [{"command": "getav health", "target": "0x14"},
                                     {"command": "GetDisabled", "target": "FE012ABC"}])
            await h.text("game_stop")
        run(scenario())

    def test_console_travel_output_is_compact_even_in_mixed_batch(self):
        async def scenario():
            h = Harness()
            await h.text("game_start", save="Fixture")
            socket = h.sockets[0]
            lines = ["Could not find referenced cell", *(f"GetStage >> {i}.00" for i in range(20))]
            socket.results["Console.execute"] = {"lines": lines}
            payload = json.loads(await h.text("console_batch",
                commands=["COC Midden", "@0001C19F moveto player", "getstage Quest"]))
            travel, move, query = payload["results"]
            self.assertEqual(travel["lines"], lines[:1])
            self.assertEqual(travel["omittedLines"], 20)
            self.assertEqual((move["target"], move["omittedLines"]), ("0001C19F", 20))
            self.assertEqual(query["lines"], lines)
            verbose = json.loads(await h.text("console_batch", commands=["coc Midden"], verbose=True))
            self.assertEqual(verbose["results"][0]["lines"], lines)
            self.assertIn("20 condition traces omitted", await h.text("console", command="player.moveto 14"))
            await h.manager.stop()
        run(scenario())

    def test_diagnostics_filters_use_advertised_parameter_names(self):
        async def scenario():
            h = Harness()
            await h.text("game_start")
            socket = h.sockets[0]
            socket.results["Papyrus.log"] = {"lines": [{"seq": 9, "text": "Quest ready"}], "lastSeq": 10}
            methods = json.loads(await h.text("rpc_methods", pattern="dIalOgUe."))
            self.assertEqual([m["name"] for m in methods], sorted(m for m in METHODS if m.startswith("Dialogue.")))
            self.assertEqual(json.loads(await h.text("rpc_methods", pattern="noSuchMethod")), [])
            h.manager.methods["Papyrus.log"] = {"name": "Papyrus.log"}
            result = json.loads(await h.text("papyrus_log", pattern="Quest", limit=1, since=8, level="warning"))
            self.assertEqual(result["lastSeq"], 10)
            self.assertEqual(socket.calls[-1], ("Papyrus.log",
                {"contains": "Quest", "limit": 1, "since": 8, "level": "warning"}))
            await h.text("papyrus_log", contains="ready")
            self.assertEqual(socket.calls[-1], ("Papyrus.log", {"contains": "ready", "limit": 50}))
            with self.assertRaisesRegex(Exception, "must agree"):
                await h.text("papyrus_log", pattern="first", contains="other")
            await h.manager.stop()
        run(scenario())

    def test_story_start_looks_up_quest_and_moves_only_a_unique_or_configured_npc(self):
        async def scenario():
            h = Harness()
            await h.text("game_start", save="Fixture")
            socket = h.sockets[0]
            h.manager.methods.update({method: {} for method in ("Quest.startActors", "Ref.get", "Actor.moveTo",
                                                                "Dialogue.ready")})
            cell = {"formID": "00012345", "name": "The counter"}
            npc = {"refID": "0001C19F", "type": "actor", "name": "Faralda", "pos": [0, 0, 0], "cell": cell}
            candidate = {"refID": npc["refID"], "alias": "Teacher"}
            socket.results["Quest.startActors"] = {"quest": "TestQuest", "source": "first-objective",
                                                  "objective": 10, "candidates": [candidate]}
            socket.results["Ref.get"] = npc
            socket.results["Player.state"] = {"cell": cell, "pos": [0, 0, 0]}
            result = json.loads(await h.text("story_start", story_or_quest="TestQuest", move="player"))
            self.assertTrue(result["arrival"]["arrived"])
            self.assertEqual(result["npc"]["cell"], cell)
            self.assertIn(("Quest.startActors", {"editorID": "TestQuest"}), socket.calls)
            self.assertIn(("Player.teleport", {"refID": npc["refID"]}), socket.calls)

            socket.results["Quest.startActors"]["candidates"].append({"refID": "0001C1AA", "alias": "Student"})
            ambiguous = json.loads(await h.text("story_start", story_or_quest="TestQuest", move="npc"))
            self.assertEqual(ambiguous["reason"], "ambiguous-start")
            self.assertNotIn("Actor.moveTo", [method for method, _ in socket.calls])

            h.manager.config["storyStarts"] = {"configured": {"refID": npc["refID"]}}
            socket.results["Actor.moveTo"] = {"cell": cell, "pos": [0, 0, 0]}
            socket.results["Dialogue.ready"] = {"refId": npc["refID"], "ready": True}
            relocated = json.loads(await h.text("story_start", story_or_quest="configured", move="npc", timeout_s=0))
            self.assertTrue(relocated["arrival"]["arrived"])
            self.assertEqual(relocated["source"], "storyStarts")
            self.assertIn(("Actor.moveTo", {"refID": npc["refID"], "destinationID": "00000014"}), socket.calls)
            await h.manager.stop()
        run(scenario())

    def test_launch_plan_and_override_opt_out_reach_host(self):
        async def scenario():
            h = Harness()
            h.host.launch_plan = lambda mode: {"profile": "Minimal-devtools", "playtestMode": mode is not False,
                                                "pendingOverrides": [] if mode is False else ["override"]}
            calls = []
            original = h.host.command

            async def command(action, *args, playtest_mode=None, **kwargs):
                if action == "start":
                    calls.append(playtest_mode)
                return await original(action, *args, **kwargs)

            h.host.command = command
            plan = json.loads(await h.text("game_launch_plan", playtest_mode=False))
            self.assertFalse(h.host.commands)
            self.assertEqual(plan["pendingOverrides"], [])
            result = json.loads(await h.text("game_start", playtest_mode=False))
            self.assertEqual(result["launch"], plan)
            await h.text("game_start", playtest_mode=True)
            self.assertEqual(calls, [False])
            await h.text("game_stop")
        run(scenario())

    def test_game_focus_returns_owner_and_input_can_require_focus(self):
        async def scenario():
            h = Harness()
            await h.text("game_start", save="Fixture", headless=False)
            socket = h.sockets[0]
            state = {"ok": False, "headless": False, "foregroundPid": 42, "gamePid": 7, "where": "host"}

            async def fake_focus(pid=None, timeout=6.0):
                return state

            with patch("skyrim_devtools.use.server.focus_game", fake_focus):
                focus = json.loads(await h.text("game_focus", timeout_s=0))
            self.assertEqual(focus["foregroundPid"], 42)
            # the window is raised from the host process: the plugin is never asked to activate it
            self.assertFalse(any(method.startswith("Window.") for method, _ in socket.calls))
            with self.assertRaisesRegex(Exception, "not in the foreground"):
                await h.text("press_key", key="Tab", require_foreground=True)
            self.assertFalse(any(method == "Input.key" for method, _ in socket.calls))
            await h.text("press_key", key="Tab", phase="up", require_foreground=True)
            self.assertTrue(any(method == "Input.key" for method, _ in socket.calls))
            await h.text("game_stop")
        run(scenario())

    def test_game_focus_leaves_a_headless_window_alone_and_refuses_remote_hosts(self):
        async def scenario():
            h = Harness()
            await h.text("game_start", save="Fixture")

            async def never(pid=None, timeout=6.0):
                raise AssertionError("a headless window must not be activated")

            with patch("skyrim_devtools.use.server.focus_game", never):
                focus = json.loads(await h.text("game_focus"))
                self.assertTrue(focus["headless"])
                h.manager.mode = "windowed"
                h.host.ssh = ["ssh"]
                with self.assertRaisesRegex(Exception, "runs on the game PC"):
                    await h.text("game_focus")
            await h.text("game_stop")
        run(scenario())

    def test_travel_rejects_unknown_cell_and_waits_through_old_snapshot(self):
        async def scenario():
            h = Harness()
            await h.text("game_start", save="Fixture")
            h.manager.methods.update({method: {} for method in ("World.centerOnCell", "Form.get")})
            socket = h.sockets[0]
            socket.errors["Form.get"] = {"code": -32010, "message": "Unknown editor ID"}
            with self.assertRaisesRegex(Exception, "Unknown editor ID"):
                await h.text("center_on_cell", cell="Misspelled")
            self.assertNotIn("World.centerOnCell", [m for m, _ in socket.calls])
            del socket.errors["Form.get"]
            socket.results["Form.get"] = {"formID": "00009999", "interior": True}
            socket.results["Player.state"] = [
                {"cell": {"formID": "00008888"}, "pos": [1, 2, 3]},
                {"cell": {"formID": "00009999"}, "pos": [4, 5, 6]}]
            result = json.loads(await h.text("center_on_cell", cell="Midden"))
            self.assertTrue(result["arrived"], result)
            self.assertEqual(result["player"]["pos"], [4, 5, 6])
            self.assertEqual([m for m, _ in socket.calls].count("Player.state"), 2)
            await h.text("game_stop")
        run(scenario())

    def test_dialogue_wait_for_story_ignores_older_start_and_correlates_end(self):
        async def scenario(path):
            h = Harness()
            h.manager.config["ostimLog"] = str(path)
            path.write_text("scene start (thread 0, Old) - script invitation\nshow (scene start)\n"
                            "scene end (thread 0)\nhide (scene end)\n")
            await h.text("game_start", save="Fixture")
            original = h.manager.call

            async def call(method, **params):
                if method == "Dialogue.select":
                    with path.open("a") as handle:
                        handle.write("scene start (thread 0): metadata [osv:script=invitation,osv:run=run-2]\n"
                                     "scene start (thread 0): story invitation plays its version invitation-2\n"
                                     "scene start (thread 0, Actual) - script invitation-2\nshow (scene start)\n")
                    return {"called": True}
                return await original(method, **params)

            h.manager.call = call
            start = json.loads(await h.text("dialogue_select", index=0, wait_for_story="invitation",
                                           story_version="invitation-2", story_timeout_s=0))
            self.assertTrue(start["ostim"]["ok"], start)
            self.assertEqual(start["ostim"]["state"]["runId"], "run-2")
            with path.open("a") as handle:
                handle.write('ModEvent OSV_ScriptRunEnd ({"run":"run-2","script":"invitation-2"}, 1)\n')
            running = json.loads(await h.text("ostim_wait", action="end", run_id="run-2", timeout_s=0))
            self.assertFalse(running["ok"])
            self.assertEqual(running["state"]["runResult"], 1)
            with path.open("a") as handle:
                handle.write("scene end (thread 0)\nhide (scene end)\n")
            ended = json.loads(await h.text("ostim_wait", action="end", run_id="run-2", timeout_s=0))
            self.assertTrue(ended["ok"], ended)
            with path.open("a") as handle:
                handle.write("scene start (thread 0): metadata [osv:script=next,osv:run=run-3]\n"
                             "scene start (thread 0, Next) - script next\nshow (scene start)\n")
            ended = json.loads(await h.text("ostim_wait", action="end", run_id="run-2", timeout_s=0))
            self.assertTrue(ended["ok"], ended)
            self.assertEqual(ended["state"]["runId"], "run-2")
            next_run = json.loads(await h.text("ostim_wait", action="end", run_id="run-3", timeout_s=0))
            self.assertFalse(next_run["ok"], next_run)
            await h.text("game_stop")
        with tempfile.TemporaryDirectory() as folder:
            run(scenario(Path(folder) / "OStimVN.log"))

    def test_popup_dismiss_refuses_non_cancelable_message_box(self):
        async def scenario():
            h = Harness()
            await h.text("game_start", save="Fixture")
            h.manager.methods.update({method: {} for method in ("UI.messageBox", "UI.messageBoxDismiss")})
            socket = h.sockets[0]
            socket.results["UI.messageBox"] = {"open": True}
            socket.results["UI.messageBoxDismiss"] = {"dismissed": False, "reason": "no-cancel-action"}
            result = json.loads(await h.text("popup_dismiss"))
            self.assertFalse(result["ok"])
            self.assertEqual(result["reason"], "no-cancel-action")
            self.assertNotIn("UI.messageBoxSelect", [m for m, _ in socket.calls])
            await h.text("game_stop")
        run(scenario())

    def test_dialogue_select_wait_uses_the_pre_reply_cursor(self):
        async def scenario():
            h = Harness()
            await h.text("game_start", save="Fixture")
            socket = h.sockets[0]
            socket.results["Dialogue.select"] = {"called": True, "cursor": 9}
            socket.results["Dialogue.waitIdle"] = {"status": "topics", "lines": [{"text": "Reply"}]}
            result = json.loads(await h.text("dialogue_select", index=0, wait=True, skip=True, timeout_ms=500))
            self.assertEqual(result["dialogue"]["lines"], [{"text": "Reply"}])
            self.assertIn(("Dialogue.waitIdle", {"skip": True, "since": 9, "timeoutMs": 500}), socket.calls)
            await h.text("game_stop")
        run(scenario())

    def test_start_reuses_a_running_game_and_loads_the_save(self):
        async def scenario():
            h = Harness()
            await h.text("game_start")
            again = json.loads(await h.text("game_start", save="Fixture", setup=["set Debug to 1"]))
            self.assertEqual(len(h.sockets), 1)
            self.assertEqual([action for action, _ in h.host.commands].count("start"), 1)
            self.assertIn("loaded the save", again["note"])
            self.assertTrue(again["loadedSave"]["playable"])
            self.assertTrue(again["setup"]["ok"])
            calls = [m for m, _ in h.sockets[0].calls]
            self.assertLess(calls.index("Session.loadSave"), calls.index("Console.execute"))
            await h.text("game_stop")
        run(scenario())

    def test_load_save_runs_setup_after_input_is_ready(self):
        async def scenario():
            h = Harness()
            await h.text("game_start")
            loaded = json.loads(await h.text("load_save", name="Fixture", wait=False, setup=["@player getav health"]))
            self.assertTrue(loaded["playable"])
            self.assertEqual(loaded["setup"]["results"][0]["target"], "player")
            await h.text("game_stop")
        run(scenario())

    def flows_harness(self, h):
        h.manager.methods.update({name: {} for name in (
            "World.nearby", "Player.teleport", "Dialogue.close", "Quest.get")})
        socket = h.sockets[0]
        socket.results["World.nearby"] = {"refs": [
            {"refID": "FF000AAA", "name": "Faralda's Guard", "distance": 300},
            {"refID": "0001C19F", "name": "Faralda", "distance": 900},
            {"refID": "0001C1A0", "name": "Ghost", "distance": 50, "dead": True}]}
        socket.results["Dialogue.state"] = {"open": False, "cursor": 3}
        socket.results["Dialogue.start"] = {"opened": True}
        socket.results["Dialogue.select"] = {"text": "Can I join the College?", "cursor": 7}
        socket.results["Dialogue.waitIdle"] = {"status": "topics", "lines": [{"seq": 4, "speaker": "Faralda", "text": "Hm?"}],
                                              "topics": [{"index": 0, "text": "Can I join the College?"}]}
        return socket

    def test_talk_to_finds_approaches_and_picks_topics(self):
        async def scenario():
            h = Harness()
            await h.text("game_start", save="Fixture")
            socket = self.flows_harness(h)
            result = json.loads(await h.text("talk_to", npc="faralda", topics=["join the college"], close=True))
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["npc"]["refID"], "0001C19F")
            self.assertTrue(result["approached"])
            self.assertEqual([s["topic"] for s in result["steps"]], [None, "Can I join the College?"])
            self.assertEqual(result["steps"][0]["lines"], [{"speaker": "Faralda", "text": "Hm?"}])
            self.assertEqual(result["topics"], ["Can I join the College?"])
            self.assertIn(("Player.teleport", {"refID": "0001C19F"}), socket.calls)
            self.assertIn(("Dialogue.waitIdle", {"skip": True, "since": 3}), socket.calls)
            self.assertIn(("Dialogue.waitIdle", {"skip": True, "since": 7}), socket.calls)
            self.assertEqual(socket.calls[-1][0], "Dialogue.close")
            await h.text("game_stop")
        run(scenario())

    def test_talk_to_reports_missing_npc_and_topic(self):
        async def scenario():
            h = Harness()
            await h.text("game_start", save="Fixture")
            socket = self.flows_harness(h)
            missing = json.loads(await h.text("talk_to", npc="Ghost"))
            self.assertFalse(missing["ok"])
            self.assertIn("Faralda", missing["nearbyActors"])
            socket.errors["Dialogue.select"] = {"code": -32010, "message": "No topic matches"}
            result = json.loads(await h.text("talk_to", npc="0001C19F", topics=["Bye"], approach=False))
            self.assertFalse(result["ok"])
            self.assertIn("'Bye' not picked", result["error"])
            self.assertEqual(result["topics"], ["Can I join the College?"])
            self.assertNotIn("Player.teleport", [m for m, _ in socket.calls])
            await h.text("game_stop")
        run(scenario())

    def test_talk_to_continues_or_closes_an_open_conversation(self):
        async def scenario():
            h = Harness()
            await h.text("game_start", save="Fixture")
            socket = self.flows_harness(h)
            socket.results["Dialogue.state"] = {"open": True, "selectable": True, "status": "topics", "cursor": 5,
                                                "speaker": {"name": "Faralda", "refId": "0001C19F"},
                                                "topics": [{"index": 0, "text": "Can I join the College?"}]}
            same = json.loads(await h.text("talk_to", npc="Faralda"))
            self.assertTrue(same["ok"], same)
            self.assertEqual(same["steps"], [])
            self.assertNotIn("Dialogue.close", [m for m, _ in socket.calls])
            socket.results["Dialogue.state"]["speaker"] = {"name": "Orgnar", "refId": "00013486"}
            other = json.loads(await h.text("talk_to", npc="Faralda"))
            self.assertTrue(other["ok"], other)
            self.assertIn("Dialogue.close", [m for m, _ in socket.calls])
            await h.text("game_stop")
        run(scenario())

    def test_talk_to_retries_a_start_that_did_not_open(self):
        async def scenario():
            h = Harness()
            await h.text("game_start", save="Fixture")
            socket = self.flows_harness(h)
            socket.results["Dialogue.start"] = [{"activated": True, "opened": False}, {"opened": True}]
            result = json.loads(await h.text("talk_to", npc="Faralda"))
            self.assertTrue(result["ok"], result)
            self.assertEqual([m for m, _ in socket.calls].count("Dialogue.start"), 2)
            socket.results["Dialogue.start"] = [{"activated": True, "opened": False}]
            failed = json.loads(await h.text("talk_to", npc="Faralda"))
            self.assertFalse(failed["ok"])
            self.assertEqual([m for m, _ in socket.calls].count("Dialogue.start"), 2 + flows.START_ATTEMPTS)
            await h.text("game_stop")
        run(scenario())

    def test_is_speaker(self):
        self.assertTrue(flows.is_speaker({"name": "Orgnar", "refId": "00013486"}, "13486", "Someone"))
        self.assertFalse(flows.is_speaker({"name": "Orgnar", "refId": "00013486"}, "0001C19F", "Orgnar"))
        self.assertTrue(flows.is_speaker({"name": "Orgnar"}, "00013486", "orgnar"))
        self.assertTrue(flows.is_speaker("Orgnar", None, "Orgnar"))
        self.assertFalse(flows.is_speaker(None, "00013486", "Orgnar"))

    def test_quest_check_sets_the_stage_and_waits_for_objectives(self):
        async def scenario():
            h = Harness()
            await h.text("game_start", save="Fixture")
            self.flows_harness(h)
            stage = {"value": 0}
            call = h.manager.call

            async def fake(method, **params):
                if method == "Console.execute" and params["command"].startswith("setstage"):
                    stage["value"] = 20
                    return {"command": params["command"], "lines": []}
                if method == "Quest.get":
                    reads = stage.setdefault("reads", 0) + 1
                    stage["reads"] = reads
                    done = stage["value"] == 20 and reads >= 2
                    return {"editorID": "MGQ01", "stage": 20 if done else 10, "status": "running", "objectives": [
                        {"index": 10, "text": "Talk to Faralda", "state": "completed" if done else "displayed"},
                        {"index": 20, "text": "Enter the College", "state": "displayed" if done else "dormant"}]}
                return await call(method, **params)
            h.manager.call = fake
            result = json.loads(await h.text("quest_check", quest="MGQ01", set_stage=20, stage=20, objectives=[
                {"text": "enter the college", "state": "shown"}, {"index": 10, "state": "completed"}]))
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["quest"]["stage"], 20)
            self.assertEqual(len(result["objectives"]), 2)
            failed = json.loads(await h.text("quest_check", quest="MGQ01", status="completed", timeout_s=0))
            self.assertFalse(failed["ok"])
            self.assertEqual(failed["failures"], [{"status": "running", "expected": "completed"}])
            h.manager.call = call
            await h.text("game_stop")
        run(scenario())

    def test_select_waits_for_the_reply_to_start(self):
        async def scenario():
            h = Harness()
            await h.text("game_start", save="Fixture")
            socket = h.sockets[0]
            socket.results["Dialogue.select"] = {"called": True, "text": "Rumors?", "cursor": 7}
            socket.results["Dialogue.waitIdle"] = {"status": "topics", "lines": [{"seq": 8, "text": "Dragons."}]}
            states = [{"open": True, "phase": "topics", "cursor": 7}] * 3 + [{"open": True, "phase": "speaking", "cursor": 8}]
            order = []
            call = h.manager.call

            async def fake(method, **params):
                order.append(method)
                if method == "Dialogue.state":
                    return states.pop(0) if states else {"open": True, "phase": "speaking", "cursor": 8}
                return await call(method, **params)
            h.manager.call = fake
            result = json.loads(await h.text("dialogue_select", text="rumors", wait=True, skip=True))
            self.assertEqual(result["dialogue"]["lines"], [{"seq": 8, "text": "Dragons."}])
            self.assertEqual(order, ["Dialogue.state", "Dialogue.select", "Dialogue.state", "Dialogue.state", "Dialogue.state",
                                     "Dialogue.waitIdle", "Dialogue.state"])  # the last one: menuLeftOpen check (batch 7)
            h.manager.call = call
            await h.text("game_stop")
        run(scenario())

    def test_objective_failures(self):
        from skyrim_devtools.use.flows import objective_failures, pick_actor

        objectives = [{"index": 0, "text": "Find the book", "state": "failedDisplayed"}]
        self.assertEqual(objective_failures(objectives, [{"text": "BOOK", "state": "shown"}]), [])
        self.assertEqual(objective_failures(objectives, [{"index": 1}])[0]["found"], "no such objective")
        with self.assertRaises(GameError):
            objective_failures(objectives, [{"state": "displayed"}])
        refs = [{"refID": "1", "name": "Lydia's Dog"}, {"refID": "2", "name": "Lydia"}]
        self.assertEqual(pick_actor(refs, "lydia")["refID"], "2")
        self.assertEqual(pick_actor(refs, "0x0000ABCD"), {"refID": "0000ABCD"})

    def test_start_is_idempotent(self):
        async def scenario():
            h = Harness()
            await h.text("game_start")
            again = json.loads(await h.text("game_start"))
            self.assertIn("already running", again["note"])
            self.assertEqual(len(h.sockets), 1)
            await h.text("game_stop")
        run(scenario())

    def test_events_drain_and_wait_for(self):
        async def scenario():
            h = Harness()
            await h.text("game_start", save="Fixture")
            await h.text("open_menu", name="InventoryMenu")
            waited = json.loads(await h.text("wait_for", menu_open="InventoryMenu", event_type="menuOpenClose", timeout_s=2))
            self.assertTrue(waited["ok"])
            drained = json.loads(await h.text("events_drain"))
            self.assertEqual(drained["events"][0]["data"], {"menu": "InventoryMenu", "opening": True})
            self.assertEqual(json.loads(await h.text("events_drain"))["events"], [])
            timeout = json.loads(await h.text("wait_for", event_type="cellChange", timeout_s=0.3, poll_ms=50))
            self.assertFalse(timeout["ok"])
            probe = json.loads(await h.text("wait_for", method="Player.state", path="location.cell", equals="Fixture", timeout_s=1))
            self.assertTrue(probe["ok"])
            await h.text("game_stop")
        run(scenario())

    def test_missing_native_method_degrades(self):
        async def scenario():
            h = Harness()
            await h.text("game_start")
            with self.assertRaises(Exception) as caught:
                await h.text("quest_get", editor_id="MQ101")
            self.assertIn("the plugin DLL is stale", str(caught.exception))
            self.assertIn("deploy", str(caught.exception))
            self.assertEqual(json.loads(await h.text("player_state")), {"location": {"cell": "Fixture"}})
            await h.text("game_stop")
        run(scenario())

    def test_stale_plugin_is_reported(self):
        async def scenario():
            h = Harness()
            started = json.loads(await h.text("game_start"))
            plugin = started["plugin"]
            self.assertTrue(plugin["stale"])
            self.assertIsNone(plugin["buildId"])
            self.assertIn("Quest.get", plugin["missingMethods"])
            self.assertIn("older than", started["warning"])
            self.assertIn("older than", json.loads(await h.text("game_status"))["warning"])
            await h.text("game_stop")
        run(scenario())

    def test_current_plugin_reports_build_id(self):
        from skyrim_devtools.use.manager import REQUIRED_API_LEVEL, curated_methods, plugin_report

        names = curated_methods()
        self.assertIn("Ref.activate", names)
        self.assertIn("Dialogue.waitIdle", names)
        report = plugin_report({"pluginBuild": "abc:123", "apiLevel": REQUIRED_API_LEVEL}, {name: {} for name in names})
        self.assertEqual(report, {"buildId": "abc:123", "apiLevel": REQUIRED_API_LEVEL,
                                  "requiredApiLevel": REQUIRED_API_LEVEL, "missingMethods": [], "stale": False})
        old = plugin_report({"pluginBuild": "abc:123", "apiLevel": REQUIRED_API_LEVEL - 1}, {name: {} for name in names})
        self.assertTrue(old["stale"])
        self.assertIn("API level", old["warning"])
        self.assertIn("deploy", old["fix"])

    def test_screenshot_returns_image(self):
        async def scenario():
            h = Harness()
            await h.text("game_start")
            h.sockets[0].results["Screen.capture"] = {"format": "png", "width": 1, "height": 1,
                                                        "data": base64.b64encode(b"\x89PNG-fake").decode()}
            content = await h.tool("screenshot")
            self.assertEqual(content[0].type, "image")
            self.assertEqual(len(content), 2)
            self.assertEqual(base64.b64decode(content[0].data), b"\x89PNG-fake")
            await h.text("game_stop")
        run(scenario())

    def test_rpc_call_and_errors(self):
        async def scenario():
            h = Harness()
            await h.text("game_start")
            methods = json.loads(await h.text("rpc_methods"))
            self.assertIn("Player.state", [m["name"] for m in methods])
            result = json.loads(await h.text("rpc_call", method="Session.ping", params={}))
            self.assertEqual(result, {"pong": True})
            await h.text("game_stop")
        run(scenario())

    def test_crash_is_reported_with_host_reason(self):
        async def scenario():
            h = Harness()
            await h.text("game_start")
            h.host.status = {"phase": "failed", "reason": "process exited", "exitCode": -1}
            h.sockets[0].kill()
            await asyncio.sleep(0.05)
            with self.assertRaises(Exception) as caught:
                await h.text("snapshot")
            self.assertIn("process exited", str(caught.exception))
            status = json.loads(await h.text("game_status"))
            self.assertEqual(status["phase"], "crashed")
            self.assertEqual(status["crash"]["exitCode"], -1)
            restarted = json.loads(await h.text("game_start"))
            self.assertEqual(restarted["phase"], "running")
            await h.text("game_stop")
        run(scenario())

    def test_reconnects_when_game_survives_link_loss(self):
        async def scenario():
            h = Harness()
            await h.text("game_start")
            h.sockets[0].kill()
            await asyncio.sleep(0.05)
            snap = json.loads(await h.text("snapshot"))
            self.assertIn("playable", snap)
            self.assertEqual(len(h.sockets), 2)
            await h.text("game_stop")
        run(scenario())

    def test_keepalive_detects_crash(self):
        async def scenario():
            h = Harness(keepalive=0.05)
            await h.text("game_start")
            h.host.status = {"phase": "failed", "reason": "gone", "exitCode": 3}
            h.sockets[0].dead = True
            await asyncio.sleep(0.4)
            self.assertEqual(h.manager.phase, "crashed")
            await h.manager.stop()
        run(scenario())

    def test_stop_reports_the_path_taken(self):
        async def scenario():
            h = Harness()
            await h.text("game_start")
            stopped = json.loads(await h.text("game_stop", grace_seconds=30))
            self.assertEqual((stopped["path"], stopped["cleanExit"], h.host.grace), ("graceful", True, 30))
            await h.text("game_start")
            h.host.stop_result = {"phase": "forced", "exitCode": None, "reason": "requested", "stopPath": "killed-after-5s"}
            stopped = json.loads(await h.text("game_stop", grace_seconds=5))
            self.assertEqual((stopped["path"], stopped["cleanExit"]), ("killed-after-5s", False))
        run(scenario())

    def test_crash_on_quit_carries_the_log(self):
        async def scenario():
            h = Harness()
            await h.text("game_start")
            h.host.crash_logs = [{"name": "crash-x.log", "exception": 'Unhandled exception "EXCEPTION_ACCESS_VIOLATION"\tcall [rax]',
                                  "topFrames": ["0 SkyrimSE.exe+1193E59 -> 87837+0x59"]}]
            h.host.stop_result = {"phase": "crashed", "exitCode": 1, "reason": "nonzero-exit", "stopPath": "closing-crashed",
                                  "evidence": "evidence"}
            stopped = json.loads(await h.text("game_stop"))
            self.assertEqual(stopped["path"], "closing-crashed")
            self.assertEqual(stopped["crash"]["log"]["topFrames"][0], "0 SkyrimSE.exe+1193E59 -> 87837+0x59")
            self.assertNotIn("\t", stopped["crash"]["log"]["exception"])
        run(scenario())

    def test_status_reports_crash_log_after_a_silent_crash(self):
        async def scenario():
            h = Harness(keepalive=0.05)
            await h.text("game_start")
            h.host.status = {"phase": "crashed", "reason": "nonzero-exit", "exitCode": 1, "evidence": "evidence"}
            h.host.crash_logs = [{"name": "crash-y.log", "exception": "Unhandled exception", "topFrames": ["0 SkyrimSE.exe+1"]}]
            h.sockets[0].dead = True
            await asyncio.sleep(0.4)
            status = json.loads(await h.text("game_status"))
            self.assertEqual(status["phase"], "crashed")
            self.assertEqual(status["crash"]["log"]["file"], "crash-y.log")
            await h.manager.stop()
        run(scenario())

    def test_start_is_repeated_when_the_engine_dies_at_launch(self):
        async def scenario():
            h = Harness()
            real = h.host.wait_ready
            calls = []

            async def flaky(session_id):
                calls.append(session_id)
                if len(calls) == 1:
                    h.host.status = {"phase": "crashed", "reason": "nonzero-exit", "exitCode": 1}
                    raise RuntimeError("Windows host ended during startup (crashed, nonzero-exit)")
                h.host.status = {"phase": "running", "reason": "", "exitCode": None}
                return await real(session_id)

            h.host.wait_ready = flaky
            started = json.loads(await h.text("game_start"))
            self.assertEqual(started["phase"], "running")
            self.assertEqual(len(started["startRetries"]), 1)
            self.assertEqual(started["startRetries"][0]["exitCode"], 1)
            await h.text("game_stop")
        run(scenario())

    def test_next_attempt_checks_external_processes_and_preserves_initial_crash(self):
        async def scenario():
            h = Harness()
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                run_dir = root / SESSION
                run_dir.mkdir()
                original = root / "crash-first.log"
                original.write_text("first crash")
                h.host.cfg = {"crashDir": root, "runsDir": root}
                checks = []

                async def idle():
                    checks.append("idle")
                    if len(checks) == 2:
                        raise TimeoutError("another Skyrim process is running")

                async def dies(session_id):
                    h.host.status = {"phase": "crashed", "evidence": "evidence"}
                    h.host.crash_logs = [{"name": original.name, "exception": "early failure"}]
                    raise OSError("closed")

                h.host.wait_idle = idle
                h.host.wait_ready = dies
                with self.assertRaisesRegex(GameError, "another Skyrim process"):
                    await h.manager.start()
                status = await h.manager.status()
                self.assertEqual(h.host.commands.count(("start", "headless")), 1)
                crash = status["startRetries"][0]["log"]
                self.assertEqual((run_dir / crash["archivedAs"]).read_text(), "first crash")
        run(scenario())

    def test_dialogue_start_waits_for_3d_and_stable_package_and_retries(self):
        async def scenario():
            h = Harness()
            await h.text("game_start")
            h.manager.methods["Dialogue.ready"] = {}
            socket = h.sockets[0]
            actor = "00000ABC"
            socket.results["Dialogue.ready"] = [{"refId": actor, "ready": False, "reason": "actor-unloaded"},
                {"refId": actor, "ready": True, "package": "travel"},
                {"refId": actor, "ready": True, "package": "idle"}]
            socket.results["Dialogue.state"] = {"open": False}
            socket.results["Dialogue.start"] = [{"opened": False, "reason": "activation-rejected"}, {"opened": True}]
            result = json.loads(await h.text("dialogue_start"))
            self.assertTrue(result["opened"])
            self.assertEqual(result["activationAttempts"], 2)
            relevant = [(name, args) for name, args in socket.calls if name in {"Dialogue.ready", "Dialogue.start"}]
            first_activation = next(i for i, (name, _) in enumerate(relevant) if name == "Dialogue.start")
            self.assertGreaterEqual(first_activation, 4)
            self.assertEqual(relevant[first_activation][1]["refID"], actor)
            await h.manager.stop()
        run(scenario())

    def test_dialogue_wait_correlates_silent_topic_end_then_polls_quest(self):
        async def scenario():
            h = Harness()
            await h.text("game_start")
            socket = h.sockets[0]
            h.manager.subscribed.append("dialogueTopicEnd")
            h.manager.methods["Quest.get"] = {}
            socket.results["Dialogue.select"] = {"called": True, "speaker": {"refId": "ABC"},
                                                 "cursor": 4, "topicId": "DEF", "infoId": "123"}
            socket.results["Dialogue.waitIdle"] = {"status": "topics", "lines": []}
            socket.results["Quest.get"] = [{"stage": 10}, {"stage": 20}]
            selection = json.loads(await h.text("dialogue_select", index=0))
            ticket = selection["topicTicket"]
            h.manager._on_event({"type": "dialogueTopicEnd", "data": {"speaker": {"id": "BAD"}, "infoId": "123"}})
            h.manager._on_event({"type": "dialogueTopicEnd", "data": {"speaker": {"id": "ABC"}, "infoId": "321"}})
            missed = json.loads(await h.text("dialogue_wait", topic_ticket=ticket, timeout_ms=100))
            self.assertEqual(missed["topicEnd"]["reason"], "topic-end-timeout")
            h.manager._on_event({"type": "dialogueTopicEnd", "data": {"speaker": {"id": "ABC"}, "infoId": "123"}})
            result = json.loads(await h.text("dialogue_wait", topic_ticket=ticket, timeout_ms=1000,
                                              after_quest={"quest": "TestQuest", "stage": 20}))
            self.assertTrue(result["ok"])
            self.assertEqual(result["lines"], [])
            self.assertEqual(result["questAction"]["quest"]["stage"], 20)
            await h.manager.stop()
        run(scenario())

    def test_popup_reads_tutorial_text_and_dismisses_only_that_menu(self):
        async def scenario():
            h = Harness()
            await h.text("game_start")
            socket = h.sockets[0]
            h.manager.methods.update({"UI.messageBox": {}, "UI.dump": {}})
            socket.results["UI.messageBox"] = {"open": True}
            tutorial = {"name": "Tutorial Menu", "open": True}
            box = {"name": "MessageBoxMenu", "open": True}
            socket.results["UI.listMenus"] = [[tutorial, box], [tutorial, box], [box]]
            socket.results["UI.dump"] = {"value": {"Title": {"text": "Stamina Low"},
                "Unused": {"text": "Hidden", "_visible": False}}}
            inspect = json.loads(await h.text("popup_inspect"))
            self.assertEqual(inspect["tutorial"]["text"], ["Stamina Low"])
            result = json.loads(await h.text("popup_dismiss", kind="tutorial"))
            self.assertTrue(result["ok"])
            self.assertIn(("UI.closeMenu", {"name": "Tutorial Menu", "wait": True}), socket.calls)
            self.assertNotIn("UI.messageBoxDismiss", [name for name, _ in socket.calls])
            await h.manager.stop()
        run(scenario())

    def test_osv_call_starts_with_nearby_cast_unless_selection_is_requested(self):
        async def scenario():
            h = Harness()
            await h.text("game_start")
            socket = h.sockets[0]
            socket.results["Console.execute"] = [
                {"lines": []}, {"lines": ["OSVCall: StartScriptNearby(demo) = 2"]}]
            nearby = json.loads(await h.text("osv_call", operation="start", key="demo"))
            self.assertEqual((nearby["value"], nearby["cast"], nearby["explicitActorRefs"]), (2, "nearby", []))
            self.assertEqual(socket.calls[-2:], [
                ("Console.execute", {"command": "prid 14", "target": "none"}),
                ("Console.execute", {"command": "OSVCall start demo", "target": "none"})])

            h.manager.methods["Console.selection"] = {}
            socket.results["Console.execute"] = {"lines": ["OSVCall: StartScriptWith(demo) = 3"]}
            selected = json.loads(await h.text("osv_call", operation="start", key="demo", actor="0x1c19f"))
            self.assertEqual((selected["value"], selected["cast"], selected["explicitActorRefs"]),
                             (3, "explicit", ["0001C19F"]))
            self.assertEqual(socket.calls[-1], (
                "Console.execute", {"command": "OSVCall start demo", "target": "none", "selection": "0001C19F"}))
            await h.manager.stop()
        run(scenario())

    def test_talk_to_popup_sweep_stops_at_a_box_without_cancel(self):
        async def scenario():
            h = Harness()
            await h.text("game_start", save="Fixture")
            socket = self.flows_harness(h)
            h.manager.methods.update({method: {} for method in ("UI.messageBox", "UI.messageBoxDismiss")})
            first_box = {"open": True, "text": "First"}
            second_box = {"open": True, "text": "Second"}
            socket.results["UI.messageBox"] = [first_box, second_box]
            socket.results["UI.listMenus"] = [[{"name": "MessageBoxMenu", "open": True}]]
            socket.results["UI.messageBoxDismiss"] = [
                {"dismissed": True}, {"dismissed": False, "reason": "no-cancel-action", "box": second_box}]
            result = json.loads(await h.text("talk_to", npc="Faralda", dismiss_popups=True))
            self.assertFalse(result["ok"])
            self.assertEqual(result["popups"]["dismissed"], ["MessageBoxMenu"])
            self.assertEqual(result["popups"]["blockedBy"]["box"], second_box)
            self.assertNotIn("Dialogue.start", [method for method, _ in socket.calls])
            await h.manager.stop()
        run(scenario())

    def test_osv_call_and_cast_preflight_return_structured_results(self):
        async def scenario():
            h = Harness()
            await h.text("game_start")
            socket = h.sockets[0]
            socket.results["Console.execute"] = {"lines": ["Syntax error", "OSVCall: flag exam = -1"]}
            self.assertEqual(json.loads(await h.text("osv_call", operation="flag", key="exam"))["value"], -1)
            scripts = {"exam": {"pairing": "MFM", "cast": {"player": {}, "guest": {"id": "Onmund"},
                       "teacher": {"id": "Faralda"}}}, "other": {"cast": {}}}
            actors = [{"id": "player"}, {"id": "onmund"}, {"id": "faralda"}, {"id": "unrelated"}]
            h.manager.config["ostimWebPort"] = 8790
            with patch("skyrim_devtools.use.ostim.web_read", side_effect=lambda port, path:
                       scripts if path == "scripts" else actors):
                result = json.loads(await h.text("osv_cast_preflight", story="exam", explicit_character_ids=["Onmund"]))
            self.assertEqual(result["discoveredCast"], actors)
            version = result["versions"][0]
            self.assertEqual(version["actorCount"], 3)
            self.assertEqual(version["missingNearby"], [])
            self.assertEqual([role["role"] for role in version["missingFromExplicitCast"]], ["teacher"])
            self.assertFalse(version["explicitCountMatches"])
            await h.manager.stop()
        run(scenario())

    def test_vn_tools_correlate_live_page_results_and_refusal_ack(self):
        async def scenario(path):
            h = Harness()
            await h.text("game_start")
            h.manager.config["ostimLog"] = str(path)
            socket = h.sockets[0]
            send = socket.send
            state = {"storyId": "demo", "beatId": "a", "lineIndex": 0, "text": "Ready.\nGo.", "choices": []}
            seen = []

            async def respond(raw):
                request = json.loads(raw)
                if request["method"] == "Console.execute":
                    params = request["params"]
                    command, operation, *args, ticket = params["command"].split()
                    self.assertEqual(command, "OSVCall")
                    self.assertEqual(params["target"], "none")
                    seen.append((operation, args, ticket))
                    if operation == "refusal":
                        socket.results["Console.execute"] = {"lines": [
                            f'OSVCall: test {ticket} {json.dumps({"ok": True, "queued": True, "fixture": args[0]})}',
                        ]}
                    else:
                        socket.results["Console.execute"] = {"lines": ["Syntax error"]}
                        result = {
                            "vn-state": {"ok": True, "state": state},
                            "vn-next": {"ok": False, "reason": "last-line", "state": state},
                            "vn-choose": {"ok": True, "chosen": int(args[0]) if args else 0},
                        }[operation]
                        with path.open("a", encoding="utf-8") as handle:
                            handle.write(f'OSVCall: test previous {json.dumps({"ok": False, "reason": "stale"})}\n')
                            handle.write(f"[info] OSVCall: test {ticket} {json.dumps(result)}\n")
                await send(raw)

            socket.send = respond
            self.assertEqual(json.loads(await h.text("vn_state"))["state"], state)
            self.assertEqual(json.loads(await h.text("vn_next"))["reason"], "last-line")
            self.assertEqual(json.loads(await h.text("vn_choose", index=2))["chosen"], 2)
            self.assertEqual(json.loads(await h.text("osv_refusal", fixture="long"))["queued"], True)
            self.assertEqual([(op, args) for op, args, _ in seen],
                             [("vn-state", []), ("vn-next", []), ("vn-choose", ["2"]), ("refusal", ["long"])])
            self.assertEqual(len({ticket for _, _, ticket in seen}), 4)
            await h.manager.stop()

        with tempfile.TemporaryDirectory() as root:
            run(scenario(Path(root) / "OStimVN.log"))

    def test_preflight_reports_missing_live_methods(self):
        async def scenario():
            h = Harness()
            await h.text("game_start")
            with patch("skyrim_devtools.use.server.daemon_state", return_value={"stale": False}):
                result = json.loads(await h.text("game_preflight", required_methods=["Dialogue.start", "Dialogue.ready"]))
            self.assertFalse(result["ok"])
            self.assertEqual(result["missingRequiredMethods"], ["Dialogue.ready"])
            self.assertIn("powershell", result["tools"])
            await h.manager.stop()
        run(scenario())

    def test_dialogue_topic_filter_is_applied_before_native_limit(self):
        async def scenario():
            h = Harness()
            await h.text("game_start")
            socket = h.sockets[0]
            h.manager.methods["Dialogue.topics"] = {}
            socket.results["Dialogue.topics"] = {"topics": [{"text": "That will do."}]}
            result = json.loads(await h.text("dialogue_topics", npc="00000ABC", topic="will", limit=1))
            self.assertEqual(result["topics"], [{"text": "That will do."}])
            params = next(params for name, params in socket.calls if name == "Dialogue.topics")
            self.assertEqual((params["topic"], params["limit"]), ("will", 1))
            await h.manager.stop()
        run(scenario())

    def test_vanity_camera_is_switched_off_at_start(self):
        async def scenario():
            h = Harness()
            await h.text("game_start")
            calls = [c for c in h.sockets[0].calls if c[0] == "Setting.set"]
            self.assertEqual(calls, [("Setting.set", {"name": "fAutoVanityModeDelay:Camera", "value": 86400.0})])
            await h.text("game_stop")
        run(scenario())

    def test_world_inspect_passes_the_reference(self):
        async def scenario():
            h = Harness()
            await h.text("game_start")
            h.sockets[0].results["World.inspect"] = {"refID": "000AA8CB", "openState": None, "angleDeg": {"z": 120.0}}
            text = await h.text("world_inspect", ref_id="000AA8CB")
            self.assertEqual(json.loads(text)["angleDeg"]["z"], 120.0)
            self.assertIn(("World.inspect", {"refID": "000AA8CB"}), h.sockets[0].calls)
            await h.text("game_stop")
        run(scenario())

    def test_screen_capture_zooms_crops_and_restores_fov(self):
        async def scenario():
            h = Harness()
            await h.text("game_start")
            socket = h.sockets[0]
            socket.results["Camera.state"] = {"worldFov": 80.0}
            socket.results["Screen.project"] = {"center": [0.5, 0.5], "inFront": True, "onScreen": True,
                                                "rect": {"x": 0.4, "y": 0.45, "w": 0.2, "h": 0.1}}
            socket.results["Screen.capture"] = {"format": "png", "width": 2, "height": 2,
                                                "data": base64.b64encode(b"\x89PNG-fake").decode()}
            content = await h.tool("screen_capture", ref_id="000AA8CB", zoom=4)
            self.assertEqual(content[0].type, "image")
            methods = [c[0] for c in socket.calls if c[0] != "VN.overlay"]
            self.assertEqual(methods[-6:], ["Camera.lookAt", "Camera.state", "Camera.set", "Screen.project",
                                            "Screen.capture", "Camera.set"])
            fovs = [c[1]["fov"] for c in socket.calls if c[0] == "Camera.set"]
            self.assertEqual(fovs, [20.0, 80.0])
            capture = next(c[1] for c in socket.calls if c[0] == "Screen.capture")
            self.assertFalse(capture["includeUI"])
            self.assertAlmostEqual(capture["crop"]["w"], 0.26)
            await h.tool("screen_capture", region={"x": 0.1, "y": 0.1, "w": 0.3, "h": 0.3}, include_ui=True)
            capture = [c[1] for c in socket.calls if c[0] == "Screen.capture"][-1]
            self.assertTrue(capture["includeUI"])
            self.assertEqual(capture["crop"], {"x": 0.1, "y": 0.1, "w": 0.3, "h": 0.3})
            await h.text("game_stop")
        run(scenario())

    def test_crop_rect_and_zoom(self):
        rect = crop_rect({"center": [0.98, 0.5], "inFront": True, "rect": {"x": 0.96, "y": 0.49, "w": 0.04, "h": 0.02}})
        self.assertEqual(rect["w"], 0.06)
        self.assertAlmostEqual(rect["x"] + rect["w"], 1.0)
        self.assertIsNone(crop_rect({"inFront": False, "rect": {}}))
        self.assertEqual(zoomed_fov(80, 1), 80)
        self.assertEqual(zoomed_fov(80, 100), 5.0)

    def test_dig(self):
        self.assertEqual(dig({"a": [{"b": 5}]}, "a.0.b"), 5)
        self.assertIsNone(dig({"a": []}, "a.2"))


class PerfVerdictTests(unittest.TestCase):
    def test_smooth_session_is_ok(self):
        verdict = perf_verdict({"count": 600, "fps": 60.0, "p50Ms": 16.7, "p99Ms": 17.0, "maxMs": 20.0}, {"hitches": []}, 10)
        self.assertTrue(verdict["ok"])
        self.assertEqual(verdict["warnings"], [])

    def test_slow_session_warns(self):
        hitches = {"hitches": [{"ms": 900, "frame": 5}, {"ms": 300, "frame": 9}], "slowCalls": {"World.nearby": {"count": 1}}}
        verdict = perf_verdict({"count": 80, "fps": 8.0, "p50Ms": 16.7, "p99Ms": 900.0, "maxMs": 900.0}, hitches, 10)
        self.assertFalse(verdict["ok"])
        self.assertEqual(len(verdict["warnings"]), 2)
        self.assertEqual(verdict["worstHitches"][0]["ms"], 900)

    def test_no_frames_warns(self):
        verdict = perf_verdict({"count": 0, "fps": None, "p99Ms": None}, {"hitches": []}, 10)
        self.assertFalse(verdict["ok"])


if __name__ == "__main__":
    unittest.main()
