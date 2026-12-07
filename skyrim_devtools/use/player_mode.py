"""Player-facing actions and a server-side guard for blind playtests."""

import asyncio
import base64
from contextlib import suppress
import json
import math
import os
import time

from . import flows
from .manager import GameError, input_ready
from .timeline import now_ms

# Session setup and save handling: a blind run still has to pick a profile, load its fixture and keep saves,
# and none of these reveal anything about the mod under test.
SETUP_TOOLS = frozenset("""
    game_profile game_launch_plan game_preflight game_hang_dump list_saves load_save reload game_save
    agent_alerts events_drain test_language suppress_tutorials
""".split())

# An explicit list also keeps newly added developer tools out of blind runs by default.
PLAYER_TOOLS = frozenset("""
    naive_mode game_start game_stop game_status game_focus snapshot list_menus
    open_menu close_menu press_control press_key mouse release_all_input look wait_for wait_seconds
    screenshot player_inventory world_crosshair activate message_box message_box_select
    ui_list_items ui_select_item ui_favorite_item ui_list
    dialogue_start dialogue_state dialogue_select dialogue_wait dialogue_advance dialogue_close
    walk turn_to jump sneak nav_goto nav_status nav_wait nav_cancel hud_text journal_read
    walk_to_quest_marker wait_hours sleep_in_bed fast_travel pass_days safety starter_kit popup_guard note
    vanilla_advance vn_read vn_pick vn_forward wait_until_hour follow_npc cast_spell
""".split()) | SETUP_TOOLS

CONTROL_NAMES = frozenset("""
    activate accept cancel up down left right forward back strafeleft straferight jump sneak sprint
    journal map wait ready_weapon tween_menu quick_inventory quick_magic quick_stats quick_map
    favorites left_attack right_attack block auto_move run toggle_run shout hotkey1 hotkey2 hotkey3
    hotkey4 hotkey5 hotkey6 hotkey7 hotkey8
""".replace("_", "").split())

MENU_NAMES = frozenset({
    "journal menu", "mapmenu", "inventorymenu", "magicmenu", "statsmenu", "favoritesmenu", "tweenmenu",
})

KEY_NAMES = set("abcdefghijklmnopqrstuvwxyz0123456789") | {
    "escape", "tab", "space", "enter", "up", "down", "left", "right", "lalt", "ralt", "lshift", "rshift",
}


class PlayerMode:
    def __init__(self, recorder, enabled=None):
        self.enabled = (os.environ.get("SKYRIM_USE_NAIVE", "").strip().casefold() in {"1", "on", "true"}
                        if enabled is None else enabled)
        self.recorder = recorder
        self.guard = False
        self.kit_used = False
        self.action = asyncio.Lock()
        self.monitor = None
        self.directory = recorder.directory / f"{recorder.path.stem}-evidence"
        self.transcript = self.directory / "transcript.jsonl"
        self.progress = self.directory / "PROGRESS.md"
        self.hud_seq = None
        self.journal = None
        self.scope = None
        self.last_popup = None
        self.screenshots = 0

    def check(self, name, args):
        if not self.enabled:
            return
        blocked = (
            name not in PLAYER_TOOLS
            or (name == "game_start" and (args.get("setup") or args.get("playtest_mode")))
            or (name in {"open_menu", "close_menu"} and str(args.get("name")).casefold() not in MENU_NAMES)
            or (name == "press_key" and str(args.get("key")).casefold() not in KEY_NAMES)
            or (name == "press_control" and str(args.get("name")).casefold().replace(" ", "") not in CONTROL_NAMES)
            or (name == "wait_for" and any(args.get(key) is not None for key in ("method", "path", "event_type")))
            or (name == "activate" and (args.get("force") or args.get("max_distance") is not None))
            or (name in {"dialogue_select", "dialogue_wait"} and (args.get("after_quest") or args.get("wait_for_story")))
            or (name == "screenshot" and args.get("include_ui") is False)
            or (name == "cast_spell" and args.get("mode") != "input")
            or (name == "nav_goto" and (
                args.get("mode", "input") != "input" or args.get("invulnerable") or args.get("via")
                or args.get("route") not in (None, "local", "global")
                or args.get("on_dialogue") not in (None, "stop", "wait")
                or args.get("on_message_box") not in (None, "stop", "wait")
                or args.get("on_menu") not in (None, "stop", "wait")
                or "questTarget" in (args.get("goal") or {})))
        )
        if blocked:
            raise GameError(f"{name} is unavailable in naive mode (a blind-player run). Use player controls, "
                            "journal_read, walk_to_quest_marker or the documented playtest shortcuts; for developer "
                            "setup call naive_mode on=false first (and naive_mode on=true after it).")

    async def evidence(self, native, kind, data, *, screenshot=False):
        ms = now_ms()
        self.directory.mkdir(parents=True, exist_ok=True)
        path = None
        if screenshot:
            with suppress(GameError, ValueError, OSError):
                frame = await native("Screen.capture", format="jpeg", maxWidth=1024, includeUI=True,
                                     retry_on_disconnect=False, timeout=5)
                image = frame.get("data") or frame.get("base64") or frame.get("image") or frame.get("jpeg")
                if isinstance(image, str):
                    self.screenshots += 1
                    path = self.directory / f"{ms}-{self.screenshots:04}.jpg"
                    path.write_bytes(base64.b64decode(image, validate=True))
        entry = {"ms": ms, "type": kind, "data": data, "screenshot": str(path) if path else None}
        with self.transcript.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
        return entry

    def start_monitor(self, native, manager):
        if (self.enabled or self.guard) and (self.monitor is None or self.monitor.done()):
            self.monitor = asyncio.create_task(self.observe(native, manager))

    async def stop_monitor(self):
        if self.monitor:
            self.monitor.cancel()
            with suppress(asyncio.CancelledError):
                await self.monitor
            self.monitor = None

    async def observe(self, native, manager):
        while self.enabled or self.guard:
            await asyncio.sleep(0.5)
            if not manager.alive:
                continue
            if self.guard:
                with suppress(GameError):
                    await self.dismiss_known_popup(native)
            if self.enabled:
                with suppress(GameError):
                    await self.record_observations(native, manager)

    async def dismiss_known_popup(self, native):
        box = await native("UI.messageBox", retry_on_disconnect=False)
        if not box.get("open"):
            self.last_popup = None
            return
        message = box.get("text", "")
        buttons = [button.casefold() for button in box.get("buttons", [])]
        signature = (message, tuple(buttons))
        if signature == self.last_popup:
            return
        text = message.casefold()
        if "configure scene" in text and buttons.count("cancel") == 1:
            await native("UI.messageBoxSelect", index=buttons.index("cancel"), messageText=message,
                         retry_on_disconnect=False)
            action = "Cancel"
        elif "ostim" in text and ("add actor" in text or "add-actor" in text):
            await native("Input.key", key="Escape", retry_on_disconnect=False)
            action = "Escape"
        else:
            return
        self.last_popup = signature
        await asyncio.sleep(0.2)
        after = await native("UI.messageBox", retry_on_disconnect=False)
        await self.evidence(native, "popup", {"text": message, "action": action,
                                             "closed": not after.get("open") or after.get("text") != message},
                            screenshot=True)

    async def record_observations(self, native, manager):
        if manager.session_id != self.scope:
            self.scope = manager.session_id
            self.hud_seq = None
            self.journal = None
        hud = await native("UI.hudHistory", since=self.hud_seq, limit=256, retry_on_disconnect=False)
        events = [entry for entry in hud["entries"] if entry["type"] != "subtitle"]
        if events or hud.get("lost"):
            await self.evidence(native, "hud", {"entries": events, "lost": hud.get("lost", 0)}, screenshot=True)
        self.hud_seq = hud["cursor"]
        journal = await native("Journal.read", retry_on_disconnect=False)
        content = [{**quest, "objectives": [{key: obj[key] for key in ("text", "state")}
                                          for obj in quest["objectives"]]} for quest in journal["quests"]]
        if content != self.journal:
            await self.evidence(native, "journal", journal, screenshot=True)
            self.journal = content


async def use_wait_menu(native, manager, hours, timeout_s):
    if not 1 <= hours <= 24 or not 5 <= timeout_s <= 300:
        raise GameError("hours must be 1 to 24 and timeout_s 5 to 300")
    snapshot = await native("Events.snapshot")
    if not input_ready(snapshot):
        raise GameError("wait_hours needs a playable world")
    session, epoch = manager.session_id, snapshot["loadEpoch"]
    deadline = time.monotonic() + timeout_s
    before = await native("Game.time")
    await native("Input.control", name="Wait", retry_on_disconnect=False)

    async def state():
        result = await native("Sleep.state", retry_on_disconnect=False)
        if manager.session_id != session or result["loadEpoch"] != epoch:
            raise GameError("The world changed during wait_hours")
        return result

    opening_deadline = min(deadline, time.monotonic() + 2)
    while True:
        menu = await state()
        if menu["messageBox"] or menu["sleeping"]:
            return {"ok": False, "reason": "wait-blocked"}
        if menu["open"]:
            break
        if time.monotonic() >= opening_deadline:
            return {"ok": False, "reason": "wait-menu-did-not-open"}
        await asyncio.sleep(0.1)

    await asyncio.sleep(0.3)  # The newly opened vanilla menu has an input debounce.
    await native("Sleep.confirm", hours=hours, sleeping=False, loadEpoch=epoch, retry_on_disconnect=False)
    while True:
        menu = await state()
        if not menu["open"] or menu["messageBox"] or time.monotonic() >= deadline:
            clock = await native("Game.time", retry_on_disconnect=False)
            elapsed = round((clock["daysPassed"] - before["daysPassed"]) * 24, 4)
            ok = not menu["open"] and elapsed >= hours - 0.05
            return {"ok": ok, "reason": None if ok else "wait-not-completed", "hours": hours,
                    "advancedHours": elapsed, "time": clock}
        await asyncio.sleep(0.15)


async def rest_evidence(native, action):
    mark = await native("UI.hudHistory", mark=True)
    result = await action()
    hud = await native("UI.hudHistory", since=mark["cursor"], limit=256)
    if hud["loadEpoch"] != mark["loadEpoch"]:
        raise GameError("The world changed during rest")
    box = await native("UI.messageBox")
    return {**result, "notifications": [e for e in hud["entries"] if e["type"] != "subtitle"],
            "lostNotifications": hud.get("lost", 0), "popup": box if box.get("open") else None}


async def travel_on_map(native, manager, name, timeout_s):
    if not name.strip() or not 5 <= timeout_s <= 180:
        raise GameError("Provide a map label and timeout_s between 5 and 180")
    box = await native("UI.messageBox")
    if box.get("open"):
        return {"ok": False, "reason": "message-box-open", "popup": box}
    start = await native("Player.state")
    await native("Input.control", name="Quick Map", retry_on_disconnect=False)
    deadline = time.monotonic() + min(timeout_s, 10)
    while time.monotonic() < deadline:
        if (await native("UI.isMenuOpen", name="MapMenu"))["open"]:
            picked = await native("Map.fastTravelSelect", name=name, retry_on_disconnect=False)
            if picked["status"] != "loading-markers":
                break
        await asyncio.sleep(0.15)
    else:
        return {"ok": False, "reason": "map-markers-unavailable"}
    if picked["status"] != "selected":
        return {"ok": False, "reason": picked["status"]}

    while time.monotonic() < deadline:
        box = await native("UI.messageBox")
        if box.get("open"):
            labels = [button.casefold() for button in box.get("buttons", [])]
            prompt = box.get("text", "")
            if "fast travel" not in prompt.casefold() or name.casefold() not in prompt.casefold() or labels.count("yes") != 1:
                return {"ok": False, "reason": "fast-travel-not-confirmable", "popup": box}
            await native("UI.messageBoxSelect", index=labels.index("yes"), messageText=prompt, retry_on_disconnect=False)
            break
        await asyncio.sleep(0.15)
    else:
        return {"ok": False, "reason": "fast-travel-prompt-missing"}
    session = manager.session_id
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline and manager.session_id == session:
        menus = await native("Events.snapshot")
        if input_ready(menus) and all(menu["name"] != "MapMenu" for menu in menus.get("menus", [])):
            player = await native("Player.state")
            if player["cell"] != start["cell"] or player["pos"] != start["pos"]:
                return {"ok": True, "destination": name, "time": await native("Game.time")}
        await asyncio.sleep(0.25)
    return {"ok": False, "reason": "fast-travel-arrival-not-observed"}


def hours_to_dawn(hour):
    return max(1, min(24, math.ceil((6 - hour) % 24 or 24)))


def in_destination(state, where):
    if where == "here":
        return True
    locations = [state.get("location", "")]
    locations.extend(entry.get("name", "") for entry in state.get("locationChain", []))
    return any(where in str(place).casefold() for place in locations)


async def sleep_until_dawns(native, manager, sleep_at_bed, days, where, timeout_s):
    where = where.casefold()
    if not 1 <= days <= 14 or where not in {"here", "college", "winterhold"}:
        raise GameError("n must be 1 to 14 and where must be Winterhold, College, or here")
    if not in_destination(await native("Player.state"), where):
        place = "College of Winterhold" if where == "college" else "Winterhold"
        trip = await travel_on_map(native, manager, place, timeout_s)
        if not trip["ok"]:
            return {**trip, "dawns": []}
    dawns = []
    for _ in range(days):
        if not in_destination(await native("Player.state"), where):
            return {"ok": False, "reason": "left-destination", "dawns": dawns}
        clock = await native("Game.time")
        hours = hours_to_dawn(clock["hour"])
        sleep = await rest_evidence(native, lambda: sleep_at_bed(hours, timeout_s=timeout_s))
        if not sleep["ok"]:
            return {**sleep, "dawns": dawns}
        dawns.append(sleep)
    return {"ok": True, "dawns": dawns, "time": dawns[-1]["wakeTime"]}


def register(mcp, native, manager, mode, sleep_at_bed):
    def output(value):
        return json.dumps(value, ensure_ascii=False)

    @mcp.tool()
    async def naive_mode(on: bool | None = None) -> str:
        """Read, enable (on=true) or disable (on=false) naive mode, the blind-player guard that hides developer
        tools. Session setup stays allowed in it: game_profile, load_save, reload, game_save, list_saves. Turning it
        off is logged in the transcript, so a report can show which steps used developer tools."""
        if on is not None and on != mode.enabled:
            mode.enabled = bool(on)
            await mode.evidence(native, "naive-mode", {"enabled": mode.enabled})
            if mode.enabled:
                mode.start_monitor(native, manager)
            elif not mode.guard:
                await mode.stop_monitor()
        return output({"enabled": mode.enabled, "transcript": str(mode.transcript)})

    @mcp.tool()
    async def journal_read() -> str:
        """Read active journal entries, descriptions, visible objectives, and tracked map and compass markers."""
        return output(await native("Journal.read"))

    @mcp.tool()
    async def walk_to_quest_marker(quest: str = "", timeout_s: float = 120) -> str:
        """Walk to a tracked compass marker. Use the Journal title, or omit it to follow the first tracked marker.
        Stops for dialogue, combat or a menu so you can decide what to do next."""
        if not 1 <= timeout_s <= 180:
            raise GameError("timeout_s must be 1 to 180")
        return output(await flows.walk_to_goal(native, manager, {"questTarget": quest, "trackedOnly": True},
                                               timeout_s, route=None))

    @mcp.tool()
    async def wait_hours(hours: int, timeout_s: float = 90) -> str:
        """Wait 1 to 24 hours using Skyrim's Wait control and slider. Returns game time and new HUD notices."""
        async with mode.action:
            return output(await rest_evidence(native, lambda: use_wait_menu(native, manager, hours, timeout_s)))

    @mcp.tool()
    async def vn_read() -> str:
        """Read the OStim VN overlay's current visible speaker, line, choice text and whether the beat ends the story."""
        return output(await native("VN.overlay", action="read"))

    @mcp.tool()
    async def vn_pick(text: str, ordinal: int | None = None) -> str:
        """Pick a visible OStim VN choice by exact text. For identical labels, pass their one-based ordinal."""
        async with mode.action:
            result = await native("VN.overlay", action="pick", text=text, ordinal=ordinal, retry_on_disconnect=False)
            if mode.enabled and result.get("ok"):
                choice = {"text": result["choice"]}
                if "ordinal" in result:
                    choice["ordinal"] = result["ordinal"]
                await mode.evidence(native, "vn-choice", choice, screenshot=True)
            return output(result)

    @mcp.tool()
    async def vn_forward() -> str:
        """Press the visible Next button on the OStim VN overlay."""
        return output(await native("VN.overlay", action="forward", retry_on_disconnect=False))

    @mcp.tool()
    async def fast_travel(to: str, timeout_s: float = 60) -> str:
        """Use the world map to fast travel to a discovered marker. Use the map label, including spaces."""
        async with mode.action:
            await mode.evidence(native, "shortcut", {"tool": "fast_travel", "to": to})
            return output(await travel_on_map(native, manager, to, timeout_s))

    @mcp.tool()
    async def pass_days(n: int, where: str = "here", timeout_s: float = 90) -> str:
        """Use for multi-morning objectives. Travel to Winterhold or College if requested, then sleep in an
        accessible bed through each dawn. Rent a room in dialogue first if you lack an available bed."""
        async with mode.action:
            await mode.evidence(native, "shortcut", {"tool": "pass_days", "n": n, "where": where})
            return output(await sleep_until_dawns(native, manager, sleep_at_bed, n, where, timeout_s))

    @mcp.tool()
    async def safety(on: bool) -> str:
        """Use to survive incidental combat during a test run. Toggle the player's vanilla god mode."""
        async with mode.action:
            await mode.evidence(native, "shortcut", {"tool": "safety", "on": on})
            return output(await native("Playtest.safety", enabled=on, retry_on_disconnect=False))

    @mcp.tool()
    async def starter_kit() -> str:
        """Use once at run start for a prepared College applicant. Adds 500 gold, College robes and the five
        vanilla admissions spells."""
        async with mode.action:
            await mode.evidence(native, "shortcut", {"tool": "starter_kit"})
            if mode.kit_used:
                raise GameError("starter_kit was already used in this server run")
            # A lost reply might follow successful delivery. Only a known RPC rejection permits a retry.
            mode.kit_used = True
            try:
                return output(await native("Playtest.starterKit", retry_on_disconnect=False))
            except GameError as error:
                if error.rpc_code is not None:
                    mode.kit_used = False
                raise

    @mcp.tool()
    async def popup_guard(on: bool) -> str:
        """Use during story runs to cancel recognized OStim setup popups. Logs each dismissal attempt."""
        mode.guard = on
        mode.start_monitor(native, manager)
        await mode.evidence(native, "shortcut", {"tool": "popup_guard", "on": on})
        return output({"enabled": mode.guard})

    @mcp.tool()
    async def note(text: str) -> str:
        """Record what you saw or what you think you should do next in the run's transcript and PROGRESS.md."""
        if not text.strip() or len(text) > 8000:
            raise GameError("Write a nonempty note of at most 8000 characters")
        entry = await mode.evidence(native, "note", {"text": text.strip()}, screenshot=manager.alive)
        with mode.progress.open("a", encoding="utf-8") as handle:
            stamp = time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(entry["ms"] / 1000))
            handle.write(f"\n## {stamp}\n\n{text.strip()}\n")
        return output({"transcript": str(mode.transcript), "progress": str(mode.progress)})

