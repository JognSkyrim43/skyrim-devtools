import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from skyrim_devtools.use import focus, hang
from skyrim_devtools.use.manager import GameManager
from tests.test_use import SESSION, FakeHost, Harness, run

GAME, OTHER = 100, 200
REAL_SLEEP = asyncio.sleep


def quick_sleep(_):
    return REAL_SLEEP(0)


class FakeWin32:
    """Windows as tuples (hwnd, pid, thread, title, visible, owned); records every call that changes state."""

    def __init__(self, foreground=OTHER, iconic=False, hung=False, accepts_attach=True, accepts_restore=False):
        self.table = {GAME: (GAME, 7, 70, "Skyrim Special Edition", True, False),
                      OTHER: (OTHER, 8, 80, "Terminal", True, False),
                      300: (300, 7, 70, "Skyrim helper", True, True)}
        self.front, self.iconic, self.hung = foreground, iconic, hung
        self.accepts_attach, self.accepts_restore = accepts_attach, accepts_restore
        self.attached = False
        self.calls = []

    def windows(self):
        return list(self.table.values())

    def describe(self, hwnd):
        return self.table.get(hwnd, (0, 0, 0, "", False, False))

    def image_name(self, pid):
        return "skyrimse.exe" if pid == 7 else "windowsterminal.exe"

    def foreground(self):
        return self.describe(self.front)

    def is_hung(self, hwnd):
        return self.hung

    def is_iconic(self, hwnd):
        return self.iconic

    def show_async(self, hwnd, command):
        self.calls.append(("show", command))
        if command == focus.SW_RESTORE:
            self.iconic = False
            if self.accepts_restore and hwnd == GAME:
                self.front = GAME

    def current_thread(self):
        return 1

    def attach(self, mine, other, on):
        self.calls.append(("attach", other, on))
        self.attached = on
        return True

    def set_foreground(self, hwnd):
        self.calls.append(("set_foreground", hwnd, self.attached))
        if self.attached and self.accepts_attach:
            self.front = hwnd
        return self.front == hwnd


def no_sleep(_):
    return None


class FocusTests(unittest.TestCase):
    def test_finds_the_unowned_visible_skyrim_window_by_image_name(self):
        self.assertEqual(focus.find_game_window(FakeWin32()), GAME)
        self.assertEqual(focus.find_game_window(FakeWin32(), pid=7), GAME)
        self.assertIsNone(focus.find_game_window(FakeWin32(), pid=99))

    def test_attaches_to_the_foreground_thread_for_one_call_and_detaches(self):
        api = FakeWin32()
        state = focus.focus_window(api, sleep=no_sleep)
        self.assertTrue(state["ok"])
        self.assertEqual(state["method"], "attach-input")
        self.assertEqual(state["where"], "host")
        self.assertEqual(api.calls, [("attach", 80, True), ("set_foreground", GAME, True), ("attach", 80, False)])
        self.assertFalse(api.attached)

    def test_restores_a_minimised_window_without_waiting_for_the_game(self):
        api = FakeWin32(iconic=True)
        self.assertTrue(focus.focus_window(api, sleep=no_sleep)["ok"])
        self.assertEqual(api.calls[0], ("show", focus.SW_RESTORE))

    def test_does_nothing_when_the_game_already_has_the_foreground(self):
        api = FakeWin32(foreground=GAME)
        state = focus.focus_window(api, sleep=no_sleep)
        self.assertEqual((state["ok"], state["method"]), (True, "already"))
        self.assertEqual(api.calls, [])

    def test_leaves_a_window_that_is_not_answering_alone(self):
        api = FakeWin32(hung=True)
        state = focus.focus_window(api, sleep=no_sleep)
        self.assertEqual((state["ok"], state["reason"]), (False, "not-responding"))
        self.assertEqual(api.calls, [])

    def test_falls_back_to_minimise_restore_and_never_injects_a_key(self):
        api = FakeWin32(accepts_attach=False, accepts_restore=True)
        with patch.object(focus.time, "monotonic", side_effect=iter(range(0, 1000, 1))):
            state = focus.focus_window(api, sleep=no_sleep)
        self.assertTrue(state["ok"])
        self.assertEqual(state["method"], "minimize-restore")
        self.assertIn(("show", focus.SW_MINIMIZE), api.calls)
        self.assertFalse(hasattr(api, "keybd_event"))

    def test_no_window_is_reported(self):
        api = FakeWin32()
        api.table.pop(GAME)
        api.table.pop(300)
        state = focus.focus_window(api, sleep=no_sleep)
        self.assertEqual((state["ok"], state["reason"]), (False, "no-window"))

    def test_the_source_has_no_synthetic_alt_or_in_game_activation(self):
        for name in ("focus.py", "hang.py"):
            text = (Path(focus.__file__).parent / name).read_text(encoding="utf-8")
            self.assertNotIn("VK_MENU", text)
            self.assertNotIn("0x12", text)
        window = (Path(__file__).parent.parent / "native" / "window.cpp").read_text(encoding="utf-8")
        body = window[window.index("Json Focus()"):window.index("Json Place(")]
        self.assertNotIn("SetForegroundWindow(window)", body.replace("// Hand", ""))
        self.assertEqual(body.count("SetForegroundWindow(GetShellWindow())"), 1)  # only the worker-thread hand-off


class HangEvidenceTests(unittest.TestCase):
    def folder(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return Path(tmp.name)

    def test_copy_keeps_logs_and_skips_minidumps_and_oversize_files(self):
        root = self.folder()
        source = root / "SKSE"
        (source / "sub").mkdir(parents=True)
        (source / "Magelight.log").write_text("stall")
        (source / "sub" / "ui.json").write_text("{}")
        (source / "crash.dmp").write_bytes(b"x")
        (source / "big.log").write_bytes(b"x" * 20)
        result = hang.copy_skse_logs(source, root / "out", max_bytes=10)
        self.assertEqual(result["files"], 2)
        self.assertEqual(sorted(result["skipped"]), ["big.log", "crash.dmp"])
        self.assertEqual((root / "out" / "sub" / "ui.json").read_text(), "{}")
        self.assertIn("error", hang.copy_skse_logs(root / "missing", root / "out2"))

    def test_thread_dump_presses_the_configured_keys_and_waits_for_the_file(self):
        root = self.folder()
        pressed = []

        def press(keys):
            pressed.append(keys)
            (root / "threaddump-20261206-130000.log").write_text("all threads")

        async def scenario():
            with patch.object(hang.asyncio, "sleep", new=quick_sleep):
                return await hang.thread_dump(root, press=press, wait=5, close_viewer=lambda name: 1)

        result = run(scenario())
        self.assertEqual(pressed, [(17, 16, 123)])
        self.assertEqual(result, {"file": "threaddump-20261206-130000.log", "viewerClosed": 1})

    def test_thread_dump_reports_when_no_file_appears(self):
        root = self.folder()
        result = run(hang.thread_dump(root, press=lambda keys: None, wait=0))
        self.assertIn("no threaddump-* file", result["error"])


class LocalHost(FakeHost):
    def __init__(self, crash_dir, runs_dir):
        super().__init__()
        self.cfg = {"crashDir": str(crash_dir), "runsDir": str(runs_dir)}


class ManagerEvidenceTests(unittest.TestCase):
    def build(self, health):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        crash, runs = root / "SKSE", root / "runs"
        crash.mkdir()
        (crash / "OStimVN.log").write_text("scene")
        h = Harness()
        h.host = LocalHost(crash, runs)
        h.host.health = health
        h.manager.host = h.host
        presses = []

        def press(keys):
            presses.append(keys)
            (crash / "threaddump-1.log").write_text("threads")

        return h, crash, runs, presses, press

    def test_stop_of_a_hung_game_saves_a_thread_dump_and_the_logs_first(self):
        h, crash, runs, presses, press = self.build({"running": True, "responding": False})
        order = []

        async def scenario():
            await h.text("game_start", save="Fixture")
            original = h.host.stop

            async def stop(session_id, grace=12):
                order.append(("host.stop", len(presses)))
                return await original(session_id, grace)

            h.host.stop = stop
            with patch.object(hang, "press_keys", press), patch.object(hang.asyncio, "sleep", new=quick_sleep), \
                    patch.object(hang, "close_dump_viewers", lambda name: None):
                return json.loads(await h.text("game_stop"))

        result = run(scenario())
        self.assertEqual(order, [("host.stop", 1)])  # the dump was requested before the host killed anything
        evidence = result["hangEvidence"]
        self.assertTrue(evidence["notResponding"])
        self.assertEqual(evidence["threadDump"], {"file": "threaddump-1.log", "viewerClosed": None})
        saved = runs / SESSION / "evidence" / "skse-stop"
        self.assertEqual((saved / "OStimVN.log").read_text(), "scene")
        self.assertEqual((saved / "threaddump-1.log").read_text(), "threads")

    def test_a_responding_game_gets_no_dump_and_no_copy_on_a_clean_stop(self):
        h, crash, runs, presses, press = self.build({"running": True, "responding": True})

        async def scenario():
            await h.text("game_start", save="Fixture")
            with patch.object(hang, "press_keys", press):
                return json.loads(await h.text("game_stop"))

        result = run(scenario())
        self.assertNotIn("hangEvidence", result)
        self.assertEqual(presses, [])
        self.assertFalse((runs / SESSION).exists())

    def test_relaunch_after_a_crash_copies_the_logs_before_the_next_launch(self):
        h, crash, runs, presses, press = self.build({"running": False})

        async def scenario():
            await h.text("game_start", save="Fixture")
            h.manager.phase = "crashed"
            h.manager.session = None
            h.sockets[-1].menus = {"Main Menu"}  # the relaunched game starts at its main menu
            seen = []
            original = h.host.command

            async def command(action, *args, **kwargs):
                if action == "start":
                    seen.append((runs / SESSION / "evidence" / "skse-relaunch" / "OStimVN.log").is_file())
                return await original(action, *args, **kwargs)

            h.host.command = command
            await h.text("game_start")
            return seen

        self.assertEqual(run(scenario()), [True])

    def test_a_remote_host_skips_the_local_copy(self):
        h, crash, runs, presses, press = self.build({"running": True, "responding": False})
        h.host.ssh = ["ssh"]

        async def scenario():
            await h.text("game_start", save="Fixture")
            with patch.object(hang, "press_keys", press):
                return json.loads(await h.text("game_stop"))

        self.assertNotIn("hangEvidence", run(scenario()))
        self.assertEqual(presses, [])

    def test_game_hang_dump_tool_saves_without_stopping_the_game(self):
        h, crash, runs, presses, press = self.build({"running": True, "responding": True})

        async def scenario():
            await h.text("game_start", save="Fixture")
            with patch.object(hang, "press_keys", press), patch.object(hang.asyncio, "sleep", new=quick_sleep):
                result = json.loads(await h.text("game_hang_dump"))
            self.assertTrue(h.manager.alive)
            return result

        result = run(scenario())
        self.assertEqual(result["label"], "manual")
        self.assertEqual(len(presses), 1)


if __name__ == "__main__":
    unittest.main()
