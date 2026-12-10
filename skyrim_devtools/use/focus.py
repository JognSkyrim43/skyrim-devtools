"""Bring the Skyrim window forward from a process outside the game.

The game must never activate its own window: SetForegroundWindow called on the frame thread runs the
activation messages inside the frame, and a hang followed within a second in two playtests. This module runs in
the MCP process (or in a short-lived child of it) on the game PC and never touches the game's threads.

Windows restricts foreground activation. The server can pass its permission to the helper, which can also
attach briefly to the current foreground thread. Every attempt is checked against GetForegroundWindow.
"""

import argparse
import asyncio
import contextlib
import json
import subprocess
import sys
import time
from pathlib import Path

GAME_IMAGE = "skyrimse.exe"
SW_MINIMIZE = 6
SW_RESTORE = 9
GW_OWNER = 4
GA_ROOT = 2
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
WM_CLOSE = 0x0010
# Windows the helper never minimises: the desktop shell has no title worth hiding and is not a popup.
SHELL_IMAGES = {"explorer.exe", "searchhost.exe", "startmenuexperiencehost.exe", "shellexperiencehost.exe"}


class Win32:
    """The few user32/kernel32 calls the helper needs; tests replace the whole object."""

    def __init__(self):
        import ctypes
        from ctypes import wintypes

        self.ctypes, self.wintypes = ctypes, wintypes
        self.user32 = ctypes.WinDLL("user32", use_last_error=True)
        self.kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self.user32.GetForegroundWindow.restype = wintypes.HWND
        self.user32.GetWindow.restype = wintypes.HWND
        self.user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
        self.user32.IsWindowVisible.argtypes = [wintypes.HWND]
        self.user32.IsIconic.argtypes = [wintypes.HWND]
        self.user32.IsHungAppWindow.argtypes = [wintypes.HWND]
        self.user32.SetForegroundWindow.argtypes = [wintypes.HWND]
        self.user32.AllowSetForegroundWindow.argtypes = [wintypes.DWORD]
        self.user32.PeekMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND,
                                            wintypes.UINT, wintypes.UINT, wintypes.UINT]
        self.user32.BringWindowToTop.argtypes = [wintypes.HWND]
        self.user32.ShowWindowAsync.argtypes = [wintypes.HWND, ctypes.c_int]
        self.user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        self.user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        self.user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        self.user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
        self.user32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        self.user32.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
        self.user32.WindowFromPoint.argtypes = [wintypes.POINT]
        self.user32.WindowFromPoint.restype = wintypes.HWND
        self.user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
        self.user32.GetAncestor.restype = wintypes.HWND
        self.user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
        self.user32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
        self.user32.mouse_event.argtypes = [wintypes.DWORD] * 4 + [wintypes.WPARAM]
        self.kernel32.OpenProcess.restype = wintypes.HANDLE
        self.kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        self.kernel32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
        self.kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        self.kernel32.GetCurrentThreadId.restype = wintypes.DWORD

    def windows(self):
        """Every top-level window as (hwnd, pid, thread id, title, visible, owned)."""
        ctypes, wintypes = self.ctypes, self.wintypes
        found = []

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def visit(hwnd, _):
            found.append(hwnd)
            return True

        self.user32.EnumWindows(visit, 0)
        return [self.describe(hwnd) for hwnd in found]

    def describe(self, hwnd):
        if not hwnd:
            return (0, 0, 0, "", False, False)
        ctypes, wintypes = self.ctypes, self.wintypes
        pid = wintypes.DWORD()
        thread = self.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        title = ctypes.create_unicode_buffer(256)
        self.user32.GetWindowTextW(hwnd, title, 256)
        return (hwnd, pid.value, thread, title.value, bool(self.user32.IsWindowVisible(hwnd)),
                bool(self.user32.GetWindow(hwnd, GW_OWNER)))

    def image_name(self, pid):
        ctypes, wintypes = self.ctypes, self.wintypes
        handle = self.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return ""
        try:
            buffer = ctypes.create_unicode_buffer(1024)
            size = wintypes.DWORD(len(buffer))
            if self.kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
                return buffer.value.rsplit("\\", 1)[-1].lower()
            return ""
        finally:
            self.kernel32.CloseHandle(handle)

    def foreground(self):
        return self.describe(self.user32.GetForegroundWindow())

    def is_hung(self, hwnd):
        return bool(self.user32.IsHungAppWindow(hwnd))

    def is_iconic(self, hwnd):
        return bool(self.user32.IsIconic(hwnd))

    def show_async(self, hwnd, command):
        """Posts the request; unlike ShowWindow it does not wait for the game's message loop."""
        self.user32.ShowWindowAsync(hwnd, command)

    def post_close(self, hwnd):
        """Ask a window to close (WM_CLOSE, as its X button does); never terminates a process."""
        self.user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)

    def current_thread(self):
        return self.kernel32.GetCurrentThreadId()

    def attach(self, mine, other, on):
        if on:
            # A console-less Python worker may not have an input queue yet. PM_NOREMOVE leaves messages alone.
            msg = self.wintypes.MSG()
            self.user32.PeekMessageW(self.ctypes.byref(msg), None, 0, 0, 0)
        return bool(self.user32.AttachThreadInput(mine, other, on))

    def allow_foreground(self, pid):
        self.user32.AllowSetForegroundWindow(pid)

    def set_foreground(self, hwnd):
        ok = bool(self.user32.SetForegroundWindow(hwnd))
        self.user32.BringWindowToTop(hwnd)
        return ok

    def click_client(self, hwnd):
        """Click an exposed point in the game client. Never click an overlapping window."""
        u, w = self.user32, self.wintypes
        byref = self.ctypes.byref
        # WindowFromPoint and cursor coordinates must agree with ClientToScreen on mixed-DPI monitors.
        u.SetThreadDpiAwarenessContext.argtypes = [w.HANDLE]
        u.SetThreadDpiAwarenessContext.restype = w.HANDLE
        dpi = u.SetThreadDpiAwarenessContext(-4)  # PER_MONITOR_AWARE_V2
        try:
            rect, cursor = w.RECT(), w.POINT()
            if not u.GetClientRect(hwnd, byref(rect)) or not u.GetCursorPos(byref(cursor)):
                return False
            if rect.right < 16 or rect.bottom < 16 or u.GetAsyncKeyState(1) & 0x8000:
                return False
            for x, y in ((0.5, 0.5), (0.25, 0.5), (0.75, 0.5), (0.5, 0.25), (0.5, 0.75)):
                point = w.POINT(int(rect.right * x), int(rect.bottom * y))
                if not u.ClientToScreen(hwnd, byref(point)) or u.GetAncestor(u.WindowFromPoint(point), GA_ROOT) != hwnd:
                    continue
                if not u.SetCursorPos(point.x, point.y):
                    continue
                try:
                    actual = w.POINT()
                    if not u.GetCursorPos(byref(actual)) or u.GetAncestor(u.WindowFromPoint(actual), GA_ROOT) != hwnd:
                        continue
                    u.mouse_event(0x0002, 0, 0, 0, 0)  # LEFTDOWN
                    u.mouse_event(0x0004, 0, 0, 0, 0)  # LEFTUP
                    return True
                finally:
                    u.SetCursorPos(cursor.x, cursor.y)
            return False
        finally:
            if dpi:
                u.SetThreadDpiAwarenessContext(dpi)


def find_game_window(api, pid=None):
    """The visible, unowned top-level window of SkyrimSE.exe (or of `pid`), or None."""
    for hwnd, window_pid, _, title, visible, owned in api.windows():
        if not visible or owned or not title:
            continue
        if pid is not None:
            if window_pid == pid:
                return hwnd
        elif api.image_name(window_pid) == GAME_IMAGE:
            return hwnd
    return None


def _state(api, hwnd, **extra):
    owner, owner_pid, _, owner_title, _, _ = api.foreground()
    _, game_pid, *_ = api.describe(hwnd) if hwnd else (0, 0)
    foreground = bool(hwnd) and owner == hwnd
    out = {"ok": foreground, "foreground": foreground,
           "foregroundPid": owner_pid, "foregroundTitle": owner_title, "gamePid": game_pid,
           "headless": False, "where": "host", **extra}
    if hwnd and owner != hwnd and owner_pid:
        out["foregroundImage"] = api.image_name(owner_pid)
    return out


def _wait_for(check, seconds, sleep):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if check():
            return True
        sleep(0.05)
    return check()


def _attach_and_activate(api, hwnd):
    owner, _, theirs, _, _, _ = api.foreground()
    mine = api.current_thread()
    attached = bool(theirs) and theirs != mine and not api.is_hung(owner) and api.attach(mine, theirs, True)
    try:
        api.set_foreground(hwnd)
    finally:
        if attached:
            api.attach(mine, theirs, False)


def focus_window(api=None, pid=None, sleep=time.sleep):
    """Ask Windows to put the game window in front and report who has the foreground afterwards.

    Never activates a window that is not answering (the attempt itself can stall), never synthesises a key."""
    api = api or Win32()
    hwnd = find_game_window(api, pid)
    if hwnd is None:
        return {**_state(api, None), "reason": "no-window"}
    if api.is_hung(hwnd):
        return {**_state(api, hwnd), "reason": "not-responding"}
    if api.foreground()[0] == hwnd:
        return {**_state(api, hwnd), "method": "already"}

    def in_front():
        return api.foreground()[0] == hwnd

    if api.is_iconic(hwnd):
        api.show_async(hwnd, SW_RESTORE)
        _wait_for(lambda: not api.is_iconic(hwnd), 0.2, sleep)
    api.set_foreground(hwnd)
    if _wait_for(in_front, 0.15, sleep):
        return {**_state(api, hwnd), "method": "set-foreground"}
    # A shell toast can hold foreground ownership through AttachThreadInput or stall the
    # attached activation call. Try the physical input path first in that case.
    owner, owner_pid, _, owner_title, _, _ = api.foreground()
    image = api.image_name(owner_pid) if owner_pid else ""
    clicked = owner and image == "shellexperiencehost.exe" and api.click_client(hwnd)
    if clicked:
        if _wait_for(in_front, 0.25, sleep):
            return _state(api, hwnd, method="clicked-game", blockedBy={"image": image, "title": owner_title, "pid": owner_pid})
    _attach_and_activate(api, hwnd)
    if _wait_for(in_front, 0.2, sleep):
        return {**_state(api, hwnd), "method": "attach-input"}

    api.show_async(hwnd, SW_MINIMIZE)
    _wait_for(lambda: api.is_iconic(hwnd), 0.2, sleep)
    api.show_async(hwnd, SW_RESTORE)
    _wait_for(lambda: not api.is_iconic(hwnd), 0.2, sleep)
    if not in_front():
        _attach_and_activate(api, hwnd)
    if _wait_for(in_front, 0.2, sleep):
        return {**_state(api, hwnd), "method": "minimize-restore"}

    # Minimize the blocker once. Windows may give the foreground to a different app, so read its thread again.
    owner, owner_pid, _, owner_title, _, _ = api.foreground()
    image = api.image_name(owner_pid) if owner_pid else ""
    extra = {"method": "minimize-restore"}
    if owner and owner != hwnd and image not in SHELL_IMAGES and not api.is_hung(owner):
        api.show_async(owner, SW_MINIMIZE)
        if _wait_for(lambda: api.is_iconic(owner), 0.25, sleep):
            extra["minimized"] = {"image": image, "title": owner_title, "pid": owner_pid}
        if not in_front():
            _attach_and_activate(api, hwnd)
        _wait_for(in_front, 0.2, sleep)
        extra["method"] = "minimized-foreign-window"
    if not clicked and not in_front() and not api.is_iconic(hwnd) and not api.is_hung(hwnd) and api.click_client(hwnd):
        _wait_for(in_front, 0.25, sleep)
        extra["method"] = "clicked-game"
        if in_front():
            extra["blockedBy"] = {"image": image, "title": owner_title, "pid": owner_pid}
    state = _state(api, hwnd, **extra)
    if not state["foreground"]:
        state.update(reason="foreground-denied", blockedBy={"image": state.get("foregroundImage", ""),
                     "title": state["foregroundTitle"], "pid": state["foregroundPid"]},
                     hint="Dismiss the foreground window or switch to Skyrim by hand, then call game_focus again.")
    return state


def focus_status_now(api=None, pid=None):
    """Who has the foreground right now, read in this process (a few user32 reads, no activation, nothing that can
    block on the game). {"ok": True, "method": "already"} when the game window is in front; None when it cannot be read."""
    try:
        api = api or Win32()
        hwnd = find_game_window(api, pid)
        if hwnd is None:
            return None
        state = _state(api, hwnd)
        if state["foreground"]:
            state["method"] = "already"
        return state
    except Exception:
        return None


async def focus_game(pid=None, timeout=6.0):
    """focus_window in a child process: a window that stops answering can block the call, and a stuck child is
    killed instead of taking the MCP server down with it."""
    # Run this checkout's file. On Windows the venv launcher may insert a second process, which would give
    # AllowSetForegroundWindow and timeout cleanup the launcher's PID instead of the window worker's PID.
    windows = sys.platform == "win32"
    python = sys._base_executable if windows else sys.executable
    command = [python, "-I", str(Path(__file__).resolve()), "--wait-for-parent"]
    if pid is not None:
        command += ["--pid", str(pid)]
    child = await asyncio.create_subprocess_exec(
        *command, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        creationflags=subprocess.CREATE_NO_WINDOW if windows else 0)
    try:
        if windows:
            Win32().allow_foreground(child.pid)
        # Closing stdin releases the worker after the parent has tried to pass foreground rights to it.
        out, err = await asyncio.wait_for(child.communicate(input=b""), timeout)
    except (TimeoutError, asyncio.CancelledError) as error:
        with contextlib.suppress(ProcessLookupError):
            child.kill()
        await child.communicate()
        if isinstance(error, asyncio.CancelledError):
            raise
        result = {"reason": "focus-timeout"}
    else:
        if child.returncode == 0:
            return json.loads(out)
        result = {"reason": "focus-failed", "error": err.decode(errors="replace").strip()[-300:]}
    state = focus_status_now(pid=pid) or {"ok": False, "foreground": False, "headless": False, "where": "host"}
    if state["foreground"]:
        return {**state, "note": f"The helper reported {result['reason']}, but Skyrim is in the foreground."}
    return {**state, **result}


def main(argv=None):
    parser = argparse.ArgumentParser(description="Bring the Skyrim window to the foreground without injecting keys")
    parser.add_argument("--pid", type=int)
    parser.add_argument("--wait-for-parent", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.wait_for_parent:
        sys.stdin.buffer.read()
    print(json.dumps(focus_window(pid=args.pid)))


if __name__ == "__main__":
    main()
