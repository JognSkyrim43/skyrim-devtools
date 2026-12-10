import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from skyrim_devtools.use import focus, hang

GAME, OTHER = 100, 200
POPUP = OTHER
REAL_SLEEP = asyncio.sleep


def quick_sleep(_):
    return REAL_SLEEP(0)


def no_sleep(_):
    return None


class FakeWin32:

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
        if command == focus.SW_MINIMIZE:
            self.iconic = True
        elif command == focus.SW_RESTORE:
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


class FocusTests(unittest.TestCase):

    def test_attaches_to_the_foreground_thread_for_one_call_and_detaches(self):
        api = FakeWin32()
        state = focus.focus_window(api, sleep=no_sleep)
        self.assertTrue(state["ok"])
        self.assertEqual(state["method"], "attach-input")
        self.assertEqual(state["where"], "host")
        self.assertEqual(api.calls, [("set_foreground", GAME, False), ("attach", 80, True),
                                     ("set_foreground", GAME, True), ("attach", 80, False)])
        self.assertFalse(api.attached)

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


class Win:

    def __init__(self, yields_when_minimized=True, image="pickerhost.exe"):
        self.table = {GAME: (GAME, 7, 70, "Skyrim Special Edition", True, False),
                      POPUP: (POPUP, 8, 80, "We've got an update for you", True, False),
                      400: (400, 9, 90, "Another app", True, False)}
        self.front, self.image = POPUP, image
        self.yields, self.minimized, self.calls = yields_when_minimized, set(), []
        self.attached_to = 0
        self.yields_on_click = False

    def windows(self): return list(self.table.values())

    def describe(self, h): return self.table.get(h, (0, 0, 0, "", False, False))

    def image_name(self, pid): return "skyrimse.exe" if pid == 7 else self.image

    def foreground(self): return self.describe(self.front)

    def is_hung(self, h): return False

    def is_iconic(self, h): return h in self.minimized

    def current_thread(self): return 1

    def attach(self, a, b, on):
        self.attached_to = b if on else 0
        return True

    def show_async(self, h, command):
        self.calls.append(("show", h, command))
        if command == focus.SW_MINIMIZE and (h != POPUP or self.yields):
            self.minimized.add(h)
            if h == POPUP:
                self.front = 400
        elif command == focus.SW_RESTORE:
            self.minimized.discard(h)

    def set_foreground(self, h):
        if h == GAME and self.attached_to == 90:
            self.front = GAME
        return self.front == h

    def click_client(self, h):
        self.calls.append(("click", h))
        if self.yields_on_click:
            self.front = h
        return True


class FocusForeign(unittest.TestCase):

    def test_notification_gets_a_game_click_before_a_minimize_or_attach(self):
        api = Win(yields_when_minimized=False, image="shellexperiencehost.exe")
        api.yields_on_click = True
        with patch.object(focus.time, "monotonic", side_effect=iter(range(1000))):
            result = focus.focus_window(api, sleep=no_sleep)
        self.assertTrue(result["foreground"])
        self.assertEqual(result["method"], "clicked-game")
        self.assertEqual(result["blockedBy"]["image"], "shellexperiencehost.exe")
        self.assertEqual(api.calls, [("click", GAME)])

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
        self.assertFalse(result["foreground"])
        self.assertEqual(result["blockedBy"]["title"], "We've got an update for you")
        self.assertEqual(result["reason"], "foreground-denied")
        self.assertEqual(result["foregroundImage"], "pickerhost.exe")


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


if __name__ == "__main__":
    unittest.main()
