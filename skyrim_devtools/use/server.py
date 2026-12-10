"""MCP tool surface for playtesting Skyrim through the devtools plugin."""

import argparse
import asyncio
import base64
from collections import Counter
import contextlib
from datetime import datetime
import json
import math
import os
from pathlib import Path
import re
import shutil
import sys
import time

from mcp.server.fastmcp import FastMCP, Image

from . import admission, capture, combat, flows, lecture, modtest, ostim, perception, places, player_mode, playtest, profile_tools, saves, spellcast, vanilla, winshot
from .alerts import AlertBoard
from .focus import focus_game, focus_status_now
from .manager import STUCK_CODE, GameError, GameManager, input_ready, plugin_report
from .timeline import Recorder

INSTRUCTIONS = """\
Playtest Skyrim SE (offline test profile) through an injected plugin. Call game_start first (headless by
default, about 30-90 s), then observe with snapshot, act with console / press_key / open_menu / look, and
verify with state tools. Time rules: the game ignores all input while the load fade is showing and a menu
ignores input for about 0.3 s after it opens; use wait_for instead of fixed sleeps. Call game_stop when done.
Anything the plugin can do that has no curated tool is reachable via rpc_methods + rpc_call.
Fast path: keep one game for every case (game_start / load_save / reload with `save` and `setup` reset a case
in seconds; relaunch only after a DLL or plugin change), talk_to for conversations, quest_check for quest
assertions, console_batch for setup, and a screenshot only when the assertion is visual."""

# Curated wrappers for native methods that older plugin builds lack.
UNAVAILABLE = "method {} is not available in this plugin build (see rpc_methods); update the plugin or use another tool"


# No MCP movement call may keep pushing without getting anywhere for longer than this; the plugin
# detects it first, this is the backstop for plugin builds without the detector or a stalled one.
MOVE_HARD_CAP_S = 20.0
MOVE_CAP_DISPLACEMENT = 40.0
MOVE_CAP_POLL_S = 2.0

FPS_WARN = 30.0
P99_WARN_MS = 100.0
CONSOLE_TARGET = r"player|selected|none|(?:0[xX])?[0-9A-Fa-f]{1,8}"
TUTORIAL_MENU = "Tutorial Menu"


def compact_travel_output(result, verbose):
    lines, omitted = playtest.console_output(result.get("command", ""), result.get("lines") or [], raw=verbose)
    return {**result, "lines": lines, **({"omittedLines": omitted} if omitted else {})}


class SkyrimMCP(FastMCP):
    async def call_tool(self, name, arguments):
        tool = self._tool_manager.get_tool(name)
        if tool:
            properties = tool.parameters.get("properties", {})
            unknown = arguments.keys() - properties.keys()
            if unknown:
                raise GameError(f"{name}: unknown arguments {', '.join(sorted(unknown))}. "
                                f"Valid arguments: {', '.join(properties) or '(none)'}")
        mode = getattr(self, "player_mode", None)
        if mode:
            mode.check(name, arguments)
        return await super().call_tool(name, arguments)


def perf_verdict(stats, hitches, seconds):
    """Condense Perf.frameStats and Perf.hitches into one reading with warnings."""
    result = {"seconds": seconds, "frames": stats.get("count"), "fps": stats.get("fps"), "p50Ms": stats.get("p50Ms"),
              "p99Ms": stats.get("p99Ms"), "maxMs": stats.get("maxMs"), "hitchCount": len(hitches.get("hitches", [])),
              "worstHitches": sorted(hitches.get("hitches", []), key=lambda h: -h["ms"])[:3],
              "slowCalls": hitches.get("slowCalls", {}), "warnings": []}
    fps, p99 = stats.get("fps"), stats.get("p99Ms")
    if fps is None:
        result["warnings"].append("no frames were presented in the window: the game is stalled or minimised")
    else:
        if fps < FPS_WARN:
            result["warnings"].append(f"fps {fps} is under {FPS_WARN:g}: play is unreliable; see docs/skyrim-use.md, Performance")
        if p99 is not None and p99 > P99_WARN_MS:
            result["warnings"].append(f"p99 frame {p99} ms is over {P99_WARN_MS:g} ms: expect stutter")
    result["ok"] = not result["warnings"]
    return result


FAREWELL = re.compile(r"^\W*(goodbye|bye|farewell|leave|never ?mind|exit|end conversation|that'?s all|i have to go|"
                      r"see you|later|back)\b", re.IGNORECASE)


def pick_next_topic(shown, picked):
    """The topic until_topic steps through: not a farewell, never one already picked (by text, case-insensitive),
    unseen (neverSaid) ones first, else the first in list order. None when no new topic is left. Pure, for tests."""
    taken = {str(p).casefold().strip() for p in picked}
    fresh = [t for t in shown if not FAREWELL.match(str(t.get("text") or ""))
             and str(t.get("text") or "").casefold().strip() not in taken]
    return next((t for t in fresh if t.get("neverSaid")), fresh[0] if fresh else None)


def hour_window_offset(now, target, window_h):
    """Hours the clock is past `target` when that is under window_h (inside the window), else None. Pure, for tests."""
    past = (now - target) % 24
    return past if past < window_h else None


def topic_mismatch(shown, index, expect_text):
    """None when the topic at `index` of `shown` holds `expect_text` (case-insensitive); else a refusal dict with the
    current topics. Pure, for tests."""
    wanted = str(expect_text).casefold().strip()
    at = next((t for t in shown if t.get("index") == index), None)
    if at is None and 0 <= index < len(shown):
        at = shown[index]
    if at is not None and wanted in str(at.get("text") or "").casefold():
        return None
    topics = [{"index": t.get("index", i), "text": t.get("text")} for i, t in enumerate(shown)]
    moved = next((t["index"] for t in topics if wanted in str(t["text"] or "").casefold()), None)
    return {"ok": False, "called": False, "reason": "topic-mismatch", "expected": expect_text, "index": index,
            "topicAtIndex": at.get("text") if at else None, "topics": topics,
            **({"movedTo": moved} if moved is not None else {}),
            "hint": "nothing was clicked: the topic list changed. " + (
                f"the expected topic is now index {moved}" if moved is not None else
                "the expected topic is not shown; dialogue_state shows the list")}


def dumps(value):
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def summarize(state):
    menus = state.get("menus", [])
    return {
        "playable": input_ready(state),
        "openMenus": [m["name"] for m in menus if m.get("ready", True)],
        "menusStillOpening": [m["name"] for m in menus if not m.get("ready", True)],
        "foreground": state.get("foreground"),
        "uiBusy": state.get("uiBusy", False),
        "loadEpoch": state.get("loadEpoch"),
        "loadCompleted": state.get("loadCompleted"),
        "loadSucceeded": state.get("loadSucceeded"),
        "lastSave": state.get("lastSave"),
        "seq": state.get("seq"),
    }


def dig(value, path):
    """Resolve a dotted path with numeric list indices; missing steps give None."""
    for part in path.split("."):
        if isinstance(value, list) and part.lstrip("-").isdigit():
            try:
                value = value[int(part)]
            except IndexError:
                return None
        elif isinstance(value, dict):
            value = value.get(part)
        else:
            return None
    return value


def tutorial_text(tree):
    """Collect displayed Scaleform text fields from the bounded tutorial movie dump."""
    fields = []

    def visit(value):
        if isinstance(value, dict) and value.get("_visible") is not False:
            for key, child in value.items():
                if key.casefold() == "text" and isinstance(child, str) and child.strip():
                    fields.append(child.strip())
                elif isinstance(child, (dict, list)):
                    visit(child)
        elif isinstance(value, list):
            for child in value:
                visit(child)

    visit(tree)
    return list(dict.fromkeys(fields))[:12]


def image_parts(result):
    """Accept the plausible shapes of an image payload and return (bytes, format) or None."""
    if not isinstance(result, dict):
        return None
    data = next((result[key] for key in ("data", "image", "base64", "png", "jpeg") if isinstance(result.get(key), str)), None)
    if data is None:
        return None
    fmt = str(result.get("format") or result.get("mime") or result.get("mimeType") or "png").lower()
    fmt = "jpeg" if "jp" in fmt else "png"
    try:
        return base64.b64decode(data), fmt
    except ValueError:
        return None


_STARTED = time.time()


def source_mtime():
    """Newest change among the client's own Python files."""
    root = Path(__file__).resolve().parent.parent
    return max((path.stat().st_mtime for path in root.rglob("*.py")), default=0.0)


def daemon_state():
    """Whether the running process predates its sources, so a rebuilt or pulled tree is not silently ignored."""
    changed = source_mtime()
    state = {"stale": changed > _STARTED + 1}
    if state["stale"]:
        state["warning"] = "the skyrim-use server started before its code last changed; restart it to use the new tools"
    return state


def is_busy_error(error):
    """The game did not answer in time or the link is being recovered: what a cell load looks like from here."""
    text = str(error)
    return "did not answer in time" in text or "-32008" in text


def stuck_result(error):
    """The tool result for a movement call the plugin stopped as stuck, or None for other errors."""
    if getattr(error, "rpc_code", None) != STUCK_CODE:
        return None
    return {"stuck": True, "error": "stuck", **(error.rpc_data or {})}


class MovementCap:
    """Backstop for a blocking movement call: samples the player and stops the movement when it has
    gone MOVE_HARD_CAP_S without covering MOVE_CAP_DISPLACEMENT units."""

    def __init__(self, manager):
        self.manager = manager
        self.tripped = None
        self.task = None

    async def __aenter__(self):
        if self.manager.has_method("Player.state"):
            self.task = asyncio.create_task(self.watch())
        return self

    async def __aexit__(self, *exc):
        if self.task:
            self.task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self.task

    @staticmethod
    def position(state):
        pos = state.get("pos")
        if isinstance(pos, dict):
            return pos.get("x", 0.0), pos.get("y", 0.0)
        if isinstance(pos, list) and len(pos) >= 2:
            return pos[0], pos[1]
        return None

    async def watch(self):
        samples = []
        while True:
            await asyncio.sleep(MOVE_CAP_POLL_S)
            try:
                state = await self.manager.call("Player.state", timeout=5)
            except Exception:
                samples.clear()  # a load or a busy game is not a wall
                continue
            here = self.position(state)
            if here is None:
                continue
            now = time.monotonic()
            samples.append((now, here))
            while len(samples) > 1 and now - samples[1][0] >= MOVE_HARD_CAP_S:
                samples.pop(0)
            if now - samples[0][0] < MOVE_HARD_CAP_S:
                continue
            if all(((x - here[0]) ** 2 + (y - here[1]) ** 2) ** 0.5 < MOVE_CAP_DISPLACEMENT for _, (x, y) in samples):
                self.tripped = {"stuck": True, "error": "stuck", "reason": "hardCap", "pos": list(here),
                                "capS": MOVE_HARD_CAP_S, "screenshotHint": "Call screenshot to see what blocks the player"}
                for method in ("Move.stop", "Nav.cancel"):
                    if self.manager.has_method(method):
                        with contextlib.suppress(Exception):
                            await self.manager.call(method, timeout=5)
                return


def build_server(manager, recorder=None, board=None):
    recorder = recorder or Recorder()
    recorder.attach(manager)
    board = board or AlertBoard(write=recorder.write)
    player = player_mode.PlayerMode(recorder)
    manager.event_listeners.append(board.on_event)

    @contextlib.asynccontextmanager
    async def lifespan(_server):
        if not player.enabled:
            recorder.start_sampler(manager)
        player.start_monitor(native, manager)
        try:
            yield
        finally:
            await player.stop_monitor()
            await recorder.stop_sampler()
            # a game left running would hold the single test PC after the client is gone
            with contextlib.suppress(Exception):
                await manager.stop()

    instructions = ("Play through Skyrim's visible menus, dialogue and controls. Use journal_read and "
                    "walk_to_quest_marker to follow objectives. Use note to record your reasoning and the "
                    "documented playtest shortcuts when appropriate.") if player.enabled else INSTRUCTIONS
    mcp = SkyrimMCP("skyrim-use", instructions=instructions, lifespan=lifespan)
    mcp.player_mode = player
    recorder.instrument(mcp, board)
    console_lock = asyncio.Lock()

    def unavailable(method):
        """A missing method almost always means a stale DLL: say so and name the fix, not just the symptom."""
        report = plugin_report(manager.info, manager.methods, manager.config)
        if report["stale"]:
            return (f"method {method} is missing: the plugin DLL is stale (build {report['buildId']}, API level "
                    f"{report['apiLevel']} < {report['requiredApiLevel']}, {len(report['missingMethods'])} curated "
                    f"method(s) missing). To fix: {report['fix']}. game_status shows the plugin report.")
        return UNAVAILABLE.format(method)

    async def native(method, **params):
        """Call a method that may be missing from the running plugin build."""
        params = {key: value for key, value in params.items() if value is not None}
        if manager.alive and manager.methods and not manager.has_method(method):
            raise GameError(unavailable(method))
        return await manager.call(method, **params)

    async def sync_alerts(history=False, limit=50):
        """Fetch the plugin's own view (also after lost events); returns it, or None without the alerts module."""
        if not manager.alive or not manager.has_method("Alerts.state"):
            return None
        try:
            state = await manager.call("Alerts.state", history=history, limit=limit)
        except GameError:
            return None
        board.sync(state)
        return state

    def resync_after_load(event):
        """A load clears every alert; those the plugin still holds come back from its own list."""
        if event.get("type") != "loadGame":
            return
        try:
            asyncio.get_running_loop().create_task(sync_alerts())
        except RuntimeError:
            pass

    manager.event_listeners.append(resync_after_load)

    # Vanilla tutorials ("Stamina Low", "Magicka Low") pause the game and cover the screen mid-scene. They teach a
    # playtester nothing, so they are closed as soon as they open unless SKYRIM_USE_TUTORIALS=keep.
    tutorials = {"suppress": os.environ.get("SKYRIM_USE_TUTORIALS", "").strip().casefold() != "keep",
                 "closed": 0, "last": None}

    async def close_tutorial():
        await asyncio.sleep(0.35)  # a menu ignores input right after it opens
        with contextlib.suppress(Exception):
            await manager.call("UI.closeMenu", name=TUTORIAL_MENU, retry_on_disconnect=False)
            tutorials["closed"] += 1
            tutorials["last"] = time.time()

    def suppress_tutorial(event):
        data = event.get("data") or {}
        if (tutorials["suppress"] and event.get("type") == "menuOpenClose" and data.get("opening")
                and data.get("menu") == TUTORIAL_MENU and manager.alive):
            with contextlib.suppress(RuntimeError):
                asyncio.get_running_loop().create_task(close_tutorial())

    manager.event_listeners.append(suppress_tutorial)

    @mcp.tool()
    async def suppress_tutorials(on: bool | None = None) -> str:
        """Read or set automatic closing of vanilla tutorial popups (Tutorial Menu: "Stamina Low", "Magicka Low",
        ...). On by default for playtests; on=false keeps them (to test a tutorial itself)."""
        if on is not None:
            tutorials["suppress"] = bool(on)
        return dumps({"suppress": tutorials["suppress"], "closed": tutorials["closed"]})

    # ---- lifecycle ----------------------------------------------------------------------------

    @mcp.tool()
    async def game_start(headless: bool = True, save: str | None = None, setup: list[str] | None = None,
                         playtest_mode: bool | None = None, language: str | None = None) -> str:
        """Launch Skyrim on the test PC and connect (30-90 s). headless=true renders no window.
        Optionally load `save` (a name from list_saves, no extension) and wait until the world is playable.
        Reuses a running game: its status is returned and, with `save`, that save is loaded in the same
        process (a few seconds instead of a relaunch). `setup` runs console commands after the load, as
        console_batch does. A crashed game is reported by game_status/any tool; call game_start again to
        relaunch. playtest_mode=false skips optional mod overrides on hosts that support them; omission uses the
        host default. Use game_launch_plan to inspect the profile and overrides before launching.
        language (auto, en, ru, ...): OStim VN's dialogue language for this launch, as test_language sets it (restored
        when the game exits); needs a launch, so it is refused while a game runs. The reply's `ostimVn` says the language
        the game will use and whether `[Dev] Commands = 1` is on in OStimVN.ini (`warnings` names the file when not)."""
        launching = not manager.alive
        if language is not None:
            if not launching:
                raise GameError("language applies at launch only: game_stop, then game_start with language")
            setter = getattr(manager.host, "set_osv_language", None)
            if setter is None:
                raise GameError("this host cannot override OStim VN's language; set it in the MCM")
            setter(language)
        if launching:
            board.forget_native()
        status = await manager.start(headless=headless, save=save, playtest_mode=playtest_mode)
        report = getattr(manager.host, "osv_status", None)
        if report:
            with contextlib.suppress(OSError, ValueError):
                osv = report()
                status["ostimVn"] = osv
                if osv.get("devCommands") is False:
                    status.setdefault("warnings", []).append(
                        f"OStim VN dev commands are off: set Commands = 1 under [Dev] in {osv.get('devIni')} "
                        "(vn_state and the other VN tools need it), then restart the game")
        if launching:
            await sync_alerts()
        if setup:
            status["setup"] = await run_console_batch(setup, "none")
        return dumps(status)

    @mcp.tool()
    async def game_launch_plan(playtest_mode: bool | None = None) -> str:
        """Report the selected profile and optional overrides for the next launch without starting anything."""
        return dumps(manager.launch_plan(playtest_mode))

    @mcp.tool()
    async def game_preflight(required_methods: list[str] | None = None) -> str:
        """Check daemon freshness, host reachability, tool paths and live DLL compatibility without launching.
        required_methods lists RPCs the run needs. With no game the native compatibility is unknown."""
        daemon = daemon_state()
        result = {"daemon": daemon, "tools": {name: shutil.which(name) for name in ("git", "rg", "powershell", "pwsh")},
                  "python": sys.executable, "plugin": None,
                  "powershellCommand": "powershell -NoProfile -ExecutionPolicy Bypass -File <script.ps1>"}
        try:
            result["host"] = await manager.host.command("active" if manager.alive else "idle")
        except (OSError, RuntimeError, TimeoutError) as error:
            result.update(ok=False, reason="host-unavailable", error=str(error))
            return dumps(result)
        status = await manager.status()
        if status.get("phase") == "running":
            result["plugin"] = status["plugin"]
        missing = [name for name in required_methods or [] if not manager.has_method(name)] if result["plugin"] else None
        result["missingRequiredMethods"] = missing
        compatible = (missing == [] if required_methods else not (result["plugin"] or {}).get("stale", False))
        host_ready = result["plugin"] is not None or result["host"].get("idle") is True
        result["ok"] = not daemon["stale"] and host_ready and compatible
        return dumps(result)

    @mcp.tool()
    async def game_focus(timeout_s: float = 2) -> str:
        """Bring windowed Skyrim forward from the game PC. Check foreground=true before sending input.
        The reply includes the actual foreground title and PID. The host can click an exposed game client
        area or minimize a blocking window. No keys are injected. Headless and unresponsive windows are left alone."""
        if not manager.alive:
            raise GameError(f"no game is running (phase: {manager.phase}); call game_start first")
        if manager.mode == "headless":
            return dumps({"ok": False, "foreground": False, "headless": True, "where": "host", "reason": "headless"})
        if hasattr(manager.host, "ssh"):
            raise GameError("game_focus runs on the game PC: start the MCP server there, or bring the window forward by hand")
        if (already := focus_status_now()) and already["foreground"]:
            return dumps(already)
        return dumps(await focus_game(timeout=max(0.1, min(timeout_s, 5.0))))

    @mcp.tool()
    async def game_hang_dump() -> str:
        """For a game that stopped answering: press CrashLogger's thread-dump hotkey (Thread Dump Hotkey in
        CrashLogger.ini, Ctrl+Shift+F12) and copy the SKSE log folder into the run's evidence folder, without
        stopping the game. game_stop does the same automatically for a game whose window is not responding. Only for
        a host on this PC. Returns the dump file, the copy's path and the file counts."""
        outcome = await manager.preserve_hang_evidence("manual", copy_always=True, force=True, dump=True)
        if outcome is None:
            raise GameError("nothing saved: no game session, or the host is not on this PC")
        return dumps(outcome)

    @mcp.tool()
    async def game_stop(grace_seconds: int = 12) -> str:
        """Close the game and release the connection. Always call this when finished. The game is asked to quit
        and killed if it has not exited after grace_seconds (1-120); `path` in the result says which way it
        ended (graceful, killed-after-Ns, closing-crashed) and `crash` carries the crash log's top frames.
        With the MO2 playtest hook, plugin and load-order changes restored at shutdown are listed in playtestMode."""
        result = await manager.stop(grace=max(1, min(120, grace_seconds)))
        board.forget_native()
        mode_text = str(result.get("playtestMode") or "")
        first_line = mode_text.split("\n", 1)[0]
        if first_line.startswith(("Playtest override restoration pending", "Playtest override restoration needs manual")):
            result["warning"] = ("playtest mode is still ON (" + mode_text[:200] + "). Wait for MO2 to close and "
                                 "call game_stop again, or run playtest-mode.ps1 off; never start another session "
                                 "until it reports OFF")
        elif "WARNING: Restoring profile snapshot" in mode_text:
            result["warning"] = "Playtest mode reverted profile edits. See playtestMode for the file and plugin changes."
        return dumps(result)

    @mcp.tool()
    async def game_status() -> str:
        """Phase (idle/starting/running/crashed/stopped/failed), session info and the crash reason if the game
        died (`crash.log` holds the crash logger's exception and top frames when one was written). Probes the live
        link, so it notices a crash that happened while you were idle. `daemon.stale` is true when this MCP
        process started before its own source files were last changed: restart it to pick the changes up.
        hostLocalTime is the game host's ISO 8601 local wall-clock time with UTC offset, even while stopped."""
        status = await manager.status()
        if not manager.alive:
            board.forget_native()
        status["daemon"] = daemon_state()
        host_time = getattr(manager.host, "local_time", None)
        try:
            status["hostLocalTime"] = await host_time() if host_time else datetime.now().astimezone().isoformat()
        except (OSError, RuntimeError, TimeoutError) as error:
            status["hostLocalTime"] = None
            status["hostLocalTimeError"] = str(error) or "Host time query timed out"
        return dumps(status)

    wait_clock = playtest.game_clock(native, manager)

    async def forward_wait(hours=None, until_hour=None, method="auto", timeout_s=120, timescale=1000,
                           window_h=None):
        """Forward-only wait: whole hours through Skyrim's own Wait menu (NPC schedules move like in play), the
        remaining minutes by a short timescale burst. Refuses with the open menus named; never rewinds."""
        if (hours is None) == (until_hour is None):
            raise GameError("supply exactly one of hours or until_hour")
        if hours is not None and not 0 < hours <= 168:
            raise GameError("hours must be greater than 0 and at most 168")
        if until_hour is not None and not 0 <= until_hour < 24:
            raise GameError("until_hour must be at least 0 and less than 24")
        if method not in ("auto", "menu", "accelerate"):
            raise GameError("method is auto, menu or accelerate")
        snapshot = await manager.call("Events.snapshot")
        if not input_ready(snapshot) or playtest.blocking_menus(snapshot):
            raise GameError("waiting needs a playable world with no menu open; time does not pass in menus (open: "
                            f"{', '.join(playtest.blocking_menus(snapshot)) or 'loading'}). Close them "
                            "(dialogue_close, close_menu, popup_dismiss) and retry.")
        before = await native("Game.time")
        if until_hour is not None and window_h:
            into = hour_window_offset(before["hour"], until_hour, window_h)
            if into is not None:
                return {"ok": True, "alreadyInWindow": True, "requestedHours": 0, "advancedHours": 0, "from": before,
                        "time": before, "steps": [],
                        "note": f"it is {before['hour']:.2f}, {into:.2f} h past {until_hour}: inside the {window_h:g} h "
                                "window, nothing waited (next_day=true waits for tomorrow's hour)"}
        duration = hours if hours is not None else (until_hour - before["hour"]) % 24
        target = before["daysPassed"] + duration / 24
        steps = []
        deadline = time.monotonic() + timeout_s
        if method != "accelerate" and duration >= 1 and manager.has_method("Sleep.confirm"):
            left = int(duration + 1e-6)
            while left > 0 and time.monotonic() < deadline:
                chunk = min(24, left)
                step = await player_mode.use_wait_menu(native, manager, chunk,
                                                       max(5, min(300, deadline - time.monotonic())))
                steps.append({"via": "wait-menu", **{k: step.get(k) for k in ("ok", "reason", "hours", "advancedHours",
                                                                               "openedBy", "tried", "hint")
                                                     if step.get(k) is not None}})
                if not step.get("ok"):
                    if method == "menu":
                        return {"ok": False, "reason": step.get("reason"), "steps": steps, "time": await native("Game.time"),
                                "hint": "the Wait menu refused (enemies near, falling, a menu?); method=accelerate "
                                        "runs the clock instead"}
                    break
                left -= chunk
        current = await native("Game.time")
        remaining = (target - current["daysPassed"]) * 24
        if remaining > 0.02:
            if method == "menu":
                remaining = 0  # whole hours only
            else:
                step = await wait_clock(hours=remaining, timescale=timescale,
                                        timeout_s=max(5, min(300, deadline - time.monotonic())))
                steps.append({"via": "timescale", **{k: step.get(k) for k in ("ok", "reason", "advancedHours")}})
                current = step.get("time") or await native("Game.time")
        advanced = round((current["daysPassed"] - before["daysPassed"]) * 24, 3)
        result = {"ok": True, "requestedHours": round(duration, 3), "advancedHours": advanced,
                  "from": before, "time": current, "steps": steps}
        if advanced < duration - 0.1 and method != "menu":
            result.update(ok=False, reason="short", hint="time stopped early: a menu opened or the game lost focus "
                                                         "(windowed games pause in the background: game_focus)")
        elif advanced > duration + 0.5:
            result.update(ok=False, reason="overshoot", hint="the clock ran past the target; check the time and "
                                                             "load a save if the case needs the exact hour")
        return result

    @mcp.tool()
    async def wait_game_time(hours: float | None = None, until_hour: float | None = None,
                             timescale: float = 1000, timeout_s: float = 120, method: str = "auto") -> str:
        """Move game time forward by `hours` (up to 168) or to the next `until_hour` (0-24), never backwards.
        method auto: whole hours through Skyrim's own Wait menu (NPCs move to their schedules as in play), the
        rest by a short timescale burst; menu: whole hours only; accelerate: only the timescale burst.
        Refuses while a menu is open (time does not pass in menus). Returns ok, requestedHours, advancedHours,
        from / time (day, hour), the steps taken, and reason short / overshoot with a hint when it missed."""
        return dumps(await forward_wait(hours, until_hour, method, timeout_s, timescale))

    @mcp.tool()
    async def wait_until_hour(hour: float, timeout_s: float = 120, next_day: bool = False,
                              window_h: float = 4) -> str:
        """Wait forward to `hour` (0-24, e.g. 21.5 = 21:30) the way a player would: the Wait menu for whole hours,
        then a short clock burst for the minutes. When the clock is already at or past `hour` by less than
        window_h hours (default 4, 0-12; the same evening) it returns at once with alreadyInWindow=true instead
        of skipping a whole day (a story that opens "after 8 p.m." is open at 21:24). next_day=true always waits
        for the next time the clock shows `hour`. Same reply as wait_game_time otherwise."""
        if not 0 <= window_h <= 12:
            raise GameError("window_h is 0-12")
        return dumps(await forward_wait(until_hour=hour, timeout_s=timeout_s,
                                        window_h=None if next_day else window_h))

    sleep_at_bed = playtest.bed_sleep(native, manager)
    player_mode.register(mcp, native, manager, player, sleep_at_bed)
    vanilla.register(mcp, native, manager, player)

    @mcp.tool()
    async def sleep_in_bed(hours: int, ref: str | None = None, timeout_s: float = 90, cell: str | None = None) -> str:
        """Sleep for 1 to 24 hours using a real bed and return the in-game wake time.
        Uses the nearest usable bed in the current cell or a placed hex bed ref. Walks through
        available load doors and lists candidates on failure. Supply a cell editor ID when an
        unloaded nonpersistent bed ref needs its cell loaded first. Waits for real sleep and wake."""
        async with player.action:
            # Keep the existing sleep tool usable against older plugin builds.
            if manager.methods and not manager.has_method("UI.hudHistory"):
                return dumps(await sleep_at_bed(hours, ref, timeout_s, cell))
            return dumps(await player_mode.rest_evidence(native, lambda: sleep_at_bed(hours, ref, timeout_s, cell)))

    @mcp.tool()
    async def quick_state(flags: list[str] | None = None) -> str:
        """Player sex, cell, worldspace and location ancestry IDs, day/hour, console selection, open menus
        and current message box. flags optionally reads a list of OStim VN flags. Requires an updated DLL."""
        player, clock, selection, snapshot, box = await asyncio.gather(
            native("Player.state"), native("Game.time"), native("Console.selection"),
            native("Events.snapshot"), native("UI.messageBox"))
        result = {key: player.get(key) for key in ("sex", "cell", "worldspace", "pos", "locationChain")}
        result.update(time=clock, selectedRef=selection["refID"],
                      openMenus=[menu["name"] for menu in snapshot.get("menus", [])],
                      messageBox=box if box.get("open") else None)
        if flags is not None:
            result["flags"] = await read_flags(flags)
        return dumps(result)

    MOVETO = re.compile(r"\s*moveto\s+(\S+)", re.IGNORECASE)

    COC = re.compile(r"\s*(?:coc|centeroncell)\s+(\S+)", re.IGNORECASE)

    async def where_is(who):
        """(position, cell, ref id) of the player, a hex reference or the console selection; None when unknown."""
        try:
            if who in ("player", "14", "00000014", "0x14"):
                state = await manager.call("Player.state")
                return state.get("pos"), state.get("cell"), "00000014"
            if who == "selected":
                who = (await manager.call("Console.selection")).get("refID")
                if not who:
                    return None
            info = await manager.call("Ref.get", refID=who)
            cell = info.get("cell")
            return info.get("pos"), cell.get("editorID") if isinstance(cell, dict) else cell, info.get("refID") or who
        except (GameError, KeyError):
            return None

    async def exec_console(command, target, wait_s=10):
        """Console.execute that waits out "console not available yet" for wait_s seconds, and checks a moveto:
        returns (result, note). note is None unless moveto left the mover where it was."""
        probe = None
        coc = COC.match(command)
        coc_before = await where_is("player") if coc and manager.has_method("Player.state") else None
        if MOVETO.match(command) and manager.has_method("Ref.get"):
            probe = await where_is(target if target != "none" else "player")
        end = time.monotonic() + wait_s
        while True:
            try:
                result = await manager.call("Console.execute", command=command, target=target,
                                            retry_on_disconnect=False)
                break
            except GameError as error:
                if error.rpc_code != -32007 or time.monotonic() >= end:
                    if error.rpc_code == -32007:
                        raise GameError(f"{error} (retried for {wait_s:.0f} s): close menus and wait_for playable, "
                                        "then call again") from error
                    raise
                await asyncio.sleep(0.5)
        if coc_before and coc_before[0]:
            for _ in range(16):  # up to ~8 s: a coc loads the cell; a bad cell id prints nothing and does nothing
                await asyncio.sleep(0.5)
                after = await where_is("player")
                if after and after[0] and (after[1] != coc_before[1] or math.dist(after[0], coc_before[0]) >= 10):
                    return result, None
            return result, (f"NOTE: the player is still at the same position in the same cell after {coc.group(1)!r}: "
                            "no such cell id/editor ID (the console prints nothing for a bad one), or the cell has no "
                            "interior marker. List ids with nav_places or quest_targets; travel_to_ref / nav_goto "
                            "{\"cell\": ...} move by reference.")
        if probe is None or not probe[0]:
            return result, None
        await asyncio.sleep(0.5)  # the engine queues MoveTo
        after = await where_is(target if target != "none" else "player")
        destination = MOVETO.match(command).group(1)
        if after and after[0] and math.dist(after[0], probe[0]) < 10 and after[1] == probe[1]:
            mover = probe[2]
            if destination.casefold() in ("player", "14", "00000014") and mover == "00000014":
                why = "moveto player on the player itself does nothing"
            else:
                why = f"{mover} did not move (no such reference, not loaded, or the command went to a different selection)"
            return result, (f"NOTE: {why}. To bring an NPC to the player use actor_relocate ref_id=<npc> "
                            "(destination_ref_id defaults to the player); to move the player use travel_to_npc / "
                            "travel_to_ref; target=<npc hex ref> runs the command on that reference.")
        return result, None

    async def run_console_batch(commands, target, verbose=False):
        """Run ordered console commands; stops at the first RPC failure and reports its index."""
        if not re.fullmatch(CONSOLE_TARGET, target) or not 1 <= len(commands) <= 32:
            raise GameError("give 1-32 commands and a target of player, selected, none or a hex reference ID")
        steps = []
        for command in commands:
            if not command.strip() or len(command.splitlines()) != 1 or "\r" in command or "\n" in command:
                raise GameError("each console command must be a nonempty single line")
            match = re.fullmatch(rf"@({CONSOLE_TARGET})[ \t]+(.+)", command)
            step_target, step_command = match.groups() if match else (target, command)
            if not step_command.strip() or step_command.startswith("@"):
                raise GameError("invalid console command or target prefix")
            steps.append((step_target, step_command))

        results = []
        async with console_lock:
            for index, (step_target, command) in enumerate(steps):
                try:
                    result, note = await exec_console(command, step_target)
                except GameError as error:
                    return {"ok": False, "results": results, "failedIndex": index, "error": str(error)}
                step = {"command": command, "target": step_target, "lines": result["lines"]}
                if note:
                    step["note"] = note
                results.append(compact_travel_output(step, verbose))
        return {"ok": True, "results": results}

    # ---- observation --------------------------------------------------------------------------

    @mcp.tool()
    async def snapshot() -> str:
        """Compact UI/world readiness: playable (a save is loaded and no blocking load), open menus, loadEpoch
        (increments on every save load), lastSave. Cheap; call it before and after actions."""
        return dumps(summarize(await manager.call("Events.snapshot")))

    @mcp.tool()
    async def list_menus(open_only: bool = True) -> str:
        """Registered game menus; by default only those open now. Names are e.g. InventoryMenu, MapMenu,
        Journal Menu, Console, Main Menu, Fader Menu (a fade is on screen: input is ignored)."""
        menus = await manager.call("UI.listMenus")
        return dumps([m["name"] for m in menus if m["open"]] if open_only else menus)

    @mcp.tool()
    async def open_menu(name: str) -> str:
        """Open a menu by exact name (see list_menus(open_only=false)) and wait until it is open. Requires a
        playable world. A fresh menu ignores key input for about 0.3 s; wait_for or pause before pressing keys."""
        return dumps(await manager.call("UI.openMenu", name=name, wait=True))

    @mcp.tool()
    async def close_menu(name: str | None = None) -> str:
        """Close a Skyrim menu by exact name, or the top interactive menu when omitted. Wait for it to
        close. To stop an OStim or OStim VN scene, call ostim_end_thread."""
        top = name is None
        if top:
            name = (await native("UI.topMenu")).get("menu")
            if name is None:
                return dumps({"menu": None, "open": False, "changed": False})
            player.check("close_menu", {"name": name})
        if saves.is_ostim_scene_menu(name) or (
                name.casefold() == "magelightfocus" and await saves.running_story(manager)):
            raise GameError("Use ostim_end_thread to end an OStim or OStim VN scene before closing its menu.")
        return dumps(await manager.call("UI.closeMenu", name=name, wait=True, **({"topOnly": True} if top else {})))

    @mcp.tool()
    async def console(command: str, target: str = "selected", verbose: bool = False, summary: bool = False) -> str:
        """Run a Skyrim console command and return the lines it printed. target: `selected` (the reference
        picked in the console, default), `player`, `none`, or a hex reference ID (requires the updated DLL).
        Needs a loaded world. Travel commands suppress condition traces; verbose=true returns all. summary=true returns JSON."""
        if not re.fullmatch(CONSOLE_TARGET, target):
            raise GameError("target is player, selected, none or a hex reference ID")
        async with console_lock:
            result, note = await exec_console(command, target)
        result = compact_travel_output({**result, "command": command}, verbose)
        if summary:
            return dumps({**result, "target": target, "lineCount": len(result["lines"]), "note": note})
        lines = result["lines"] + ([result["warning"]] if result.get("warning") else []) + ([note] if note else [])
        if omitted := result.get("omittedLines"):
            lines = [f"({omitted} condition traces omitted; use verbose=true)", *lines]
        return "\n".join(lines) or "(no output)"

    @mcp.tool()
    async def console_batch(commands: list[str], target: str = "none", verbose: bool = False,
                            summary: bool = False) -> str:
        """Run 1-32 ordered console commands and return each one's output. A command can start with
        @player, @selected, @none or a hex reference ID such as @0001C1A6 to override target.
        Hex targets require the updated DLL. Use for setup and queries that need no wait
        between commands. Stops at the first RPC failure and reports the failed index and prior results.
        Travel commands suppress condition traces; verbose=true returns all lines. summary=true adds counts. Pass
        @<ref> moveto player to target a reference directly. Skyrim can print command errors as ordinary
        output, so check each result when asserting a change."""
        result = await run_console_batch(commands, target, verbose)
        if summary:
            result["lineCount"] = sum(len(step["lines"]) for step in result["results"])
            result["omittedLines"] = sum(step.get("omittedLines", 0) for step in result["results"])
        return dumps(result)

    # ---- input --------------------------------------------------------------------------------

    async def check_foreground(required, phase="tap"):
        if required and phase != "up" and not (await manager.call("Events.snapshot")).get("foreground"):
            raise GameError("Skyrim is not in the foreground; use game_focus and retry")

    @mcp.tool()
    async def press_key(key: str, phase: str = "tap", hold_ms: int = 60, require_foreground: bool = False) -> str:
        """Inject a keyboard key (name like Tab, E, W, Escape, Grave, F1, or DirectInput scancode 1-255).
        phase `tap` presses and releases after hold_ms (0-10000 ms) and returns once released; use a long
        hold_ms to walk (W for 1500) or hold. `down`/`up` hold across calls; press_release_all frees stuck keys.
        Ignored during load fades; menus ignore it for ~0.3 s after opening. Menu lists (inventory, magic,
        journal) do not take key presses for navigation: use press_control (Accept, Cancel, Up, Down, Left,
        Right) or ui_select_item instead. require_foreground=true checks focus before input."""
        await check_foreground(require_foreground, phase)
        return dumps(await manager.call("Input.key", key=key, phase=phase, holdMs=hold_ms))

    @mcp.tool()
    async def press_control(name: str, phase: str = "tap", hold_ms: int = 60, require_foreground: bool = False) -> str:
        """Fire a game control by user-event name (Activate, Journal, Tween Menu, Jump, Sneak, Forward,
        Ready Weapon ...), resolved to whatever key is bound in the current input context. Preferred over
        press_key because it works inside menus too: Accept, Cancel, Up, Down, Left, Right move through the
        inventory, magic and journal lists. hold_ms 0-10000. require_foreground=true checks focus before input."""
        await check_foreground(require_foreground, phase)
        return dumps(await manager.call("Input.control", name=name, phase=phase, holdMs=hold_ms))

    @mcp.tool()
    async def mouse(dx: int = 0, dy: int = 0, button: str | None = None, phase: str = "tap", hold_ms: int = 60,
                    require_foreground: bool = False) -> str:
        """Relative mouse motion in pixels (dx right, dy down) or a button click (`left`, `right`, `middle`).
        Give either motion or a button. For turning the camera, prefer look. require_foreground=true checks focus."""
        await check_foreground(require_foreground, phase if button else "tap")
        params = {"button": button, "phase": phase, "holdMs": hold_ms} if button else {"dx": dx, "dy": dy}
        return dumps(await manager.call("Input.mouse", **params))

    @mcp.tool()
    async def release_all_input() -> str:
        """Release every held key/button (recover from a stuck `down`)."""
        return dumps(await manager.call("Input.releaseAll"))

    @mcp.tool()
    async def look(yaw_deg: float | None = None, pitch_deg: float | None = None) -> str:
        """Turn the player relative to the current view, in degrees: yaw positive turns right, pitch positive
        looks down (clamped to +-85). Needs a loaded world."""
        params = {k: v for k, v in (("yawDeg", yaw_deg), ("pitchDeg", pitch_deg)) if v is not None}
        return dumps(await manager.call("Player.look", **params))

    # ---- saves and world ----------------------------------------------------------------------

    @mcp.tool()
    async def list_saves() -> str:
        """Save names available to load_save (isolated test profile), with sizes in bytes."""
        return dumps(await manager.call("Session.listSaves"))

    async def loaded_with_setup(method, wait, setup, **params):
        result = await manager.load_save(method, wait=wait or bool(setup), **params)
        if setup:
            result["setup"] = await run_console_batch(setup, "none")
        return dumps(result)

    @mcp.tool()
    async def load_save(name: str, wait: bool = True, setup: list[str] | None = None) -> str:
        """Load a save by name (works from the main menu or in game). Increments loadEpoch. With wait=true
        returns after the fade clears and input is ready. wait=false starts the load and returns immediately.
        `setup` runs console commands once input is ready (as console_batch; implies wait), so resetting a
        fixture and preparing the case is one call. Prefer this over relaunching the game between cases."""
        return await loaded_with_setup("Session.loadSave", wait, setup, name=name)

    @mcp.tool()
    async def reload(wait: bool = True, setup: list[str] | None = None) -> str:
        """Reload the last loaded save (fast reset between test attempts). Same timing rules and `setup` as
        load_save."""
        return await loaded_with_setup("Session.reload", wait, setup)

    @mcp.tool()
    async def center_on_cell(cell: str, timeout_s: float = 60, verbose: bool = False) -> str:
        """Teleport by cell editor ID and verify that the requested cell is playable. Reports the last cell,
        worldspace and position, including on timeout. timeout_s is the arrival check after the engine
        accepts the request. Unknown cells are rejected before moving when Form.get is available.
        verbose=true includes the full console transcript."""
        if not re.fullmatch(r"[A-Za-z0-9_]{1,128}", cell):
            raise GameError("cell must be a cell editor ID such as WhiterunBanneredMare")
        destination = {}
        if manager.has_method("Form.get"):
            destination = await native("Form.get", editorID=cell)
            if "interior" not in destination:
                raise GameError(f"{cell!r} is not a cell editor ID")
        result = await manager.call("World.centerOnCell", timeout=185, retry_on_disconnect=False, cell=cell)
        destination = result.get("destination") or destination
        result.update(await flows.wait_for_arrival(manager, destination, cell, timeout_s))
        return dumps(compact_travel_output(result, verbose))

    async def travel_to_target(target, tolerance, timeout_s, allow_unloaded=False):
        if not target.get("cell") or not target.get("pos"):
            raise GameError("the reference has no destination cell or position")
        if not allow_unloaded and (refusal := await flows.far_exterior_refusal(native, target)):
            return refusal
        epoch = (await manager.call("Events.snapshot")).get("loadEpoch")
        result = await manager.call("Player.teleport", retry_on_disconnect=False, refID=target["refID"])
        result.update(await flows.wait_for_arrival(manager, target["cell"], None, timeout_s,
                                                   target["pos"], max(1, min(1000, tolerance)), epoch=epoch))
        return result

    @mcp.tool()
    async def travel_to_ref(ref_id: str, tolerance: float = 128, timeout_s: float = 60,
                            allow_unloaded: bool = False, cell: str | None = None) -> str:
        """Teleport to a hex reference ID and wait for its cell and position (tolerance in game units).
        Reports the destination and last player reading on timeout. Refuses (reason far-exterior-target) a
        reference in an exterior that is not loaded, because a teleport there can drop the player through the
        ground, kill them and make Skyrim reload the last save; use go_to_location / a door, walk, or
        allow_unloaded=true. If a save load happens during the trip the reply says so (reason save-reloaded,
        loadEpochBefore/After) instead of looking like a slow arrival.
        A reference that is not loaded at all (error -32010: its cell is not in memory, the game cannot see it) needs
        `cell`, the editor ID of its parent cell: the player goes there first (coc), then to the reference. Without
        `cell` the reply says so and does not move."""
        try:
            target = await native("Ref.get", refID=ref_id)
        except GameError as error:
            if error.rpc_code != -32010:
                raise
            if not cell:
                return dumps({"ok": False, "arrived": False, "reason": "ref-not-loaded", "refID": ref_id,
                              "hint": ("the game has no loaded object for this reference (its cell is not in memory), so its "
                                       "position and cell are unknown. Pass cell=<editor ID of its parent cell> (travel_to_ref "
                                       "then does coc to the cell and moves to the reference), or go_to_location / center_on_cell "
                                       "to the area first.")})
            entered = await flows.enter_cell(native, manager, {"editorID": cell}, timeout_s)
            if not entered["ok"]:
                return dumps({"ok": False, "arrived": False, "reason": "cell-entry-failed", "refID": ref_id,
                              "cell": entered, "hint": "center_on_cell could not reach that cell; check its editor ID"})
            try:
                target = await native("Ref.get", refID=ref_id)
            except GameError as again:
                if again.rpc_code != -32010:
                    raise
                return dumps({"ok": False, "arrived": False, "reason": "ref-not-in-cell", "refID": ref_id,
                              "enteredCell": entered,
                              "hint": f"the player is in {cell} but the reference is still not there: wrong cell for this "
                                      "reference, or it was deleted/disabled. The player was left in the cell."})
            result = await travel_to_target({**target, "refID": ref_id}, tolerance, timeout_s, allow_unloaded)
            return dumps({**result, "enteredCell": entered})
        return dumps(await travel_to_target({**target, "refID": ref_id}, tolerance, timeout_s, allow_unloaded))

    @mcp.tool()
    async def travel_to_npc(npc: str, timeout_s: float = 60, mode: str = "walk", offset: float = 200,
                            close_greeting: bool = True) -> str:
        """Developer shortcut: resolve an NPC by name or placed hex reference (any cell, loaded or not) and go to
        them. mode walk walks within conversation range through load doors. mode teleport faces the NPC from
        up to `offset` units away (0-1000, capped at 150 indoors). A greeting the
        NPC forces on arrival is closed (close_greeting=false keeps it open). Never starts a conversation itself:
        use talk_to for that. In blind play, follow a tracked marker or ask through an offered dialogue topic."""
        if not 1 <= timeout_s <= 180:
            raise GameError("timeout_s must be 1 to 180")
        if mode not in ("walk", "teleport") or not 0 <= offset <= 1000:
            raise GameError("mode is walk or teleport; offset is 0 to 1000 units")
        target, failure = await flows.resolve_actor(native, manager, npc)
        if target is None:
            return dumps({"ok": False, "npc": npc, **failure, "hint": flows.not_found_hint(npc, failure)})
        if mode == "teleport":
            trip = await flows.teleport_near_resolved(native, manager, target, offset, timeout_s, close_greeting)
        else:
            radius = 150 if (target.get("cell") or {}).get("interior") else max(150, offset)
            trip = await flows.walk_to_goal(native, manager, {"refID": target["refID"], "radius": radius},
                                            timeout_s)
            if not trip.get("ok"):
                trip["hint"] = "the walk failed; mode=teleport goes there directly"
            elif close_greeting and (await native("Dialogue.state")).get("open"):
                closed = await native("Dialogue.close")
                trip.update(greetingOpened=True, greetingClosed=not closed.get("open"))
        return dumps({**trip, "npc": target})

    @mcp.tool()
    async def actor_ready(ref_id: str, timeout_s: float = 5, max_distance: float | None = None) -> str:
        """Wait for a living, loaded actor within reach, outside combat/scenes, with a stable AI package.
        Reports the package, scene, distance, and readiness reason. Leaves the actor where they are."""
        return dumps(await flows.actor_readiness(native, ref_id, timeout_s, max_distance))

    hold_timers = {}

    def schedule_release(ref, seconds):
        """Release one actor's movement hold after `seconds` (a newer hold on the same actor replaces the timer)."""
        key = str(ref).replace("0x", "").upper()
        if old := hold_timers.pop(key, None):
            old.cancel()
        session = manager.session_id

        async def release():
            try:
                await asyncio.sleep(seconds)
                if manager.session_id == session and manager.alive:
                    with contextlib.suppress(GameError, TimeoutError):
                        await native("Actor.releaseHolds", refIDs=[key], retry_on_disconnect=False)
            except asyncio.CancelledError:
                pass
            finally:
                if hold_timers.get(key) is asyncio.current_task():
                    del hold_timers[key]
        hold_timers[key] = asyncio.get_running_loop().create_task(release())

    async def relocate_actor(ref_id, destination_ref_id, timeout_s, tolerance, max_distance,
                             *, hold=None, load_epoch=None):
        near_player = playtest.ref_id(destination_ref_id) == "00000014"
        move = await native("Actor.moveTo", refID=ref_id, destinationID=destination_ref_id, hold=hold,
                            loadEpoch=load_epoch, retry_on_disconnect=False)
        deadline = time.monotonic() + max(0, min(timeout_s, 30))
        tolerance = max(1, min(tolerance, 500))
        while True:
            state = await native("Ref.get", refID=ref_id)
            pos = state.get("pos")
            arrived = ((state.get("cell") or {}).get("formID") == move["cell"]["formID"] and
                       pos is not None and math.dist(pos, move["pos"]) <= tolerance)
            remaining = deadline - time.monotonic()
            if arrived:
                ready = await flows.actor_readiness(native, ref_id, remaining, max_distance)
                final = await native("Ref.get", refID=ref_id)
                destination = await native("Player.state") if near_player else move
                pos = final.get("pos")
                dest_pos = destination.get("pos")
                cell = (destination.get("cell") or {}).get("formID")
                same_cell = cell is not None and (final.get("cell") or {}).get("formID") == cell
                distance = math.dist(pos, dest_pos) if same_cell and pos is not None and dest_pos is not None else None
                arrived = distance is not None and distance <= tolerance
                return {**move, "arrived": arrived, "distance": distance, "ready": arrived and ready["ready"],
                        "readiness": ready, **({} if arrived else {"reason": "actor-moved-away"})}
            if remaining <= 0:
                return {**move, "arrived": False, "ready": False, "reason": "destination-not-reached", "actor": state}
            await asyncio.sleep(min(0.15, remaining))

    @mcp.tool()
    async def place(form_id: str | None = None, editor_id: str | None = None, anchor_ref_id: str | None = None,
                    forward: float = 96, right: float = 0, up: float = 0, heading: float = 0,
                    snap: bool = True, probe_up: float = 128, probe_down: float = 512, clearance: float = 2) -> str:
        """Place one object from a loaded base form (hex form_id or editor_id). Offsets are game units
        from the player or anchor_ref_id, in the actor's facing direction, to their right, and upward.
        Heading is degrees clockwise relative to the actor. With snap=true, cast down from probe_up
        above the offset point to probe_down below it and set the object's lower bound clearance units
        above the first surface.
        Lower probe_up to target the floor below a tabletop. For exact offsets on activators, use
        snap=false. The tool sets the position if the engine placed it elsewhere and returns the new
        refID, requested and actual positions, and whether they match."""
        if (form_id is None) == (editor_id is None):
            raise GameError("supply exactly one of form_id or editor_id")
        epoch = (await native("Events.snapshot")).get("loadEpoch")
        return dumps(await native("World.place", formID=form_id, editorID=editor_id, anchorID=anchor_ref_id,
                                  forward=forward, right=right, up=up, headingDeg=heading, snap=snap,
                                  probeUp=probe_up, probeDown=probe_down, clearance=clearance,
                                  loadEpoch=epoch, retry_on_disconnect=False))

    @mcp.tool()
    async def actor_test_outfit(ref_id: str, action: str = "strip", hold_s: float = 120,
                                keep: list[str] | None = None) -> str:
        """Temporarily remove worn armor/clothing from a loaded NPC and keep it off for hold_s (1–900).
        keep lists optional hex base form IDs for props or clothing allowed during the hold.
        Use action=restore to stop early and re-equip the saved outfit. The hold never removes inventory
        items or edits an outfit record. Use a test save and avoid saving with the outfit stripped."""
        epoch = (await native("Events.snapshot")).get("loadEpoch")
        return dumps(await native("Actor.testOutfit", refID=ref_id, action=action, holdS=hold_s, keep=keep,
                                  loadEpoch=epoch, retry_on_disconnect=False))

    @mcp.tool()
    async def actor_relocate(ref_id: str, destination_ref_id: str = "00000014", timeout_s: float = 5,
                             tolerance: float = 64, max_distance: float | None = None,
                             hold_s: float | None = None) -> str:
        """Move an enabled NPC to a placed reference (defaults to the player). For an offset use a nearby
        marker as the destination. Wait for the actual cell and position, then report activation readiness.
        hold_s (1-900) keeps the NPC where they were put: movement is blocked for hold_s seconds, then they are
        released on their own (reply: holdS, releaseAt). Without it a relocated NPC walks back to their routine
        within seconds, so a cast check right after fails. actor_release_holds frees them early; a save load,
        a new setup or the story end also drops the hold."""
        if hold_s is not None and not 1 <= hold_s <= 900:
            raise GameError("hold_s is 1-900 seconds")
        result = await relocate_actor(ref_id, destination_ref_id, timeout_s, tolerance, max_distance,
                                      hold=True if hold_s else None)
        if hold_s and result.get("arrived", True):
            result.update(holdS=hold_s, held=True)
            schedule_release(result.get("refID") or ref_id, hold_s)
        return dumps(result)

    @mcp.tool()
    async def actor_release_holds(npcs: list[str] | None = None) -> str:
        """Release all case NPCs or a list of names or placed hex references."""
        ids = None
        if npcs is not None:
            ids = []
            for npc in npcs:
                if ref := playtest.ref_id(npc):
                    ids.append(ref)
                    continue
                target, failure = await flows.resolve_actor(native, manager, npc)
                if not target:
                    return dumps({"ok": False, "npc": npc, **failure})
                ids.append(target["refID"])
        for key in list(hold_timers) if ids is None else [str(i).replace("0x", "").upper() for i in ids]:
            if timer := hold_timers.pop(key, None):
                timer.cancel()
        return dumps({"ok": True, **await native("Actor.releaseHolds", refIDs=ids, retry_on_disconnect=False)})

    @mcp.tool()
    async def actor_test_death(npc: str, test_save: bool, kill: bool = True, timeout_s: float = 5) -> str:
        """Clear essential/protected flags on a loaded NPC instance in a disposable test save.
        test_save=true confirms the fixture. kill=true also kills through the engine and verifies death."""
        if not test_save or not 0 <= timeout_s <= 30:
            raise GameError("test_save=true and timeout_s between 0 and 30 are required")
        session = manager.session_id
        snapshot = await native("Events.snapshot")
        target, failure = await flows.resolve_actor(native, manager, npc)
        if not target:
            return dumps({"ok": False, "npc": npc, **failure})
        result = await native("Actor.testDeath", refID=target["refID"], testSave=True, kill=kill,
                              loadEpoch=snapshot["loadEpoch"], retry_on_disconnect=False)
        deadline = time.monotonic() + timeout_s
        while kill and not result["dead"] and time.monotonic() < deadline:
            await asyncio.sleep(min(0.1, max(0, deadline - time.monotonic())))
            current = await native("Events.snapshot")
            if (not input_ready(current) or current["loadEpoch"] != snapshot["loadEpoch"] or
                    manager.session_id != session):
                return dumps({**result, "ok": False, "reason": "world-changed"})
            actor = await native("Ref.get", refID=target["refID"])
            result.update(ok=actor["dead"], dead=actor["dead"])
        if not result["ok"]:
            result["reason"] = "death-not-observed" if kill else "protection-still-active"
        return dumps(result)

    @mcp.tool()
    async def story_start(story_or_quest: str | None = None, move: str = "none", alias: str | None = None,
                          timeout_s: float = 15, story: str | None = None) -> str:
        """Find a story's configured start NPC or a quest's first objective NPC (falling back to its
        actor aliases). Returns the placed ref ID and current location. Optional alias picks a named
        quest alias. move=player brings the player to the NPC; move=npc brings the NPC to the player.
        If several candidates remain, returns them for inspection. Configure storyStarts entries with
        refID or quest and optional alias for stories with mod-specific triggers. `story` is an alias of
        story_or_quest."""
        if story_or_quest is None:
            story_or_quest = story
        elif story is not None and story != story_or_quest:
            raise GameError("pass story or story_or_quest, not two different values")
        if not isinstance(story_or_quest, str) or not story_or_quest.strip():
            raise GameError("story_or_quest (or story) is required")
        if move not in {"none", "player", "npc"}:
            raise GameError("move is none, player or npc")
        catalog = manager.config.get("storyStarts", {})
        if not isinstance(catalog, dict):
            raise GameError("storyStarts must be an object keyed by story ID")
        entry = catalog.get(story_or_quest, {})
        if not isinstance(entry, dict) or (entry and len({"refID", "quest"} & entry.keys()) != 1):
            raise GameError("a storyStarts entry needs either refID or quest")
        if "refID" in entry:
            if alias is not None:
                raise GameError("alias requires a quest")
            ref_id = entry["refID"]
            if not isinstance(ref_id, str) or not re.fullmatch(r"(?:0[xX])?[0-9A-Fa-f]{1,8}", ref_id):
                raise GameError("storyStarts refID must be a placed hex reference ID")
            result = {"source": "storyStarts"}
        else:
            quest = entry.get("quest", story_or_quest)
            if not isinstance(quest, str) or not quest.strip():
                raise GameError("quest must be an editor ID or a hex form ID")
            form_id = re.fullmatch(r"(?:0[xX][0-9A-Fa-f]{1,8}|[0-9A-Fa-f]{8})", quest)
            key = {"formID": quest} if form_id else {"editorID": quest}
            try:
                result = await native("Quest.startActors", alias=alias or entry.get("alias"), **key)
            except GameError as error:
                if error.rpc_code != -32010:
                    raise
                return dumps({"ok": False, "id": story_or_quest, "reason": "unknown-quest-or-unmapped-story"})
            candidates = result.pop("candidates")
            if len(candidates) != 1:
                return dumps({**result, "ok": False, "id": story_or_quest, "candidates": candidates,
                              "reason": "ambiguous-start" if candidates else "no-start-npc"})
            ref_id = candidates[0]["refID"]
            result["alias"] = candidates[0].get("alias")

        actor = await native("Ref.get", refID=ref_id)
        if actor.get("type") != "actor" or actor["refID"] == "00000014":
            raise GameError("the start reference must be a placed NPC")
        result.update(ok=True, id=story_or_quest, npc={k: actor[k] for k in
                      ("refID", "name", "cell", "location", "pos", "loaded", "dead", "disabled") if k in actor})
        if move != "none":
            if actor.get("dead") or actor.get("disabled") or not actor.get("cell"):
                return dumps({**result, "ok": False, "reason": "start-npc-unavailable"})
            if move == "player":
                moved = await travel_to_target(actor, 128, timeout_s)
            else:
                moved = await relocate_actor(actor["refID"], "00000014", timeout_s, 64, None)
            result.update(ok=moved["arrived"], move=move, arrival=moved)
        return dumps(result)

    # ---- waiting and events -------------------------------------------------------------------

    @mcp.tool()
    async def wait_seconds(seconds: float) -> str:
        """Wait for real time to pass. Use wait_for for menu, event and state conditions."""
        if not 0 <= seconds <= 300:
            raise GameError("seconds must be between 0 and 300")
        began = time.monotonic()
        await asyncio.sleep(seconds)
        return dumps({"ok": True, "waitedMs": round((time.monotonic() - began) * 1000)})

    @mcp.tool()
    async def hud_text(since: dict | int | None = None, mark: bool = False, limit: int = 50,
                       timeout_s: float = 0) -> str:
        """Read buffered HUD subtitles, notifications and quest banners after a cursor or sequence number.
        mark=true captures a cursor. Pass it or talk_to's hudCursor as since. With a cursor, timeout_s
        waits for the first new entry (0 to 30 seconds). Reading does not consume entries."""
        if not 1 <= limit <= 256 or not 0 <= timeout_s <= 30 or (timeout_s and since is None):
            raise GameError("limit is 1 to 256 and timeout_s is 0 to 30 with a since cursor")
        cursor = since if isinstance(since, dict) else None
        if cursor is not None and (cursor.get("session") != manager.session_id or
                                   type(cursor.get("seq")) is not int or cursor["seq"] < 0 or
                                   type(cursor.get("loadEpoch")) is not int):
            raise GameError("since needs a HUD cursor from this game session")
        seq = cursor["seq"] if cursor is not None else since
        if type(seq) is int and seq < 0:
            raise GameError("a HUD sequence number must be nonnegative")
        deadline = time.monotonic() + timeout_s
        while True:
            state = await native("UI.hudHistory", mark=mark, since=seq, limit=limit)
            if cursor and (state["loadEpoch"] != cursor["loadEpoch"] or manager.session_id != cursor["session"]):
                return dumps({"ok": False, "reason": "world-changed"})
            if state["entries"] or time.monotonic() >= deadline:
                return dumps({**state, "ok": True, "cursor": flows.hud_cursor(manager, state)})
            await asyncio.sleep(min(0.15, max(0, deadline - time.monotonic())))

    @mcp.tool()
    async def wait_for(
        timeout_s: float = 30,
        menu_open: str | None = None,
        menu_closed: str | None = None,
        playable: bool | None = None,
        event_type: str | None = None,
        fresh_events_only: bool = False,
        method: str | None = None,
        path: str | None = None,
        equals: str | None = None,
        poll_ms: int = 250,
    ) -> str:
        """Block until ALL given conditions hold or timeout_s passes (max 300). Conditions: menu_open /
        menu_closed (menu name), playable (true = a save is loaded AND the load fade is gone, i.e. input works), event_type (a buffered event of that type exists; counts
        events not yet drained unless fresh_events_only=true, and does not consume them), and a generic RPC
        probe: method (e.g. Player.state) with path (dotted, list indexes numeric, e.g. location.cell) whose
        value, compared as JSON text or plain string, must equal `equals`. Returns {ok, waitedMs, state}.
        Prefer this over fixed sleeps."""
        if not any(x is not None for x in (menu_open, menu_closed, playable, event_type, method)):
            raise GameError("give at least one condition")
        if method and (path is None or equals is None):
            raise GameError("method needs path and equals")
        timeout_s = min(max(timeout_s, 0.1), 300)
        panel_wait = any(re.search(r"ostim|osv|(?<!\w)vn(?!\w)", str(m or ""), re.IGNORECASE) for m in (menu_open, menu_closed))
        if panel_wait:
            timeout_s = min(timeout_s, 60)  # a story panel that is not coming is never waited for longer (batch 9)
        start_total = manager.event_total
        began = time.monotonic()
        last = {}
        while True:
            last = {}
            ok = True
            if any(x is not None for x in (menu_open, menu_closed, playable)):
                state = summarize(await manager.call("Events.snapshot"))
                last["snapshot"] = state
                if state["uiBusy"]:
                    ok = False
                if menu_open is not None and menu_open not in state["openMenus"]:
                    ok = False
                if menu_closed is not None and (menu_closed in state["openMenus"] or menu_closed in state["menusStillOpening"]):
                    ok = False
                if playable is not None:
                    if state["playable"] != playable:
                        ok = False
            if event_type is not None:
                events, _ = manager.events_since(start_total if fresh_events_only else manager.drain_cursor)
                hits = [e for e in events if e["type"] == event_type]
                last["event"] = hits[-1] if hits else None
                if not hits:
                    ok = False
            if method:
                value = dig(await native(method), path)
                last["value"] = value
                if not (value == equals or dumps(value) == equals or str(value) == equals):
                    ok = False
            if ok:
                return dumps({"ok": True, "waitedMs": int((time.monotonic() - began) * 1000), "state": last})
            if time.monotonic() - began >= timeout_s:
                out = {"ok": False, "reason": "timeout", "waitedMs": int((time.monotonic() - began) * 1000), "state": last}
                if panel_wait:
                    out["hint"] = ("capped at 60 s for a story panel. story_pending says what the booked story waits for; "
                                   "never wait for a panel unless a story start was logged")
                return dumps(out)
            await asyncio.sleep(max(poll_ms, 50) / 1000)

    @mcp.tool()
    async def events_subscribe(types: list[str]) -> str:
        """Choose which native events are buffered (use ["*"] for all, [] none). Default after game_start: every
        declared event except console. Types: menuOpenClose, loadGame, cellChange, plus whatever the plugin
        declares (see events_list). Replaces the current selection."""
        manager.subscribed = list(types)
        await manager.call("Events.unsubscribe", types=["*"])
        if types:
            await manager.call("Events.subscribe", types=list(types))
        return dumps({"subscribed": manager.subscribed})

    @mcp.tool()
    async def events_list() -> str:
        """Declared event types with descriptions and whether each is subscribed."""
        return dumps(await manager.call("Events.list"))

    @mcp.tool()
    async def events_drain(types: list[str] | None = None, limit: int = 200) -> str:
        """Return buffered events since the previous drain, oldest first, and mark them consumed. Each is
        {type, seq, epoch, data}; epoch is the loadEpoch when it happened. `lostEvents` > 0 means the buffer
        overflowed. Optionally filter by types (non-matching events are discarded)."""
        taken, lost, remaining = manager.drain_events(set(types) if types else None, max(1, min(limit, 1000)))
        return dumps({"events": taken, "lostEvents": lost, "remaining": remaining})

    # ---- generic ------------------------------------------------------------------------------

    @mcp.tool()
    async def rpc_methods(pattern: str = "", limit: int | None = None, summary: bool = False) -> str:
        """List native methods with their threads and timeouts. pattern is a case-insensitive substring of
        the method name. limit caps the sorted matches. summary=true returns counts and matching names."""
        if not manager.alive:
            raise GameError(f"no game is running (phase: {manager.phase}); call game_start first")
        await manager.status()
        needle = pattern.casefold()
        if limit is not None and limit < 0:
            raise GameError("limit must be nonnegative")
        matches = sorted((m for m in manager.methods.values() if needle in m["name"].casefold()),
                         key=lambda m: m["name"])
        if summary:
            names = [method["name"] for method in matches[:limit]]
            return dumps({"matched": len(matches), "methods": names})
        return dumps(matches[:limit])

    @mcp.tool()
    async def rpc_call(method: str, params: dict | None = None, timeout_s: float | None = None) -> str:
        """Call any native JSON-RPC method by name with a params object (see rpc_methods and docs/protocol.md).
        Returns the JSON result. Errors carry the RPC code (-32004 not ready, -32005 stale epoch, -32008 timeout)."""
        return dumps(await manager.call(method, timeout=timeout_s, **(params or {})))

    # ---- curated wrappers for newer native methods --------------------------------------------

    @mcp.tool()
    async def player_state(avs: list[str] | None = None) -> str:
        """Player position, rotation, cell, actor values and flags (Player.state). avs lists extra actor
        values to include, e.g. ["Health", "Magicka"]. Needs a loaded world."""
        return dumps(await native("Player.state", avs=avs))

    @mcp.tool()
    async def player_inventory(filter: str | None = None, limit: int | None = None) -> str:
        """Player inventory with counts and equipped flags (Player.inventory). filter is a case-insensitive
        name substring; limit 1-500 (default 100)."""
        return dumps(await native("Player.inventory", filter=filter, limit=limit))

    @mcp.tool()
    async def world_nearby(radius: float | None = None, types: list[str] | None = None, limit: int | None = None) -> str:
        """References around the player (World.nearby). radius in game units (default 1000, max 20000; ~70
        units is 1 m); types filters by reference kind (lower case: actor, container, door, item, activator, furniture, flora);
        doors carry locked, lockLevel and destination {cell, location, interior}; limit 1-200 (default 20)."""
        return dumps(await native("World.nearby", radius=radius, types=types, limit=limit))

    @mcp.tool()
    async def world_crosshair() -> str:
        """What the crosshair points at (World.crosshair): the reference and its base form, if any."""
        return dumps(await native("World.crosshair"))

    @mcp.tool()
    async def quest_get(editor_id: str | None = None, form_id: str | None = None, all_objectives: bool = False,
                        quest: str | None = None) -> str:
        """One quest's stage, status and objectives (Quest.get); give editor_id (e.g. MQ101) or form_id (hex).
        `status` is running, completed, failed, stopped (stopped without finishing) or not-started;
        `finished` is true for completed or failed. The raw `completed` flag only
        reflects a script's CompleteQuest and `running` stays true after a quest stops, so assert on `status` or
        `finished` instead. all_objectives includes finished and hidden ones. `quest` is accepted for either
        (a hex form id or an editor ID, any letter case: an unknown spelling is looked up with Quest.find)."""
        if quest:
            if editor_id is None and form_id is None:
                if re.fullmatch(r"(0x)?[0-9A-Fa-f]{8}", quest):
                    form_id = quest
                else:
                    editor_id = quest
        wanted = {"editorID": editor_id, "formID": form_id, "allObjectives": True if all_objectives else None}
        try:
            return dumps(await native("Quest.get", **wanted))
        except GameError as error:
            if not editor_id or form_id:
                raise
            found = await native("Quest.find", text=editor_id, limit=20)
            items = found.get("quests") if isinstance(found, dict) else found
            match = next((q.get("editorID") for q in items or [] if isinstance(q, dict)
                          and str(q.get("editorID", "")).casefold() == editor_id.casefold()), None)
            if not match or match == editor_id:
                raise error
            resolved = await native("Quest.get", **{**wanted, "editorID": match})
            return dumps({**resolved, "editorIdResolved": match})

    @mcp.tool()
    async def quest_find(text: str, limit: int | None = None) -> str:
        """Find quests whose display name or editor ID contains `text` (Quest.find), with their editor IDs,
        running flag and stage. Use it to get the editor_id for quest_get."""
        return dumps(await native("Quest.find", text=text, limit=limit))

    @mcp.tool()
    async def activate(ref_id: str, max_distance: float | None = None, force: bool = False) -> str:
        """Activate a reference (door, container, NPC, item, switch) as the player's activate key would,
        without aiming the crosshair (Ref.activate). ref_id is hex from world_nearby. Checks that the player
        is within reach (default 300 units, measured to the nearer of the origin and the bounds centre) and
        answers activated:false, reason "out of reach" otherwise; walls in between are NOT checked
        (lineOfSightChecked:false). force=true skips the reach check. A door starts a load: wait_for
        playable afterwards."""
        return dumps(await native("Ref.activate", refID=ref_id, maxDistance=max_distance, force=True if force else None))

    @mcp.tool()
    async def quest_call(quest: str, script: str, function: str, args: list | None = None) -> str:
        """Call an attached Papyrus function on a quest by editor ID or hex form ID.
        Supply the script class and all arguments, including defaults. Supports JSON integers,
        numbers, booleans and strings. Returns the scalar value (or null) when Papyrus returns."""
        form_id = playtest.ref_id(quest)
        return dumps(await native("Quest.call", formID=form_id, editorID=None if form_id else quest,
                                  script=script, function=function, args=args, retry_on_disconnect=False))

    @mcp.tool()
    async def quest_targets(quest: str | None = None, limit: int | None = None, include_completed: bool = False) -> str:
        """Where the quest markers point (Quest.targets): for each displayed objective of the quest (editor id, form
        id or name; omitted: every running quest, the tracked one first) the target reference the compass is on
        and, when it lies in another cell, the `tracking` reference to reach first (usually a load door), each
        with refID, name, position, cell and distance from the player (null when in another cell). Use
        nav_goto {"questTarget": quest} to walk there. An empty list means the quest shows no marker now."""
        return dumps(await native("Quest.targets", quest=quest, limit=limit,
                                  includeCompleted=True if include_completed else None))

    @mcp.tool()
    async def quest_active(limit: int | None = None) -> str:
        """Currently active quests with their current stage (Quest.active); limit 1-200 (default 30)."""
        return dumps(await native("Quest.active", limit=limit))

    @mcp.tool()
    async def message_box() -> str:
        """The message box currently on screen: text and its buttons (UI.messageBox)."""
        return dumps(await native("UI.messageBox"))

    @mcp.tool()
    async def message_box_select(index: int | None = None, text: str | None = None) -> str:
        """Press a message box button by 0-based index or by button text (UI.messageBoxSelect)."""
        return dumps(await native("UI.messageBoxSelect", index=index, text=text))

    @mcp.tool()
    async def popup_inspect(tutorial_details: bool = False) -> str:
        """Inspect message boxes and identify an open Tutorial Menu and its displayed Scaleform text."""
        box = await native("UI.messageBox")
        menus = await manager.call("UI.listMenus")
        tutorial = next((menu for menu in menus if menu["open"] and menu["name"] == TUTORIAL_MENU), None)
        result = {"messageBox": box, "tutorial": tutorial}
        if tutorial:
            try:
                movie = await native("UI.dump", menu=TUTORIAL_MENU, depth=6)
                tutorial["text"] = tutorial_text(movie.get("value"))
                tutorial["textTruncated"] = movie.get("truncated", False)
                if tutorial_details:
                    result["tutorialUI"] = movie
            except GameError as error:
                tutorial["text"] = []
                tutorial["textError"] = str(error)
        return dumps(result)

    async def dismiss_popup(kind):
        """Dismiss one supported popup and verify that it closed or advanced to a new popup."""
        if kind not in {"auto", "tutorial", "message-box"}:
            raise GameError("kind must be auto, tutorial or message-box")
        box = {} if kind == "tutorial" else await native("UI.messageBox")
        if box.get("open"):
            result = await native("UI.messageBoxDismiss", retry_on_disconnect=False)
            menu = "MessageBoxMenu"
            if not result["dismissed"]:
                return {**result, "ok": False, "menu": menu}
        elif kind == "message-box":
            return {"ok": False, "reason": "no-message-box"}
        else:
            menu = TUTORIAL_MENU
            if manager.has_method("UI.isMenuOpen"):
                opened = (await native("UI.isMenuOpen", name=menu))["open"]
            else:
                menus = await manager.call("UI.listMenus")
                opened = any(m["name"] == menu and m["open"] for m in menus)
            if not opened:
                return {"ok": False, "reason": "no-supported-popup"}
            result = await manager.call("UI.closeMenu", name=menu, wait=True, retry_on_disconnect=False)
        deadline = time.monotonic() + 3
        while True:
            menus = await manager.call("UI.listMenus")
            opened = any(m["name"] == menu and m["open"] for m in menus)
            if opened and box.get("open"):
                current = await native("UI.messageBox")
                opened = current.get("open") and all(current.get(k) == box.get(k) for k in ("text", "buttons"))
            if not opened:
                return {**result, "ok": True, "menu": menu}
            if time.monotonic() >= deadline:
                return {**result, "ok": False, "reason": "popup-did-not-close", "menu": menu}
            await asyncio.sleep(0.1)

    async def dismiss_popup_sweep():
        dismissed = []
        for _ in range(4):
            result = await dismiss_popup("auto")
            if result.get("reason") == "no-supported-popup":
                return {"ok": True, "dismissed": dismissed}
            if not result["ok"]:
                return {"ok": False, "dismissed": dismissed, "blockedBy": result}
            dismissed.append(result["menu"])
        box = await native("UI.messageBox")
        menus = await manager.call("UI.listMenus")
        blocked = box["open"] or any(m["name"] == TUTORIAL_MENU and m["open"] for m in menus)
        return {"ok": not blocked, "dismissed": dismissed, **({"reason": "sweep-limit"} if blocked else {})}

    @mcp.tool()
    async def popup_dismiss(kind: str = "auto", sweep: bool = False) -> str:
        """Dismiss kind=tutorial, message-box or auto (message box first). Message boxes use their engine
        cancel action. A tutorial dismissal targets only the Tutorial Menu, even under another overlay.
        sweep=true handles up to four queued popups with kind=auto."""
        if sweep and kind != "auto":
            raise GameError("sweep requires kind=auto")
        return dumps(await dismiss_popup_sweep() if sweep else await dismiss_popup(kind))

    @mcp.tool()
    async def sweep_popups(limit: int = 4) -> str:
        """Clear known message-box prompts, engine cancel actions and single acknowledgements.
        Uses Here for the story start prompt. Returns each prompt and its button, or the blocking box."""
        return dumps(await playtest.sweep_message_boxes(native, limit))

    async def dismiss_tutorial():
        return await dismiss_popup("tutorial")

    ostim_wait, read_flags = ostim.register(mcp, manager, native, console_lock, wait_clock,
                                           relocate_actor, dismiss_tutorial)
    quest_check = flows.register(mcp, native, manager, dismiss_popup_sweep)

    async def close_dialogue_menu():
        """Close the conversation like the player's exit button; True when the menu is gone afterwards."""
        with contextlib.suppress(GameError, TimeoutError):
            await native("Dialogue.close")
        with contextlib.suppress(GameError, TimeoutError):
            state = await native("Dialogue.state")
            return not state.get("open") and state.get("phase") != "topics"
        return None

    async def note_menu_left_open(out):
        """Add menuLeftOpen + a warning to `out` when a dialogue menu is still open (it blocks booked story starts)."""
        with contextlib.suppress(GameError, TimeoutError):
            state = await native("Dialogue.state")
            if state.get("open"):
                out["menuLeftOpen"] = True
                out["warning"] = ("the dialogue menu is still open: a booked [VN] start waits until it closes "
                                  "(minutes of nothing). Call dialogue_close, or pass close=true.")

    @mcp.tool()
    async def dialogue_state() -> str:
        """Current conversation (Dialogue.state): phase (closed, npc-speaking, speaking, advancing, topics,
        submenu), selectable, speaker, topics with 0-based index, the last spoken line and a cursor. Works for
        conversations the NPC started too."""
        return dumps(await native("Dialogue.state"))

    def quest_expectations(after_quest):
        if after_quest is None:
            return None
        allowed = {"quest", "stage", "min_stage", "status", "objectives"}
        if (not after_quest.get("quest") or set(after_quest) - allowed or
                not any(after_quest.get(key) is not None for key in allowed - {"quest"})):
            raise GameError("after_quest needs quest and an expected stage, min_stage, status or objectives")
        flows.objective_failures([], after_quest.get("objectives"))
        return after_quest

    async def wait_topic(ticket, timeout_ms, skip, after_quest=None, wait_for_story=None,
                         story_version=None, story_timeout_s=30):
        if (ticket.get("session") != manager.session_id or type(ticket.get("eventCursor")) is not int or
                not 0 <= ticket["eventCursor"] <= manager.event_total or not ticket.get("speaker") or
                not (ticket.get("topicId") or ticket.get("infoId"))):
            raise GameError("pass the topicTicket from dialogue_select in the current game session")
        if "dialogueTopicEnd" not in manager.subscribed:
            raise GameError("the DLL does not provide the dialogueTopicEnd event")
        if story_version and not wait_for_story:
            raise GameError("story_version needs wait_for_story")
        if wait_for_story and not ticket.get("ostimCursor"):
            raise GameError("pass wait_for_story on dialogue_select to mark the log before the click")
        ms = 30000 if timeout_ms is None else timeout_ms
        if not 100 <= ms <= 120000:
            raise GameError("timeout_ms must be in 100?120000")
        deadline = time.monotonic() + ms / 1000
        idle = asyncio.create_task(native("Dialogue.waitIdle", timeoutMs=ms, skip=skip, since=ticket.get("lineCursor")))
        try:
            ended = await flows.wait_for_topic_end(manager, ticket, deadline)
            was_idle = idle.done()
            dialogue = await idle
        finally:
            if not idle.done():
                idle.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await idle
        remaining = int((deadline - time.monotonic()) * 1000)
        if ended["ok"] and was_idle and dialogue.get("status") in {"topics", "idle"} and remaining >= 100:
            dialogue = await native("Dialogue.waitIdle", timeoutMs=remaining, skip=skip, since=ticket.get("lineCursor"))
        result = {**dialogue, "topicEnd": ended, "ok": ended["ok"] and dialogue.get("status") != "timeout"}
        if ended["ok"] and after_quest:
            result["questAction"] = json.loads(await quest_check(**after_quest, timeout_s=story_timeout_s))
            result["ok"] = result["ok"] and result["questAction"]["ok"]
        if ended["ok"] and wait_for_story:
            result["ostim"] = json.loads(await ostim_wait("start", story=wait_for_story, version=story_version,
                since=ticket["ostimCursor"], timeout_s=story_timeout_s))
            result["ok"] = result["ok"] and result["ostim"]["ok"]
        return result

    @mcp.tool()
    async def dialogue_select(index: int | None = None, text: str | None = None, wait: bool = False,
                              skip: bool = False, timeout_ms: int | None = None,
                              wait_for_story: str | bool | int | None = None, story_version: str | None = None,
                              story_timeout_s: float = 30, wait_for_topic_end: bool = False,
                              after_quest: dict | None = None, expect_text: str | None = None,
                              close: bool | None = None, retry_vn: bool = True) -> str:
        """Choose a topic by 0-based index or text. Topic indices change between calls (the list reorders as
        topics are said), so pass expect_text (case-insensitive substring of the topic you mean) with an index:
        when the topic at that index does not match, nothing is clicked and the reply is ok=false,
        reason=topic-mismatch with the current topics (index, text) to choose from. text= picks by text
        (an exact text first, then the one clearly best partial match; two near-equal matches such as Colette's
        two [VN] ward topics are refused with reason=ambiguous-topic and the candidates) and needs no check.
        retry_vn (default true): a text with "[VN]" that is not on screen (the first talk opened a vanilla greeting
        branch) closes the conversation and talks to the same NPC once more before giving up; the reply says
        `retried`. close=true closes the dialogue menu after the pick (after the reply
        was collected, and BEFORE waiting for wait_for_story, which only starts once the menu is closed);
        default: true with wait_for_story, else false, and a menu left open is reported as `menuLeftOpen` with
        a warning. wait=true collects the reply, skip=true skips captured
        audio. wait_for_topic_end=true waits for the engine to finish this topic, including silent INFOs.
        after_quest={quest, stage?, min_stage?, status?, objectives?} implies a TopicEnd wait and then checks
        the expected quest change. wait_for_story (a story id, or true / 1 for any story) marks the OStim log before clicking and waits for its scene.
        On a compatible DLL, the returned topicTicket can also be passed to dialogue_wait."""
        after_quest = quest_expectations(after_quest)
        wait_for_story = flows.story_filter(wait_for_story)
        if story_version and not wait_for_story:
            raise GameError("story_version needs wait_for_story")
        wait_for_topic_end = wait_for_topic_end or after_quest is not None
        if (wait or wait_for_topic_end) and manager.methods and not manager.has_method("Dialogue.waitIdle"):
            raise GameError(UNAVAILABLE.format("Dialogue.waitIdle"))
        if wait_for_topic_end and "dialogueTopicEnd" not in manager.subscribed:
            raise GameError("the DLL does not provide the dialogueTopicEnd event")
        if wait_for_topic_end and timeout_ms is not None and not 100 <= timeout_ms <= 120000:
            raise GameError("timeout_ms must be in 100?120000")
        if close is None:
            close = bool(wait_for_story)
        if expect_text and index is not None:
            shown = (await native("Dialogue.state", retry_on_disconnect=False)).get("topics") or []
            mismatch = topic_mismatch(shown, index, expect_text)
            if mismatch:
                return dumps(mismatch)
        story_timeout_s = min(max(story_timeout_s, 1), 60)
        retried = None
        cursor = json.loads(await ostim_wait("mark"))["cursor"] if wait_for_story else None
        event_cursor = manager.event_total
        before_cursor = None
        with contextlib.suppress(GameError, TimeoutError):
            before_cursor = (await native("Dialogue.state", retry_on_disconnect=False)).get("cursor")
        try:
            result = await native("Dialogue.select", index=index, text=text, retry_on_disconnect=False)
        except GameError as error:
            if text is None or index is not None:
                raise
            # not found / several match: retry a missing [VN] topic once, prefer an exact text, then the clearly best one
            live = await native("Dialogue.state", retry_on_disconnect=False)
            if retry_vn and live.get("open") and flows.VN_TOPIC.search(text) and not flows.topic_present(live, text):
                speaker = live.get("speaker") or {}
                if speaker.get("refId"):
                    again = await flows.reopen_conversation(manager, native, speaker["refId"], speaker.get("name"),
                                                            True, timeout_ms)
                    retried = {"reason": f"{text!r} was not on screen", "reopened": again is not None,
                               "topicsBefore": flows.topic_texts(live)}
                    if again is not None:
                        live = again
            chosen = flows.resolve_topic(live, text) if live.get("open") else None
            if chosen and chosen.get("ambiguous"):
                return dumps({"ok": False, "called": False, "reason": "ambiguous-topic", "text": text,
                              "candidates": chosen["ambiguous"], **({"retried": retried} if retried else {}),
                              "hint": "several topics match about equally: pass the exact text of one, or index with expect_text"})
            if not chosen:
                if retried:
                    return dumps({"ok": False, "called": False, "reason": "topic-not-found", "text": text,
                                  "retried": retried, "topics": flows.topic_texts(live), "error": str(error)})
                raise
            result = await native("Dialogue.select", index=chosen["index"], retry_on_disconnect=False)
            result["matched"] = chosen["how"]
        if retried:
            result["retried"] = retried
        if player.enabled:
            await player.evidence(native, "dialogue-choice", {key: result.get(key) for key in ("speaker", "text", "index")},
                                  screenshot=True)
        if result.get("called"):
            # the reply is every line after the cursor taken BEFORE the click (the DLL's own cursor may already be past it)
            mark_cursor = before_cursor if before_cursor is not None else result.get("cursor")
            if mark_cursor is not None:
                manager.dialogue_mark = {"session": manager.session_id, "cursor": mark_cursor}
        if not result.get("called"):
            return dumps(result)
        speaker = (result.get("speaker") or {}).get("refId")
        ticket = None
        if speaker and (result.get("topicId") or result.get("infoId")) and "dialogueTopicEnd" in manager.subscribed:
            ticket = {"session": manager.session_id, "eventCursor": event_cursor, "lineCursor": result.get("cursor"),
                      "speaker": speaker, "topicId": result.get("topicId"), "infoId": result.get("infoId"),
                      "ostimCursor": cursor}
            result["topicTicket"] = ticket
        # a story start waits for the dialogue menu to close: collect the reply, close, then wait for the story
        story_after_close = bool(close and cursor)
        if wait_for_topic_end:
            result["dialogue"] = (await wait_topic(ticket, timeout_ms, skip, after_quest,
                                                    None if story_after_close else wait_for_story,
                                                    story_version, story_timeout_s) if ticket else
                                  {"ok": False, "reason": "selected-topic-has-no-engine-identity"})
        elif cursor and not story_after_close:
            result["ostim"] = json.loads(await ostim_wait("start", story=wait_for_story, version=story_version,
                                                         since=cursor, timeout_s=story_timeout_s))
        elif wait or story_after_close:
            result["dialogue"] = await flows.reply_after_select(native, result, skip, timeout_ms)
        if close:
            result["closed"] = await close_dialogue_menu()
        else:
            await note_menu_left_open(result)
        if story_after_close:
            result["ostim"] = json.loads(await ostim_wait("start", story=wait_for_story, version=story_version,
                                                         since=cursor, timeout_s=story_timeout_s))
        return dumps(result)

    @mcp.tool()
    async def dialogue_wait(timeout_ms: int | None = None, skip: bool | None = None, since: int | None = None,
                            topic_ticket: dict | None = None, after_quest: dict | None = None,
                            wait_for_story: str | bool | int | None = None, story_version: str | None = None,
                            action_timeout_s: float = 30) -> str:
        """Wait until the conversation is ready again. Pass topic_ticket from dialogue_select to also require
        engine TopicEnd for the picked INFO. Then optionally check after_quest={quest, stage?, min_stage?,
        status?, objectives?} or the story from a marked log. skip=true skips captured dialogue audio."""
        wait_for_story = flows.story_filter(wait_for_story)
        if topic_ticket is not None:
            return dumps(await wait_topic(topic_ticket, timeout_ms, skip, quest_expectations(after_quest),
                                          wait_for_story, story_version, action_timeout_s))
        if after_quest is not None or wait_for_story or story_version:
            raise GameError("downstream actions need topic_ticket from dialogue_select")
        return dumps(await native("Dialogue.waitIdle", timeoutMs=timeout_ms, skip=skip, since=since))

    @mcp.tool()
    async def dialogue_advance() -> str:
        """Skip the line being spoken, like a click during speech (Dialogue.advance). The next line or the
        topic list follows; use dialogue_wait to collect it."""
        return dumps(await native("Dialogue.advance"))

    @mcp.tool()
    async def dialogue_advance_until(until: str = "choice", skip: bool = True, timeout_s: float = 60,
                                     max_rounds: int = 80, since: int | None = None, until_topic: str | None = None,
                                     max_picks: int = 6, exclude_topics: list[str] | None = None,
                                     close: bool | None = None) -> str:
        """Let a conversation chain run and collect every spoken line (subtitle) until it needs an answer or
        ends, in one call. It stops when topics are selectable (stopped=choice, topics with 0-based index for
        dialogue_select) or when the conversation closes (stopped=end). until=end is the same (a pick is the only
        way on); both names match vn_advance. skip=true skips captured audio. Returns lines [{speaker, text}], stopped (choice, end, submenu, timeout, max-rounds),
        the topics, the status and the cursor (default start: right after the last dialogue_select, so the reply
        to a pick is included; else from now; pass `since` to override). A line
        waiting for a click (waitingToAdvance) is advanced. Needs a conversation open or opening: call it right
        after dialogue_select / dialogue_start, or after a talk_to that left one open. until_topic="[VN]"
        (case-insensitive substring) is for greeting chains that hide a topic behind a few answers: whenever it stops
        at topics and none matches, it picks the first topic that is not a farewell (Goodbye, Bye, Farewell, Leave,
        Nevermind, ...) and keeps going, up to max_picks times (1-12); the picks are listed in `picks`. It never
        picks the same topic twice (repeatable topics such as "What is this place?" come back every round), prefers
        topics never said before, and skips `exclude_topics` (texts). When no new topic is left it stops with
        stopped=no-new-topic, the topics and the picked list (`picks`). It stops at the matching topic (`matched`
        = its 0-based index). close=true closes the dialogue menu when the call stops with the menu open
        (stopped=choice without a matched topic, no-new-topic, submenu, timeout) so a booked story can start;
        default true for until=end, false for until=choice. It never closes on a matched topic (you pick it
        next). A menu left open is reported as menuLeftOpen + warning."""
        if until not in ("choice", "end"):
            raise GameError("until is choice or end")
        if not 1 <= timeout_s <= 300 or not 1 <= max_rounds <= 500 or not 1 <= max_picks <= 12:
            raise GameError("timeout_s is 1-300, max_rounds 1-500, max_picks 1-12")
        wanted_topic = until_topic.casefold().strip() if until_topic else None
        picks, matched = [], None
        began = time.monotonic()
        deadline = began + timeout_s
        state = await native("Dialogue.state")
        mark = getattr(manager, "dialogue_mark", None) or {}
        remembered = mark.get("cursor") if mark.get("session") == manager.session_id else None
        cursor = since if since is not None else remembered if remembered is not None else state.get("cursor")
        lines, rounds, stopped, last = [], 0, None, state
        seen_open = bool(state.get("open")) or state.get("phase") == "npc-speaking"
        while stopped is None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                stopped = "timeout"
            elif rounds >= max_rounds:
                stopped = "max-rounds"
            else:
                rounds += 1
                wait = await native("Dialogue.waitIdle", timeoutMs=int(max(100, min(remaining * 1000, 30000))),
                                    skip=skip, since=cursor)
                for line in wait.get("lines") or []:
                    lines.append({"speaker": line.get("speaker"), "text": line.get("text")})
                cursor = wait.get("cursor", cursor)
                last = wait
                status = wait.get("status")
                seen_open = seen_open or bool(wait.get("open"))
                if status == "closed":
                    stopped = "end"
                elif status == "topics" and wait.get("selectable", True):
                    stopped = "choice"
                    if wanted_topic:
                        shown = wait.get("topics") or []
                        hit = next((t for t in shown if wanted_topic in str(t.get("text") or "").casefold()), None)
                        if hit is not None:
                            matched = hit.get("index")
                        else:
                            step = pick_next_topic(shown, picks + list(exclude_topics or []))
                            if step is None:
                                stopped = "no-new-topic"
                            elif len(picks) < max_picks:
                                await native("Dialogue.select", index=step.get("index"), retry_on_disconnect=False)
                                picks.append(step.get("text"))
                                stopped = None
                                await asyncio.sleep(0.2)
                elif status == "submenu":
                    stopped = "submenu"
                elif status == "timeout":
                    stopped = "timeout"
                elif status == "idle":
                    if wait.get("waitingToAdvance"):
                        with contextlib.suppress(GameError):
                            await native("Dialogue.advance")
                    await asyncio.sleep(0.2)
        topics = [{"index": t.get("index"), "text": t.get("text")} for t in last.get("topics") or []]
        reply_note = None
        if not lines:
            # nothing collected after the cursor: the reply may already have been consumed; show the last spoken line
            with contextlib.suppress(GameError, TimeoutError):
                final = await native("Dialogue.state")
                spoken = final.get("lastLine")
                if isinstance(spoken, dict) and (spoken.get("text") or spoken.get("line")):
                    speaker = spoken.get("speaker")
                    lines.append({"speaker": speaker.get("name") if isinstance(speaker, dict) else speaker,
                                  "text": spoken.get("text") or spoken.get("line"), "role": spoken.get("role"),
                                  "fromState": True})
                    reply_note = "no new subtitles after the cursor; the line is the last one dialogue_state reports"
        manager.dialogue_mark = {"session": manager.session_id, "cursor": cursor}
        out = {"ok": stopped in ("choice", "end", "submenu", "no-new-topic"), "stopped": stopped, "lines": lines, "rounds": rounds,
               "status": last.get("status"), "speaker": last.get("speaker"), "topics": topics, "cursor": cursor,
               "elapsedS": round(time.monotonic() - began, 1)}
        if wanted_topic:
            out.update(picks=picks, matched=matched)
            if stopped == "no-new-topic":
                out["hint"] = (f"no topic matching {until_topic!r} and every other topic was already picked ({len(picks)} picks, "
                               "listed in picks): pick one yourself (dialogue_select) or close the conversation")
            elif matched is None and stopped == "choice":
                out["hint"] = f"no topic matching {until_topic!r} after {len(picks)} picks: check the topics, or raise max_picks"
        if reply_note:
            out["note"] = reply_note
        if stopped == "end":
            out["conversationClosed"] = True
        if stopped == "choice":
            out["hint"] = "dialogue_select index=N picks one; dialogue_advance_until continues after"
        if stopped == "timeout":
            out["hint"] = "no topics and no close within timeout_s: dialogue_state shows where it waits"
        if stopped != "end":
            if (until == "end") if close is None else close:
                if matched is None:
                    out["closed"] = await close_dialogue_menu()
                    out.pop("hint", None)
                    if out["closed"]:
                        out["note"] = (out.get("note", "") + " dialogue menu closed (close=true); topics above are the "
                                       "last list shown").strip()
            if "closed" not in out:
                await note_menu_left_open(out)
        return dumps(out)

    @mcp.tool()
    async def dialogue_close() -> str:
        """Leave the conversation like the player's exit button (Dialogue.close); closes a menu opened from it
        first. Idempotent: already closed answers status closed."""
        result = await native("Dialogue.close")
        if isinstance(result, dict):
            result.pop("state", None)
            path = (getattr(manager, "talk_path", None) or {}).get("path")
            if path:
                result["resumePath"] = path
                result["hint"] = ("a new conversation starts at the greeting; talk_to npc=<same npc> topics=resumePath "
                                  "replays these topics in one call")
                manager.talk_path = None
        return dumps(result)

    @mcp.tool()
    async def ui_list_items(menu: str, selection_path: str | None = None) -> str:
        """Read items and selection in the open Inventory, Container, Barter or Favorites menu.
        Favorites reports selectionKnown=false if its selectedIndex cannot be read. Use selection_path
        for a different Favorites movie layout (a Scaleform path from ui_dump)."""
        return dumps(await native("UI.listItems", menu=menu, selectionPath=selection_path))

    @mcp.tool()
    async def ui_favorite_item(index: int | None = None, text: str | None = None, favorite: bool = True) -> str:
        """Set or clear the favorite flag for an item in the open Inventory menu, by index or label.
        Read ui_list_items after the menu refreshes to confirm the resulting flag."""
        return dumps(await native("UI.favoriteItem", index=index, text=text, favorite=favorite, retry_on_disconnect=False))

    @mcp.tool()
    async def ui_select_item(menu: str, index: int | None = None, text: str | None = None,
                             action: str | None = None, count: int | None = None) -> str:
        """Pick an item of an open list menu by index or by name text (UI.selectItem). action is the
        menu-specific verb the plugin reports (e.g. equip, use, take, buy); count for stackable transfers."""
        return dumps(await native("UI.selectItem", menu=menu, index=index, text=text, action=action, count=count))

    @mcp.tool()
    async def ui_dump(menu: str, path: str | None = None, depth: int | None = None) -> str:
        """Bounded Scaleform tree of an open menu (UI.dump), from _root or a dotted path such as
        Menu_mc.ItemCard_mc. depth defaults to 2. Use ui_get for one value."""
        return dumps(await native("UI.dump", menu=menu, path=path, depth=depth))

    @mcp.tool()
    async def ui_get(menu: str, path: str, depth: int | None = None) -> str:
        """Read one ActionScript variable of an open menu (UI.getVariable)."""
        return dumps(await native("UI.getVariable", menu=menu, path=path, depth=depth))

    @mcp.tool()
    async def ui_set(menu: str, path: str, value: object) -> str:
        """Write an ActionScript variable of an open menu (UI.setVariable)."""
        return dumps(await native("UI.setVariable", menu=menu, path=path, value=value))

    @mcp.tool()
    async def ui_invoke(menu: str, path: str, args: list | None = None) -> str:
        """Call an ActionScript function of an open menu (UI.invoke) and return its result."""
        return dumps(await native("UI.invoke", menu=menu, path=path, args=args or []))

    @mcp.tool()
    async def ui_list(menu: str) -> str:
        """Entries of a list menu without an item API (UI.list), for example the main menu or Journal."""
        return dumps(await native("UI.list", menu=menu))

    @mcp.tool()
    async def dialogue_start(ref_id: str | None = None, wait: bool = False, skip: bool = False,
                             timeout_ms: int | None = None, quest: str | None = None,
                             topic: str | None = None, readiness_timeout_s: float = 5,
                             max_distance: float | None = None, refId: str | None = None,
                             npc: str | None = None, sweep_popups: bool = False) -> str:
        """Wait for a loaded, reachable NPC with a settled package, activate, and verify Dialogue Menu
        ownership. ref_id (alias refId) is a hex placed reference ID. npc takes a name or hex reference ID.
        Omit both for the nearest living NPC. wait=true returns the greeting and first topics.
        sweep_popups=true clears supported message boxes before activation.
        On failure, optional quest and topic substrings report matching records and passing conditions."""
        if sum(value is not None for value in (ref_id, refId, npc)) > 1:
            raise GameError("supply one of ref_id, refId or npc")
        supplied = ref_id if ref_id is not None else refId
        if supplied is not None:
            ref_id = playtest.ref_id(supplied)
            if not ref_id or ref_id == "00000000":
                raise GameError("ref_id (alias refId) must be a hex placed reference ID; use npc for a name")
        if npc is not None:
            ref_id = playtest.ref_id(npc)
            if ref_id is None:
                if not npc.strip():
                    raise GameError("npc must be a nonempty name or hex placed reference ID")
                nearby = await native("World.nearby", radius=flows.SEARCH_RADIUS, types=["actor"], limit=200)
                actor = flows.pick_actor(nearby["refs"], npc)
                if not actor:
                    return dumps({"opened": False, "reason": "npc-not-found", "npc": npc})
                ref_id = actor["refID"]
        popups = await playtest.sweep_message_boxes(native, 4) if sweep_popups else None
        if popups and not popups["ok"]:
            return dumps({"opened": False, "reason": "popup-blocking", "popups": popups})
        event_cursor = manager.event_total
        if wait and manager.methods and not manager.has_method("Dialogue.waitIdle"):
            raise GameError(UNAVAILABLE.format("Dialogue.waitIdle"))
        state = await native("Dialogue.state")
        result = await flows.open_dialogue(manager, native, ref_id, readiness_timeout_s, max_distance, state)
        if popups is not None:
            result["popups"] = popups
        if wait and result.get("opened"):
            result["dialogue"] = await native("Dialogue.waitIdle", timeoutMs=timeout_ms, skip=skip, since=state.get("cursor"))
        if not result.get("opened") and (quest or topic) and (ref_id or result.get("refId")):
            try:
                catalog = await modtest.topic_catalog(native, ref_id or result["refId"], topic, quest=quest,
                                                       includeGeneric=True, kinds=["player"], limit=300, responses=False)
                result["matchingTopics"] = catalog.get("topics", [])[:12]
                result["topicCatalogTruncated"] = catalog.get("truncated", False)
                if catalog.get("topicFilterAfterLimit"):
                    result["topicFilterAfterLimit"] = True
            except GameError as error:
                result["topicLookupError"] = str(error)
        events, _ = manager.events_since(event_cursor)
        result["lastMenuTransition"] = next((event["data"] for event in reversed(events)
                                             if event["type"] == "menuOpenClose"), None)
        return dumps(result)

    async def take_screenshot(max_width, format, quality, include_ui, overlay_text, window, crop=None, upscale=False):
        overlay = await perception.vn_overlay_text(manager) if (overlay_text or window is None) else None
        panel_open = bool(overlay and overlay.get("open"))
        use_window = panel_open if window is None else window
        fallback = None
        if use_window and include_ui is not False:
            from .spellcast import ensure_foreground
            fg = await ensure_foreground(manager, focus=True)
            options = {"crop": crop} if crop is not None else {}
            if upscale:
                options["upscale"] = True
            data, why = await winshot.capture_window(max_width or 1024, **options) if (fg["foreground"] or fg["headless"]) else (None, "window-not-foreground")
            if data:
                meta = {"source": "window", "format": "png"}
                if crop is not None:
                    meta["crop"] = crop
                if overlay is not None:
                    meta["vnOverlay"] = overlay
                if panel_open:
                    meta["note"] = "window capture: the VN panel is drawn in the image (vnOverlay has its text too)"
                board.observe_screenshot(meta)
                return [Image(data=data, format="png"), dumps(meta)]
            fallback = why
        result = await native("Screen.capture", maxWidth=max_width, format=format, quality=quality, includeUI=include_ui,
                              crop=crop, upscale=True if upscale else None)
        parts = image_parts(result)
        if parts is None:
            return [dumps(result)]
        meta = {k: v for k, v in result.items() if k not in {"data", "image", "base64", "png", "jpeg"}}
        if overlay_text and overlay is not None:
            meta["vnOverlay"] = overlay
            if overlay.get("open"):
                meta["note"] = "the image does not show the OStim VN panel; vnOverlay is its text (speaker, line, choices)"
                if fallback:
                    meta["note"] += f" (window capture failed: {fallback}; game_focus, then vn_screenshot)"
        board.observe_screenshot(meta)
        return [Image(data=parts[0], format=parts[1]), dumps(meta)]

    @mcp.tool()
    async def screenshot(max_width: int | None = None, format: str | None = None, quality: int | None = None,
                         include_ui: bool | None = None, overlay_text: bool = True,
                         window: bool | None = None, crop: dict[str, float] | None = None, zoom: float = 1,
                         upscale: bool = False) -> list:
        """Capture the game's rendered frame as an image (Screen.capture); works headless. max_width
        (default 1024, never upscales), format png or jpeg, quality 1-100 for jpeg, include_ui false hides
        menus and the HUD for the shot. The plugin's frame does not contain web overlays (OStim VN's dialogue
        panel), so while the VN panel is open the shot is taken from the game WINDOW instead (window=None is
        auto; window=true always, window=false never) and shows the panel, the portraits and the HUD toasts;
        that needs the window visible and in front (it is focused first; a minimised or hidden window falls back
        to the plugin frame with a note). With overlay_text=true the reply also carries `vnOverlay`: the
        panel's speaker, line and choices as text. crop={x,y,w,h} selects fractions of the frame from the
        top left. zoom (1-30) crops in around the center of that area or of the full frame.
        upscale=true scales the resulting image to max_width (default 1024), even for a small crop."""
        if max_width is not None and not 16 <= max_width <= 16384:
            raise GameError("max_width is 16 to 16384")
        if not 1 <= zoom <= 30:
            raise GameError("screenshot zoom must be 1 to 30")
        if crop is not None or zoom > 1:
            if crop is not None and set(crop) != {"x", "y", "w", "h"}:
                raise GameError("crop requires x, y, w and h")
            x, y, w, h = (crop[k] for k in ("x", "y", "w", "h")) if crop else (0, 0, 1, 1)
            if not (0 <= x < 1 and 0 <= y < 1 and 0 < w <= 1 - x and 0 < h <= 1 - y):
                raise GameError("crop must be a nonempty rectangle inside the frame (fractions 0-1)")
            crop = {"x": x + (w - w / zoom) / 2, "y": y + (h - h / zoom) / 2, "w": w / zoom, "h": h / zoom}
        return await take_screenshot(max_width, format, quality, include_ui, overlay_text, window, crop, upscale)

    @mcp.tool()
    async def vn_screenshot(max_width: int | None = None) -> list:
        """Screenshot of the game window as shown on screen, the OStim VN panel and portraits included
        (same as screenshot window=true). Needs the window visible and in front (focused first)."""
        return await take_screenshot(max_width, None, None, None, True, True)

    @mcp.tool()
    async def agent_alerts(history: bool = False, limit: int = 20, dismiss: str | None = None,
                           dismiss_seconds: float = 300, configure: dict | None = None) -> str:
        """Alerts say when you are wasting time; every other tool reply carries the active ones in `alerts`
        (kind, severity, since, a hint of what to try). This returns them in full: kind, sinceMs, ageS, detail
        and, with history=true, the last `limit` raised/cleared entries. Kinds: questStalled, actionLoop,
        combatStalemate, deathLoop, fellOrOutOfBounds, blindCamera, menuLeftOpen, paused, lowFps,
        overEncumbered, crime, targetDead, targetUnreachable, lowHealthNoHeal, moveStuck. dismiss=<kind> hides
        an alert you have dealt with for dismiss_seconds. configure={"thresholds": {name: number},
        "disable": [kinds], "enable": [kinds]} changes thresholds (names in the reply and docs/skyrim-use.md,
        e.g. questStalledMin, combatStalemateS, lowFpsS, actionLoopCount, actionLoopWindowS). `cost` reports
        what the detectors take from the game thread per tick."""
        extra = {}
        if configure:
            native_part = {key: value for key, value in configure.items() if key in ("thresholds", "disable", "enable", "reset")}
            unknown = set(configure) - set(native_part)
            if unknown:
                raise GameError(f"configure takes thresholds, disable, enable and reset, not {sorted(unknown)}")
            remaining = board.configure(native_part.get("thresholds"), native_part.get("disable", ()), native_part.get("enable", ()))
            native_part = {key: value for key, value in native_part.items() if key != "thresholds"}
            if remaining:
                native_part["thresholds"] = remaining
            if native_part:
                extra["configured"] = await native("Alerts.configure", **native_part)
        if dismiss:
            alert = board.active.get(dismiss)
            if manager.alive and manager.has_method("Alerts.dismiss") and (alert is None or alert.get("source") == "native"):
                await manager.call("Alerts.dismiss", kind=dismiss, forS=dismiss_seconds)
            extra["dismissed"] = board.dismiss(dismiss, dismiss_seconds)
        state = await sync_alerts(history=history, limit=limit)
        out = board.full(history=history, limit=limit)
        if state:
            out["cost"] = state.get("cost")
            out["thresholds"]["native"] = state.get("thresholds")
            out["disabled"] = sorted(set(state.get("disabled", [])) | board.disabled)
        else:
            out["disabled"] = sorted(board.disabled)
        out.update(extra)
        return dumps(out)

    @mcp.tool()
    async def perf_frame_stats(window: float | None = None) -> str:
        """Frame timing (Perf.frameStats): fps, frame-time percentiles in ms and recent hitches. window is
        the look-back in seconds (default: everything buffered)."""
        return dumps(await native("Perf.frameStats", window=window))

    @mcp.tool()
    async def perf_hitches(limit: int | None = None, since_frame: int | None = None, clear: bool | None = None) -> str:
        """Frames over the hitch-log threshold (Perf.hitches, default 100 ms) with what the frame thread was doing
        (threadCpuMs vs blockedMs), process page faults and disk traffic during the hitch, and the plugin's own
        main-thread calls that overlapped it. slowCalls tallies every handler that held the game thread over 5 ms."""
        return dumps(await native("Perf.hitches", limit=limit, sinceFrame=since_frame, clear=clear))

    @mcp.tool()
    async def perf_check(seconds: float = 10.0) -> str:
        """Quick frame-rate reading for the start of a session: waits `seconds` (default 10, 2-60), then reports
        fps, median and p99 frame time and the hitches seen, with a warning when fps is under 30 or p99 is over
        100 ms. Call it first in every playtest, once the world is loaded and before any other tool, and act on
        a warning (see docs/skyrim-use.md, Performance) instead of playing through a slideshow."""
        seconds = min(max(float(seconds), 2.0), 60.0)
        frame = (await native("Perf.frameStats")).get("frame", 0)
        await asyncio.sleep(seconds)
        stats = await native("Perf.frameStats", window=seconds)
        hitches = await native("Perf.hitches", sinceFrame=frame, limit=10)
        return dumps(perf_verdict(stats, hitches, seconds))

    @mcp.tool()
    async def papyrus_log(since: int | None = None, level: str | None = None, limit: int | None = 50,
                          contains: str | None = None, pattern: str | None = None, summary: bool = False) -> str:
        """Papyrus errors, warnings and Debug.Trace output. Pass lastSeq as since for new lines; level is
        the minimum severity (default info). pattern (or contains) is a case-sensitive literal substring
        of the log text. Returns the newest limit matches (default 50). summary=true gives counts for that slice."""
        if pattern is not None and contains is not None and pattern != contains:
            raise GameError("pattern and contains must agree when both are provided")
        limit = 50 if limit is None else limit
        if limit < 0:
            raise GameError("limit must be nonnegative")
        substring = pattern if pattern is not None else contains
        result = await native("Papyrus.log", since=since, level=level, limit=limit, contains=substring)
        if summary:
            lines = result.pop("lines")
            result.update(lineCount=len(lines), severityCounts=Counter(line["severity"] for line in lines))
        return dumps(result)

    capture.register(mcp, manager, recorder)
    combat.register(mcp, native, manager)
    cast_spell_tool = spellcast.register(mcp, native, manager)
    lecture.register(mcp, native, manager, player)
    admission.register(mcp, native, manager, player, cast_spell_tool)
    places.register(mcp, native, manager)
    perception.register(mcp, native, manager)
    saves.register(mcp, manager, native)
    profile_tools.register(mcp, native, manager)
    modtest.register(mcp, native, manager, recorder)

    # ---- movement, camera, navigation, recording ----------------------------------------------

    @mcp.tool()
    async def walk(direction: str = "forward", duration_ms: int | None = None, distance: float | None = None,
                   run: bool | None = None, sprint: bool | None = None, stuck: dict | bool | None = None) -> str:
        """Move the player by holding a movement key (Move.walk): direction forward/back/left/right, for
        duration_ms (max 60000) OR until `distance` game units are covered (max 20000; 1 unit ~ 1.4 cm,
        a walking stride ~ 70). run/sprint override the run toggle for this walk. Blocks until done and
        returns the distance actually moved and the displacement. A wall that stops the player ends the walk
        within about 15 s with {"stuck": true, "error": "stuck", reason, pos, facingDeg, blockers,
        screenshotHint}: the plugin steps back, jumps and tries again first. `stuck` tunes the detector, e.g.
        {"distance": 40, "windowS": 3, "maxFailures": 3, "totalS": 20}, or false to turn it off."""
        limit = (duration_ms / 1000 + 15) if duration_ms else 135
        params = {k: v for k, v in dict(direction=direction, durationMs=duration_ms, distance=distance, run=run,
                                        sprint=sprint, stuck=stuck).items() if v is not None}
        async with MovementCap(manager) as cap:
            try:
                result = await manager.call("Move.walk", timeout=limit, **params)
            except GameError as error:
                found = stuck_result(error)
                if found is None:
                    raise
                return dumps(found)
        if cap.tripped:
            return dumps({**cap.tripped, "partial": result})
        return dumps(result)

    @mcp.tool()
    async def turn_to(heading_deg: float | None = None, x: float | None = None, y: float | None = None,
                      ref_id: str | None = None, smooth: bool | None = None) -> str:
        """Turn the player to an absolute heading (0 = north/+Y, 90 = east/+X), towards a point x,y, or
        towards a reference (refID hex). Smooth by default (180 deg/s); smooth=false snaps. For relative
        turns use look."""
        return dumps(await native("Move.turnTo", headingDeg=heading_deg, x=x, y=y, refID=ref_id, smooth=smooth))

    @mcp.tool()
    async def jump() -> str:
        """Make the player jump once (Move.jump)."""
        return dumps(await native("Move.jump"))

    @mcp.tool()
    async def sneak(on: bool) -> str:
        """Enter (on=true) or leave sneak mode; returns whether the player is sneaking afterwards."""
        return dumps(await native("Move.sneak", on=on))

    @mcp.tool()
    async def camera_state() -> str:
        """Camera mode (firstPerson/thirdPerson/free/...), camera position, yaw/pitch in degrees, zoom
        (third person, 0-1), field of view, and the player's heading/pitch."""
        return dumps(await native("Camera.state"))

    @mcp.tool()
    async def camera_set(mode: str | None = None, yaw_deg: float | None = None, pitch_deg: float | None = None,
                         zoom: float | None = None, fov: float | None = None) -> str:
        """Switch to mode first/third, set view yaw/pitch in degrees (positive pitch looks down),
        use third-person zoom 0 (close) to 1 (far), or set world FOV 5-150."""
        return dumps(await native("Camera.set", mode=mode, yawDeg=yaw_deg, pitchDeg=pitch_deg, zoom=zoom, fov=fov))

    @mcp.tool()
    async def camera_look_at(ref_id: str | None = None, x: float | None = None, y: float | None = None,
                             z: float | None = None, node: str | None = None) -> str:
        """Aim at a world point or a reference. Actors default to the head. Pick head, chest, pelvis, or
        an exact skeleton node name. Like camera_set, positive pitch looks down."""
        return dumps(await native("Camera.lookAt", refID=ref_id, x=x, y=y, z=z, node=node))

    camera_lock = asyncio.Lock()
    cinematic_restore = None

    async def wait_cinematic(epoch, expected):
        for _ in range(10):
            active = await native("Camera.cinematic", action="active", loadEpoch=epoch)
            if active.get("value") is expected:
                return True
            await asyncio.sleep(0.1)
        return False

    async def resume_cinematic(epoch, watched):
        active = await native("Camera.cinematic", action="active", loadEpoch=epoch)
        if not active.get("available"):
            return {"cinematicResumed": False}
        watching = type(watched) is int and watched >= 0
        resumed = active.get("value") is True
        if not resumed:
            await native("Camera.cinematic", action="toggleWatch" if watching else "resume",
                         loadEpoch=epoch, retry_on_disconnect=False)
            resumed = await wait_cinematic(epoch, True)
        if resumed and watching:
            current = await native("Camera.cinematic", action="watched", loadEpoch=epoch)
            return {"cinematicResumed": current.get("value") == watched, "watchedThread": current.get("value")}
        return {"cinematicResumed": resumed}

    @mcp.tool()
    async def camera_orbit(ref_id: str, node: str = "pelvis", distance: float = 120, yaw: float = 0,
                           pitch: float = 10, fov: float | None = None, follow: bool = True,
                           freeze: bool | None = None) -> str:
        """Follow a loaded actor node with a level free camera, including during an OStim VN scene.
        Yaw 0 is behind the actor and 180 is in front. Positive pitch looks down.
        Set distance in game units. Omit fov to keep the current lens. follow=false keeps the same
        framing during equip/unequip comparisons. freeze=true pauses the whole world while framing.
        Omit freeze to keep the current orbit mode. Call camera_restore to return camera control and resume."""
        return dumps(await orbit_camera(ref_id, node, distance, yaw, pitch, fov, follow, freeze))

    async def orbit_camera(ref_id, node="pelvis", distance=120, yaw=0, pitch=10, fov=None, follow=True,
                           freeze=None, expected=None):
        nonlocal cinematic_restore
        async with camera_lock:
            epoch = (await native("Events.snapshot")).get("loadEpoch")
            session = manager.session_id
            if expected is not None and expected != (session, epoch):
                raise GameError("The game or save changed before the pose could be frozen")
            current = await native("Camera.state")
            if cinematic_restore and cinematic_restore[:2] != (session, epoch):
                cinematic_restore = None
            if not current.get("orbit"):
                active = await native("Camera.cinematic", action="active", loadEpoch=epoch)
                if active.get("value"):
                    watched = await native("Camera.cinematic", action="watched", loadEpoch=epoch)
                    cinematic_restore = (session, epoch, watched.get("value"))
                    await native("Camera.cinematic", action="stop", loadEpoch=epoch, retry_on_disconnect=False)
                    if not await wait_cinematic(epoch, False):
                        raise GameError("Cinematic OStim Camera did not release control for the orbit")
            try:
                result = await native("Camera.orbit", refID=ref_id, node=node, distance=distance, yawDeg=yaw,
                                      pitchDeg=pitch, fov=fov, follow=False if not follow else None,
                                      freeze=freeze, loadEpoch=epoch, retry_on_disconnect=False)
            except (GameError, TimeoutError):
                if cinematic_restore and cinematic_restore[:2] == (manager.session_id, epoch):
                    with contextlib.suppress(GameError, TimeoutError):
                        if not (await native("Camera.state")).get("orbit") and (
                                await resume_cinematic(epoch, cinematic_restore[2]))["cinematicResumed"]:
                            cinematic_restore = None
                raise
            return result

    @mcp.tool()
    async def camera_restore() -> str:
        """End camera_orbit and return control to the previous camera. If Cinematic OStim Camera was
        filming, ask it to resume filming. Reports whether the cinematic camera resumed."""
        nonlocal cinematic_restore
        async with camera_lock:
            epoch = (await native("Events.snapshot")).get("loadEpoch")
            result = await native("Camera.restore", loadEpoch=epoch, retry_on_disconnect=False)
            restore = cinematic_restore
            if restore and restore[:2] != (manager.session_id, epoch):
                cinematic_restore = restore = None
            if result.get("restored") and restore:
                result.update(await resume_cinematic(epoch, restore[2]))
                if result["cinematicResumed"]:
                    cinematic_restore = None
            return dumps(result)

    @mcp.tool()
    async def mcm_get(mod: str | None = None, setting: str | None = None) -> str:
        """Read live values from SkyUI MCM scripts. Omit mod to list menus, or omit setting to list
        readable field names and backing script properties. Use a menu name or its script class.
        Example OStim fields are Main.OStimIntendedSexOnly, DefaultStrapOn and PlayerStrapOn.
        Reads stored fields, linked global values and the two OStim equipment labels."""
        return dumps(await native("MCM.get", mod=mod, setting=setting))

    @mcp.tool()
    async def nav_nearby(radius: float = 3000, kind: str = "any", limit: int = 30) -> str:
        """Named references around the player, nearest first: refID, name, position, distance and kind
        (actor, door, object; loadDoor marks doors to another cell). radius 100-20000 game units. Use
        the refIDs as goals for nav_goto, turn_to or camera_look_at."""
        return dumps(await native("Nav.nearby", radius=radius, kind=kind, limit=limit))

    @mcp.tool()
    async def nav_places(contains: str = "", limit: int = 50) -> str:
        """Named locations that have a map marker (cities, villages, dungeons): name as shown in the
        game's language, location form id, marker position and worldspace. Use the name or the location
        id as {"place": ...} in nav_goto; on a localized game the names are translated."""
        return dumps(await native("Nav.places", contains=contains or None, limit=limit))

    @mcp.tool()
    async def nav_goto(goal: dict | str, mode: str = "input", timeout_s: float | None = None, run: bool | None = None,
                       sprint: bool | None = None, on_combat: str | None = None, on_dialogue: str | None = None,
                       on_message_box: str | None = None, on_menu: str | None = None,
                       invulnerable: bool | None = None, via: list | None = None, route: str | None = None,
                       activate: bool | None = None, stuck: dict | bool | None = None, replace: bool = True,
                       quest: str | None = None) -> str:
        """Start walking the player to a goal in the background (Nav.goto); returns at once. goal is one of
        {"refID": "0001A2B3"}, {"x":..,"y":..,"z":..}, {"cell": "<editor id>"}, {"place": "Riverwood"} (a
        location name or id from nav_places), {"questTarget": "<quest editor id, id or name>"} (where the compass
        marker points, see quest_targets; "" takes the first running quest, the tracked one first, and the reply's questUsed
        says which; prefer the `quest` argument: the quest's editor id or hex form id, refused when it is unknown or
        a partial name matches several quests; questUsed reports the quest, objective and alias walked to) or {"near": "<refID>", "radius": 300}; a plain placed ref id string means {"refID": ...}. activate: true
        stops within activation reach of a reference goal (90 units unless the goal gives a radius) and activates it
        (open the door, talk to the NPC). Time spent in loading screens does not count against timeout_s. After a
        door into an exterior the trip prefers the long-range route, and the door just used is not taken back.
        mode "input" steers with real key presses
        over the loaded navmesh (replans as cells stream in, jumps/strafes/backs up when stuck, uses a load
        door one hop away); mode "ai" hands the player to the engine's pathfinder. Long trips: input mode
        takes a long-range route over the worldspace graph (built offline by skyrim-devtools-navgraph on the
        test PC) for goals over 8000 units away in the player's worldspace and walks it gate by gate;
        route "global" insists on it, route "local" turns it off.
        Interruptions are handled per policy and reported as navInterrupted/navResumed events: on_combat flee
        (default: keep to the route at a sprint), fight (draw, attack the nearest enemy, then resume), stop or
        ignore; on_dialogue close (default; Cancel, then hide, then the last topic for forced greetings), stop or
        wait; on_combat "resume" stops the trip when a fight starts and lets nav_wait carry on to the goal once no
        hostile is left (reply lists resumedAfterCombat); on_message_box firstButton (default), stop or wait; on_menu close (default), stop or wait. Loading,
        knockdown and paralysis are waited out; death fails the trip. A trip resumes from wherever the player is
        once the interruption clears.
        invulnerable: true turns on god mode for the trip and restores it after. via: [[x,y,z], ...] waypoints; route: "global",
        "local" or a recording name to follow (input mode). Follow with nav_status / nav_wait; stop with nav_cancel. Speed long
        trips with the console: `sgtm 4` (also speeds everything else; set back with `sgtm 1`).
        Stuck handling: the trip steps back, jumps and replans (marking the spot and any door as blocked) when
        it stops getting anywhere, when the distance to the goal stops shrinking (15 s) or when it keeps
        re-entering the same door, and then fails with `stuck` (nav_wait shows it under "stuck"). `stuck`
        tunes it: {"distance": 40, "windowS": 3, "maxFailures": 3, "totalS": 20, "progressWindowS": 15,
        "progressGain": 100, "doorRepeat": 2, "doorWindowS": 60}, or false to turn it off. replace (default true)
        cancels a navigation that is still running (or left behind by a tool) and starts this one; false refuses."""
        goal = flows.goal_dict(goal)
        goal, quest_used = await flows.pin_quest_goal(native, goal, quest)
        if player.enabled:
            on_dialogue = on_dialogue or "stop"
            on_message_box = on_message_box or "stop"
            on_menu = on_menu or "stop"
        params = dict(goal=goal, mode=mode, timeoutS=timeout_s, run=run, sprint=sprint,
                      onCombat=on_combat, onDialogue=on_dialogue, onMessageBox=on_message_box,
                      onMenu=on_menu, invulnerable=invulnerable, via=via, route=route,
                      activate=True if activate else None, stuck=stuck)
        if refusal := await flows.unreachable_goal(native, goal, via, route):
            return dumps(refusal)
        if on_combat == "resume":
            params["onCombat"] = "stop"  # the trip ends on combat; nav_wait resumes it once the enemies are dead
        manager.last_nav = {"session": manager.session_id, "params": dict(params), "resumes": 0}
        started = await flows.start_nav(native, **params) if replace else await native("Nav.goto", **params)
        if quest_used and isinstance(started, dict):
            started = {**started, "questUsed": quest_used}
        return dumps(started)

    @mcp.tool()
    async def nav_plan(ref_id: str | None = None, x: float | None = None, y: float | None = None,
                       z: float | None = None, route: str = "local") -> str:
        """Plan without moving: the path over the loaded navmeshes from the player to a reference or point.
        route "global" adds the long-range route over the worldspace graph (global.points, length, cost),
        and the local plan then runs to its first gate. Save the reply to a file and pass it to
        trajectory_plot as route to draw it under a recording."""
        return dumps(await native("Nav.plan", refID=ref_id, x=x, y=y, z=z, route=route))

    @mcp.tool()
    async def nav_status() -> str:
        """The running navigation (state planning/moving/recovering/paused/door, distanceRemaining, etaS,
        stuckCount, replans, waypoint) or, when idle, the last one's outcome and reason."""
        return dumps(await native("Nav.status"))

    @mcp.tool()
    async def nav_wait(timeout_s: float = 120, poll_s: float = 2, resume_after_combat: bool = True) -> str:
        """Block until the running navigation ends (arrived/failed/cancelled) or timeout_s (max 300)
        passes; returns the final summary or the current status; a trip that ended stuck has "error": "stuck" and
        the details under "stuck" (reason, pos, facingDeg, blockers). Call again to keep waiting. A cell load
        (the game cannot answer for a while) counts as progress: that time is not counted against timeout_s.
        A trip that ended because combat stopped it (on_combat stop/resume) is restarted toward the same goal
        (up to 3 times, `resumedAfterCombat`) once no hostile is left, unless resume_after_combat=false; while an
        enemy lives it returns the trip's result with `combat` (the hostiles) and a hint instead of walking on."""
        began = time.monotonic()
        loading_s = 0.0
        timeout_s = min(max(timeout_s, 1), 300)
        while True:
            tick = time.monotonic()
            try:
                status = await native("Nav.status")
            except GameError as error:
                if not is_busy_error(error):
                    raise
                await asyncio.sleep(max(poll_s, 0.25))
                loading_s += time.monotonic() - tick
                continue
            if not status.get("active"):
                last = status.get("last") or {}
                saved = getattr(manager, "last_nav", None)
                blob = " ".join(str(last.get(k)) for k in ("reason", "error", "interruption") if last.get(k)).casefold()
                if resume_after_combat and last.get("state") == "failed" and "combat" in blob and saved                         and saved.get("session") == manager.session_id:
                    report = await flows.combat_report(native)
                    if not report.get("hostileTotal") and saved["resumes"] < 3:
                        saved["resumes"] += 1
                        await flows.start_nav(native, **saved["params"])
                        continue
                    if report.get("hostileTotal"):
                        return dumps({"done": True, **last, "combat": report, "resumedAfterCombat": saved["resumes"],
                                      "hint": "combat stopped the trip and an enemy is alive: combat_fight, then "
                                              "nav_goto again (or nav_wait: it resumes once nothing hostile is left)"})
                if saved and saved.get("resumes") and not last.get("stuck"):
                    return dumps({"done": True, "resumedAfterCombat": saved["resumes"], **last})
                from .places import ladder_hint
                climb = ladder_hint(last, (saved or {}).get("params", {}).get("goal")) if last.get("state") == "failed"                     or last.get("stuck") else None
                extra = {"hint": climb} if climb and "hint" not in last else {}
                if last.get("stuck"):
                    return dumps({"done": True, "error": "stuck", **last, **extra})
                return dumps({"done": True, **last, **extra})
            if status["nav"].get("loading"):
                loading_s += time.monotonic() - tick + max(poll_s, 0.25)
            if time.monotonic() - began - loading_s >= timeout_s:
                return dumps({"done": False, **status["nav"]})
            await asyncio.sleep(max(poll_s, 0.25))

    @mcp.tool()
    async def nav_cancel() -> str:
        """Stop the running navigation and release the movement keys. Also clears a navigation a tool left
        behind (it cancels with and without the id and re-checks Nav.status). Reply: cancelled (one was running),
        active (still running after the cancel: should be false)."""
        before = await native("Nav.status")
        reply = await native("Nav.cancel")
        cleared = await flows.clear_nav(native)
        if before.get("active") and not reply.get("cancelled"):
            reply["cancelled"] = cleared
        reply.update(wasActive=bool(before.get("active")), active=not cleared)
        if not cleared:
            reply["hint"] = "the navigation would not cancel: game_status, then game_stop and game_start"
        return dumps(reply)

    @mcp.tool()
    async def record_start(hz: float | None = None, fields: list[str] | None = None, name: str | None = None) -> str:
        """Record the player's trajectory to a JSONL file on the test PC at hz samples/s (1-60, default 20).
        fields from player, camera, state, input, perf (default all). Stop with record_stop."""
        return dumps(await native("Record.start", hz=hz, fields=fields, name=name))

    @mcp.tool()
    async def record_stop() -> str:
        """Stop recording; returns samples, duration, distance and the file name for record_fetch."""
        return dumps(await native("Record.stop"))

    @mcp.tool()
    async def record_fetch(name: str, dest_dir: str | None = None, plot: bool = True) -> str:
        """Copy a recording from the test PC to this machine (scp via the host config) and, by default,
        write a top-down SVG plot next to it. Returns local paths and a summary (distance, duration, stuck)."""
        from .. import trajectory

        listing = await native("Record.list")
        match = next((r for r in listing["recordings"] if r["name"] == name or r["file"] == name), None)
        if match is None:
            raise GameError(f"no recording {name}; known: {[r['name'] for r in listing['recordings']]}")
        folder = Path(dest_dir or manager.config.get("recordingsDir") or "recordings").expanduser()
        local = await trajectory.fetch(manager.config, match["path"], folder / match["file"])
        samples = trajectory.load(local)
        result = {"file": str(local), "summary": trajectory.summarize(samples)}
        if plot and len(samples) >= 2:
            svg = local.with_suffix(".svg")
            svg.write_text(trajectory.plot_svg(samples, title=match["name"]), encoding="utf-8")
            result["plot"] = str(svg)
        return dumps(result)

    @mcp.tool()
    async def pose_actor(ref: str, event: str, freeze: bool = False, settle_s: float = 0.5) -> str:
        """Play a named idle animation graph event on a loaded actor. Use player or a hex ref ID.
        Choose a looping idle for a sustained pose, and send IdleForceDefaultState to release it.
        freeze=true waits settle_s seconds, then opens a frozen orbit for inspection. This pauses the
        whole world. Use camera_restore to resume, then send the release event. The player needs third person."""
        if not 0 <= settle_s <= 10:
            raise GameError("settle_s must be between 0 and 10 seconds")
        ref_id = "14" if ref.casefold() == "player" else ref
        session = manager.session_id
        epoch = (await native("Events.snapshot")).get("loadEpoch")
        result = await native("Actor.pose", refID=ref_id, event=event, loadEpoch=epoch, retry_on_disconnect=False)
        if not result["ok"]:
            result["hint"] = "The actor's graph rejected the event. Check its name and installed behaviors."
        elif freeze:
            await asyncio.sleep(settle_s)
            result["camera"] = await orbit_camera(ref_id, freeze=True, yaw=180, expected=(session, epoch))
        return dumps(result)

    @mcp.tool()
    async def trajectory_plot(file: str, output: str | None = None, color_by: str = "speed",
                              route: str | None = None) -> str:
        """Plot a fetched local recording as a top-down SVG (north up) coloured by speed or frame time,
        with start/end and stuck markers. route: a local file with a nav_plan reply or navRoute events,
        drawn under the path as a dashed line. Returns the SVG path and a summary."""
        from .. import trajectory

        samples = trajectory.load(file)
        routes = trajectory.load_routes(route) if route else ()
        out = Path(output) if output else Path(file).with_suffix(".svg")
        out.write_text(trajectory.plot_svg(samples, color_by=color_by, title=Path(file).stem, routes=routes),
                       encoding="utf-8")
        return dumps({"plot": str(out), "summary": trajectory.summarize(samples)})

    @mcp.tool()
    async def record_replay_camera(name: str, speed: float | None = None, method: str | None = None) -> str:
        """Play a recording's camera path back as a flythrough (free camera by default; method "player"
        moves the player along it instead). Returns at once; the replayFinished event marks the end."""
        return dumps(await native("Record.replayCamera", name=name, speed=speed, method=method))

    return mcp


def load_config(path):
    path = path or os.environ.get("SKYRIM_USE_CONFIG")
    if not path:
        raise SystemExit("skyrim-use: pass --config <file.json> (or set SKYRIM_USE_CONFIG)")
    return json.loads(Path(path).expanduser().read_text())


def main(argv=None):
    parser = argparse.ArgumentParser(prog="skyrim-use", description="MCP server for playtesting Skyrim.")
    parser.add_argument("--config", help="host config JSON, as used by skyrim-devtools-smoke")
    options = parser.parse_args(argv)
    manager = GameManager(load_config(options.config))
    build_server(manager).run(transport="stdio")
    return 0
