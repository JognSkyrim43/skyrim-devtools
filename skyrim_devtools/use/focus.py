"""Bring the Skyrim window forward from a process outside the game.

The game must never activate its own window: SetForegroundWindow called on the frame thread runs the
activation messages inside the frame, and a hang followed within a second in two playtests. This module runs in
the MCP process (or in a short-lived child of it) on the game PC and never touches the game's threads.

Windows only lets the process that owns the foreground hand it over, so the helper attaches its input queue to
the current foreground thread for the length of one SetForegroundWindow call (AttachThreadInput). No key is
injected: a synthetic Alt press would also be a press of whatever the mod under test binds to Alt.
"""

import argparse
import asyncio
import contextlib
import json
import sys
import time

GAME_IMAGE = "skyrimse.exe"
SW_MINIMIZE = 6
SW_RESTORE = 9
GW_OWNER = 4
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
        self.user32.BringWindowToTop.argtypes = [wintypes.HWND]
        self.user32.ShowWindowAsync.argtypes = [wintypes.HWND, ctypes.c_int]
        self.user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        self.user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        self.user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        self.user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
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
        return bool(self.user32.AttachThreadInput(mine, other, on))

    def set_foreground(self, hwnd):
        ok = bool(self.user32.SetForegroundWindow(hwnd))
        self.user32.BringWindowToTop(hwnd)
        return ok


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
    out = {"ok": bool(hwnd) and owner == hwnd, "foreground": bool(hwnd) and owner == hwnd,
           "foregroundPid": owner_pid, "foregroundTitle": owner_title, "gamePid": game_pid,
           "headless": False, "where": "host", **extra}
    if hwnd and owner != hwnd and owner_pid:
        out["foregroundImage"] = api.image_name(owner_pid)
    return out


def _settle(api, hwnd, seconds=0.4, sleep=time.sleep):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if api.foreground()[0] == hwnd:
            return True
        sleep(0.05)
    return api.foreground()[0] == hwnd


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
    if api.is_iconic(hwnd):
        api.show_async(hwnd, SW_RESTORE)
        sleep(0.1)
    method = "attach-input"
    current = api.foreground()
    mine, theirs = api.current_thread(), current[2]
    attached = bool(theirs) and theirs != mine and api.attach(mine, theirs, True)
    try:
        api.set_foreground(hwnd)
    finally:
        if attached:
            api.attach(mine, theirs, False)
    if not _settle(api, hwnd, sleep=sleep):
        # last resort that needs no input at all: a minimise/restore cycle activates the restored window
        method = "minimize-restore"
        api.show_async(hwnd, SW_MINIMIZE)
        sleep(0.25)
        api.show_async(hwnd, SW_RESTORE)
        sleep(0.25)
        api.set_foreground(hwnd)
        _settle(api, hwnd, sleep=sleep)
    extra = {}
    if api.foreground()[0] != hwnd:
        # A foreign window (a Windows update popup, a toast host, an installer) still holds the foreground and
        # refuses to hand it over. Minimise it (never close or kill it: it is the user's), then ask again.
        owner, owner_pid, _, owner_title, _, _ = api.foreground()
        image = api.image_name(owner_pid) if owner_pid else ""
        extra["blockedBy"] = {"image": image, "title": owner_title, "pid": owner_pid}
        if owner and image not in SHELL_IMAGES and not api.is_hung(owner):
            api.show_async(owner, SW_MINIMIZE)
            sleep(0.3)
            api.set_foreground(hwnd)
            if _settle(api, hwnd, sleep=sleep):
                method = "minimized-foreign-window"
                extra["minimized"] = extra["blockedBy"]
        if api.foreground()[0] != hwnd:
            extra["hint"] = (f"{image or 'a foreign process'} ({owner_title or 'no title'}, pid {owner_pid}) holds the "
                             "foreground and would not give it up. Dismiss it by hand (a Windows update/notification "
                             "popup), or Alt-Tab to Skyrim once; then call game_focus again.")
    return {**_state(api, hwnd), "method": method, **extra}


def focus_status_now(api=None, pid=None):
    """Who has the foreground right now, read in this process (a few user32 reads, no activation, nothing that can
    block on the game). {"ok": True, "method": "already"} when the game window is in front; None when it cannot be read."""
    try:
        api = api or Win32()
        hwnd = find_game_window(api, pid)
        if hwnd is None:
            return None
        return {**_state(api, hwnd), **({"method": "already"} if api.foreground()[0] == hwnd else {})}
    except Exception:
        return None


async def focus_game(pid=None, timeout=6.0):
    """focus_window in a child process: a window that stops answering can block the call, and a stuck child is
    killed instead of taking the MCP server down with it."""
    command = [sys.executable, "-I", "-m", "skyrim_devtools.use.focus"]
    if pid is not None:
        command += ["--pid", str(pid)]
    child = await asyncio.create_subprocess_exec(
        *command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(child.communicate(), timeout)
    except asyncio.TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            child.kill()
        with contextlib.suppress(Exception):
            await child.wait()
        return {"ok": False, "foreground": False, "reason": "focus-timeout", "headless": False, "where": "host"}
    if child.returncode != 0:
        return {"ok": False, "foreground": False, "reason": "focus-failed", "headless": False, "where": "host",
                "error": err.decode(errors="replace").strip()[-300:]}
    return json.loads(out.decode())


def main(argv=None):
    parser = argparse.ArgumentParser(description="Bring the Skyrim window to the foreground without injecting keys")
    parser.add_argument("--pid", type=int)
    args = parser.parse_args(argv)
    print(json.dumps(focus_window(pid=args.pid)))


if __name__ == "__main__":
    main()
