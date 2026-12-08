"""Evidence for a game that stopped answering: CrashLogger's thread dump and a copy of the SKSE log folder.

A hung main thread cannot say what it waits for; only a dump of every thread can. CrashLogger writes one when
its hotkey (Thread Dump Hotkey in CrashLogger.ini, Ctrl+Shift+F12 = VK 17, 16, 123) is pressed: its monitor
thread polls GetAsyncKeyState, so a key injected from this process reaches it whichever window has the focus.
Plugin logs (Magelight, OStim VN, SkyrimNet ...) are overwritten by the next launch, so they are copied first.
"""

import asyncio
import shutil
import time
from pathlib import Path

THREAD_DUMP_KEYS = (17, 16, 123)
DUMP_WAIT_SECONDS = 20.0
DUMP_PATTERN = "threaddump-*"
KEYEVENTF_KEYUP = 2
MAX_LOG_BYTES = 200 * 1024 * 1024


def press_keys(keys):
    """Hold the virtual keys down together for a moment, then release them in reverse order.
    This is the only synthetic input the harness sends; it is used for the thread dump and nothing else."""
    import ctypes

    user32 = ctypes.WinDLL("user32")
    for key in keys:
        user32.keybd_event(key, 0, 0, 0)
        time.sleep(0.03)
    time.sleep(0.4)  # the monitor thread polls, so the combination must be held across a poll
    for key in reversed(keys):
        user32.keybd_event(key, 0, KEYEVENTF_KEYUP, 0)
        time.sleep(0.03)


VIEWER_IMAGES = {"notepad.exe", "notepad++.exe", "wordpad.exe", "code.exe"}
VIEWER_WAIT_SECONDS = 12.0


def close_dump_viewers(name, api=None, wait=VIEWER_WAIT_SECONDS, sleep=time.sleep):
    """CrashLogger opens a new dump in the default text viewer (Auto Open Crash Log) and that window takes the
    foreground from a windowed game. Close the viewer windows that show this very file (title holds its name):
    the file stays on disk, nothing else is touched. Returns how many windows were closed."""
    from .focus import Win32

    try:
        api = api or Win32()
        stem = Path(name).stem.casefold()
        closed = set()
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            for hwnd, pid, _, title, visible, _owned in api.windows():
                if hwnd in closed or not visible or stem not in title.casefold():
                    continue
                if api.image_name(pid) in VIEWER_IMAGES:
                    api.post_close(hwnd)
                    closed.add(hwnd)
            if closed:
                sleep(0.3)
                return len(closed)
            sleep(0.25)
        return 0
    except Exception:
        return 0


def _dumps(folder):
    return {p.name: p.stat().st_mtime_ns for p in Path(folder).glob(DUMP_PATTERN) if p.is_file()}


async def thread_dump(folder, keys=THREAD_DUMP_KEYS, wait=None, press=None, close_viewer="auto"):
    """Trigger CrashLogger's thread dump and wait for its file (threaddump-*.log) in the crash-log folder.
    Returns {"file": name} or {"error": reason}; never raises."""
    press = press or press_keys
    wait = DUMP_WAIT_SECONDS if wait is None else wait
    try:
        before = _dumps(folder)
        await asyncio.to_thread(press, tuple(keys))
        deadline = time.monotonic() + wait
        while True:
            fresh = [name for name, stamp in _dumps(folder).items() if before.get(name) != stamp]
            if fresh:
                await asyncio.sleep(0.5)  # the file is still being written when it first appears
                name = sorted(fresh)[-1]
                out = {"file": name}
                viewer = close_dump_viewers if close_viewer == "auto" else close_viewer
                if viewer:
                    out["viewerClosed"] = await asyncio.to_thread(viewer, name)
                return out
            if time.monotonic() >= deadline:
                return {"error": f"no threaddump-* file appeared within {wait:g} s; check Thread Dump Hotkey in "
                                 "CrashLogger.ini and that the game process still exists"}
            await asyncio.sleep(0.5)
    except Exception as error:
        return {"error": f"{type(error).__name__}: {error}"}


def copy_skse_logs(source, destination, max_bytes=MAX_LOG_BYTES):
    """Copy the SKSE log folder (logs, ini-like state, crash and thread-dump logs) into `destination`.
    Minidumps and files over `max_bytes` stay behind and are listed. Returns {"files", "bytes", "skipped"}."""
    source, destination = Path(source), Path(destination)
    result = {"files": 0, "bytes": 0, "skipped": []}
    if not source.is_dir():
        result["error"] = f"{source} does not exist"
        return result
    for path in source.rglob("*"):
        if not path.is_file() or path.is_symlink():
            continue
        relative = path.relative_to(source)
        try:
            size = path.stat().st_size
            if path.suffix.lower() == ".dmp" or size > max_bytes:
                result["skipped"].append(str(relative))
                continue
            target = destination / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target)
        except OSError as error:  # a log another process still holds open must not cost the rest
            result["skipped"].append(f"{relative} ({type(error).__name__})")
            continue
        result["files"] += 1
        result["bytes"] += size
    return result


async def preserve(crash_dir, evidence_dir, label, *, dump, keys=THREAD_DUMP_KEYS, press=None):
    """Thread dump first (when `dump`), then the folder copy, so the copy holds the dump too."""
    outcome = {"label": label}
    if dump:
        outcome["threadDump"] = await thread_dump(crash_dir, keys, press=press)
    target = Path(evidence_dir) / f"skse-{label}"
    outcome["logs"] = await asyncio.to_thread(copy_skse_logs, crash_dir, target)
    outcome["path"] = str(target)
    return outcome
