"""Player-facing actions and a server-side guard for blind playtests."""

import asyncio
import base64
from contextlib import suppress
import json
import math
import os
import re
import time

from . import flows
from .manager import GameError, input_ready
from .timeline import now_ms

# Session setup and save handling: a blind run still has to pick a profile, load its fixture and keep saves,
# and none of these reveal anything about the mod under test.
SETUP_TOOLS = frozenset("""
    game_profile game_launch_plan game_preflight game_hang_dump list_saves load_save reload game_save
    agent_alerts events_drain test_language suppress_tutorials ostim_end_thread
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
    vanilla_advance vn_read vn_pick vn_forward vn_advance dialogue_advance_until wait_until_hour follow_npc cast_spell
    cast_when_subtitle attend_lecture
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


def _goal(goal):
    try:
        return flows.goal_dict(goal or {})
    except GameError:
        return {}


class PlayerMode:
    def __init__(self, recorder, enabled=None):
        from_env = os.environ.get("SKYRIM_USE_NAIVE", "").strip().casefold() in {"1", "on", "true"}
        self.enabled = from_env if enabled is None else enabled
        # a server started with SKYRIM_USE_NAIVE=1 enforces naive mode from launch: it cannot be turned off
        self.locked = enabled is None and from_env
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
            or (name == "open_menu" and str(args.get("name")).casefold() not in MENU_NAMES)
            or (name == "close_menu" and args.get("name") is not None and
                str(args["name"]).casefold() not in MENU_NAMES)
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
                or "questTarget" in _goal(args.get("goal"))))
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

    async def state():
        result = await native("Sleep.state", retry_on_disconnect=False)
        if manager.session_id != session or result["loadEpoch"] != epoch:
            raise GameError("The world changed during wait_hours")
        return result

    # The Wait key only works while the window has the foreground, and only where the game allows waiting. Try the
    # key, then the key after focusing the window, then open the menu directly; say which one worked.
    attempts = ["control", "focus+control", "openMenu"]
    opened_by = None
    for attempt in attempts:
        if attempt == "focus+control":
            from .focus import focus_game
            with suppress(Exception):
                await focus_game()
                await asyncio.sleep(0.4)
        if attempt == "openMenu":
            with suppress(GameError):
                await native("UI.openMenu", name="Sleep/Wait Menu", wait=True, retry_on_disconnect=False)
        else:
            await native("Input.control", name="Wait", retry_on_disconnect=False)
        opening_deadline = min(deadline, time.monotonic() + 2)
        while True:
            menu = await state()
            if menu["messageBox"] or menu["sleeping"]:
                return {"ok": False, "reason": "wait-blocked",
                        "hint": "a message box is open (e.g. 'you cannot wait here') or you are asleep: popup_dismiss"}
            if menu["open"]:
                opened_by = attempt
                break
            if time.monotonic() >= opening_deadline:
                break
            await asyncio.sleep(0.1)
        if opened_by:
            break
    if not opened_by:
        return {"ok": False, "reason": "wait-menu-did-not-open", "tried": attempts,
                "hint": "the game refused to open the Wait menu (enemies near, in the air, in a scene or dialogue, "
                        "or not in play): check snapshot / player_state; wait_game_time method=accelerate runs the "
                        "clock instead (NPCs then follow their schedules less like a real wait)"}

    await asyncio.sleep(0.3)  # The newly opened vanilla menu has an input debounce.
    await native("Sleep.confirm", hours=hours, sleeping=False, loadEpoch=epoch, retry_on_disconnect=False)
    while True:
        menu = await state()
        if not menu["open"] or menu["messageBox"] or time.monotonic() >= deadline:
            clock = await native("Game.time", retry_on_disconnect=False)
            elapsed = round((clock["daysPassed"] - before["daysPassed"]) * 24, 4)
            ok = not menu["open"] and elapsed >= hours - 0.05
            return {"ok": ok, "reason": None if ok else "wait-not-completed", "hours": hours,
                    "advancedHours": elapsed, "time": clock, "openedBy": opened_by}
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


async def close_map(native):
    """Leave the MapMenu closed after a failed fast travel (an open map blocks nav and input). Returns whether it was
    open and is now closed."""
    with suppress(GameError, TimeoutError):
        if (await native("UI.isMenuOpen", name="MapMenu")).get("open"):
            await native("UI.closeMenu", name="MapMenu", wait=True)
            return True
    return False


async def travel_on_map(native, manager, name, timeout_s):
    """fast travel through the map; a failure before the trip starts closes the map and says so (`mapClosed`)."""
    result = await _travel_on_map(native, manager, name, timeout_s)
    if not result.get("ok") and result.get("reason") != "fast-travel-arrival-not-observed":
        if await close_map(native):
            result["mapClosed"] = True
        if result.get("reason") == "map-markers-unavailable":
            result["hint"] = (f"the map listed no markers (nothing discovered there, or the map did not load): "
                              f"go_to_location / nav_goto goal={{\"place\": \"{name}\"}} walks instead")
    return result


async def _travel_on_map(native, manager, name, timeout_s):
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


def marker_ref(target):
    """The reference the compass points at now (the way to the target, else the target itself)."""
    return (target or {}).get("tracking") or (target or {}).get("target")


def pick_marker_target(targets, quest=""):
    """The target walk_to_marker follows: a named quest's tracked target first; with no name the tracked [VN] story
    objective (round J: the first tracked marker was Farkas's, not the story's), else the first tracked, else the first
    target. Returns (chosen, others): the other tracked targets, so the caller can name what it did not follow. Pure."""
    targets = list(targets or [])
    tracked = [t for t in targets if t.get("tracked")] or targets
    story = [t for t in tracked if re.search(r"\[\s*vn\s*\]", str(t.get("text") or ""), re.IGNORECASE)]
    chosen = (story or tracked or [None])[0] if not quest else (tracked or [None])[0]
    others = [{"quest": t.get("quest"), "text": t.get("text")} for t in tracked if t is not chosen]
    return chosen, others


async def walk_to_marker(native, manager, quest, timeout_s):
    """flows.walk_to_goal for the tracked quest marker, with the checks that keep a walk from going through a
    cliff: other-cell targets go through doors, unreachable targets are refused, a fall is undone."""
    started = time.monotonic()
    start = await native("Player.state")
    hops = []
    chosen = None
    for _ in range(3):
        try:
            targets = (await native("Quest.targets", quest=quest or None, limit=20)).get("targets", [])
        except GameError:
            targets = []
        chosen, others = pick_marker_target(targets, quest)
        ref = marker_ref(chosen)
        if not ref or ref.get("sameSpace") is not False:
            break
        # The marker is in another cell: walk in (or out) through a door that leads there.
        cell = {"name": ref.get("cell")}
        door, scanned = await flows.door_to_cell(native, cell)
        if not door:
            return {"ok": False, "reason": "marker-in-another-cell", "marker": ref, "quest": chosen.get("quest"),
                    "objective": chosen.get("text"), "doorsHere": scanned[:8],
                    "hint": (f"the marker is in {ref.get('cell')!r}, not in this cell, and no door near you leads there. "
                             "Go through a door toward it first (nav_nearby kind=door; travel_to_ref <door>), or "
                             "talk_to / travel_to_npc if the marker is an NPC, then call walk_to_quest_marker again.")}
        leg = await flows.walk_to_goal(native, manager, {"refID": door, "radius": 90}, min(60, timeout_s), activate=True)
        hops.append({"door": door, "ok": leg["ok"], "reason": leg.get("reason")})
        if not leg["ok"]:
            return {"ok": False, "reason": "door-not-reached", "hops": hops, "navigation": leg.get("navigation"),
                    "hint": "the door walk failed; nav_status / screenshot show what blocks the way"}
        await asyncio.sleep(1.0)
        start = await native("Player.state")
    ref = marker_ref(chosen)
    if ref and ref.get("sameSpace") and ref.get("refID") and (ref.get("distance") or 0) < 6000:
        with suppress(GameError):
            plan = await native("Nav.plan", refID=ref["refID"])
            if not plan.get("found") or (not plan.get("complete") and not plan.get("goalOnMesh")):
                return {"ok": False, "reason": "no-navmesh-path", "marker": ref, "plan": {
                    k: plan.get(k) for k in ("found", "complete", "goalOnMesh", "note")}, "hops": hops,
                    "hint": ("the marker is not reachable over the navmesh from here (a cliff, water or a closed "
                             "area), so walking would wander off. Reach it another way: a door or road, "
                             "travel_to_npc mode=teleport for an NPC, or travel_to_ref a nearer reference.")}
    floor = min(start["pos"][2], (ref or {}).get("pos", [0, 0, start["pos"][2]])[2]) - 1200
    guard = {"fell": False}

    async def watch_fall():
        while True:
            await asyncio.sleep(1.0)
            with suppress(GameError):
                me = await native("Player.state", retry_on_disconnect=False)
                if me.get("pos") and me["pos"][2] < floor:
                    guard["fell"] = True
                    await flows.clear_nav(native)
                    return

    watcher = asyncio.create_task(watch_fall())
    try:
        # the quest actually chosen, never "" (which would take whichever quest is tracked first)
        result = await flows.walk_to_goal(native, manager, {"questTarget": (chosen or {}).get("quest") or quest,
                                                            "trackedOnly": True},
                                          max(1, timeout_s - (time.monotonic() - started)), route=None)
    finally:
        watcher.cancel()
        with suppress(asyncio.CancelledError):
            await watcher
    if guard["fell"]:
        back = start["pos"]
        with suppress(GameError):
            await native("Player.teleport", x=back[0], y=back[1], z=back[2] + 20)
        result.update(ok=False, reason="fell-off-terrain", returnedTo=back,
                      hint="the walk left the terrain and the player was put back; reach the marker through a door "
                           "or road (nav_nearby kind=door, travel_to_ref), not this tool")
    if hops:
        result["hops"] = hops
    if chosen:
        result["followed"] = {"quest": chosen.get("quest"), "text": chosen.get("text")}
        if others:
            result["otherTracked"] = others
    return result


AUTO_SETTLE_S = 4.0
OVERLAY_NOT_YET = {"overlay-closed", "overlay-has-no-cursor", "overlay-unavailable"}
# Open menus that never cover the OStim VN panel: MagelightFocus is up for the whole story (Magelight UI).
NON_BLOCKING_MENUS = frozenset({"magelightfocus"})


async def menu_blocks_overlay(native):
    """True when a game menu that really covers the VN panel is open. VN.overlay answers game-menu-open while a
    non-blocking menu (MagelightFocus) is listed; those are ignored here. If the list cannot be read, it blocks."""
    try:
        menus = await native("UI.listMenus")
    except GameError:
        return True
    names = [str(m.get("name", "")) for m in menus if isinstance(m, dict) and m.get("open")]
    return any(name.casefold() not in NON_BLOCKING_MENUS for name in names)


async def overlay_forward(native):
    """VN.overlay forward; a game-menu-open refusal caused only by a non-blocking menu is retried (a second call
    goes on), so only a menu that really covers the panel is reported as game-menu-open."""
    for attempt in range(3):
        result = await native("VN.overlay", action="forward", retry_on_disconnect=False)
        if result.get("reason") != "game-menu-open" or await menu_blocks_overlay(native):
            return result
        await asyncio.sleep(0.3)
    return result


async def overlay_call(native, wait_s, **params):
    """VN.overlay, retried while the panel is not up or has no cursor yet. A pick that went through (ok) is
    never repeated; the final reply carries waitedS and a hint naming the blocker."""
    wait_s = max(0.0, min(float(wait_s), 60.0))  # hard cap: a panel that is not coming is never waited for longer
    began = time.monotonic()
    while True:
        result = await native("VN.overlay", retry_on_disconnect=False, **params)
        if result.get("reason") == "game-menu-open" and not await menu_blocks_overlay(native):
            result = {**result, "reason": "overlay-has-no-cursor"}  # only MagelightFocus: not a blocker, retry
        waited = time.monotonic() - began
        pending = (result.get("reason") in OVERLAY_NOT_YET or
                   (params.get("action") == "read" and result.get("open") is False))
        if not pending or waited >= wait_s:
            if waited >= 1:
                result["waitedS"] = round(waited, 1)
            if pending:
                result["hint"] = ("the OStim VN panel is not up: the story has not started, or it ended. "
                                  "ostim_wait action=start waits for it; ostim_end_thread clears a stuck scene")
                with suppress(Exception):
                    from .story_pending import story_pending
                    info = await story_pending(native)
                    result["storyPending"] = {k: info[k] for k in ("pending", "gameHour", "objectives", "summary")}
                    result["hint"] += ". " + info["summary"]
            elif result.get("reason") == "game-menu-open":
                result["hint"] = "a game menu or message box is open over the panel: close it (snapshot lists it)"
            return result
        await asyncio.sleep(0.5)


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
        off is logged in the transcript, so a report can show which steps used developer tools. A server started with
        SKYRIM_USE_NAIVE=1 enforces it from launch: on=false is refused there (`locked` in the reply)."""
        if on is False and mode.locked:
            raise GameError("naive mode was enforced at launch (SKYRIM_USE_NAIVE=1) and cannot be turned off; "
                            "restart the server without it for developer tools")
        if on is not None and on != mode.enabled:
            mode.enabled = bool(on)
            await mode.evidence(native, "naive-mode", {"enabled": mode.enabled})
            if mode.enabled:
                mode.start_monitor(native, manager)
            elif not mode.guard:
                await mode.stop_monitor()
        return output({"enabled": mode.enabled, "locked": mode.locked, "transcript": str(mode.transcript)})

    @mcp.tool()
    async def journal_read(settle_ms: int = 0, wait_change: bool = False, max_wait_ms: int = 6000,
                           auto_settle: bool = True) -> str:
        """Read active journal entries, descriptions, visible objectives, and tracked map and compass markers.
        Right after a booking topic the journal still shows the OLD ask for about 2 s: settle_ms waits that long
        before reading (0-10000); wait_change=true reads once, then re-reads every 0.4 s until the journal
        differs from that first read or max_wait_ms (default 6000) runs out. The reply then carries `changed`
        and `waitedMs` next to the journal.
        auto_settle (default true): the journal lags 2-5 s behind a stage set, a topic pick or a story end. When
        one of those happened less than 4 s ago (the tools note it) and neither settle_ms nor wait_change was
        asked for, the read waits like wait_change until the journal differs or 4 s have passed since that change;
        the reply has `autoSettled`. auto_settle=false reads at once."""
        if not 0 <= settle_ms <= 10000 or not 0 <= max_wait_ms <= 30000:
            raise GameError("settle_ms is 0-10000, max_wait_ms 0-30000")
        dirty = getattr(manager, "journal_dirty_at", None)
        auto = False
        if auto_settle and not settle_ms and not wait_change and isinstance(dirty, (int, float)):
            left_ms = int((AUTO_SETTLE_S - (time.monotonic() - dirty)) * 1000)
            if left_ms > 0:
                wait_change, max_wait_ms, auto = True, left_ms, True
        if settle_ms:
            await asyncio.sleep(settle_ms / 1000)
        first = await native("Journal.read")
        if not wait_change:
            return output({**first, "settledMs": settle_ms} if settle_ms and isinstance(first, dict) else first)
        began = time.monotonic()
        current = first
        while current == first and (time.monotonic() - began) * 1000 < max_wait_ms:
            await asyncio.sleep(0.4)
            current = await native("Journal.read")
        extra = {"changed": current != first, "waitedMs": round((time.monotonic() - began) * 1000)}
        if auto:
            extra["autoSettled"] = True
        if settle_ms:
            extra["settledMs"] = settle_ms
        return output({**current, **extra} if isinstance(current, dict) else current)

    @mcp.tool()
    async def walk_to_quest_marker(quest: str = "", timeout_s: float = 120) -> str:
        """Walk to a tracked compass marker. Use the Journal title, or omit it to follow the first tracked marker.
        Stops for dialogue, combat or a menu so you can decide what to do next. Checks the target first: a
        marker in another cell is reached through the load door that leads there (taken automatically when one
        is near), and a target with no navmesh path is refused with the reason instead of walked at. A walk that
        leaves the terrain (a fall) is stopped and the player put back where the walk began."""
        if not 1 <= timeout_s <= 180:
            raise GameError("timeout_s must be 1 to 180")
        return output(await walk_to_marker(native, manager, quest, timeout_s))

    @mcp.tool()
    async def wait_hours(hours: int, timeout_s: float = 90) -> str:
        """Wait 1 to 24 hours using Skyrim's Wait control and slider. Returns game time and new HUD notices."""
        async with mode.action:
            return output(await rest_evidence(native, lambda: use_wait_menu(native, manager, hours, timeout_s)))

    @mcp.tool()
    async def vn_read(wait_s: float = 4) -> str:
        """Read the OStim VN overlay's current visible speaker, line, choice text and whether the beat ends the story.
        Waits up to wait_s seconds for the panel to open (the first seconds of a story it is not there yet)."""
        return output(await overlay_call(native, wait_s, action="read"))

    @mcp.tool()
    async def vn_pick(text: str | None = None, ordinal: int | None = None, index: int | None = None,
                      wait_s: float = 6) -> str:
        """Pick a visible OStim VN choice by exact text, or by position: index is the 1-based number of the choice
        as vn_read lists them (index=2 is the second button), no text needed. For identical labels pass text and
        their one-based ordinal. Waits up to wait_s seconds for the panel to take the click (overlay not open
        yet, or no cursor yet); the reply names what still blocks it."""
        if (text is None) == (index is None):
            raise GameError("pass either text or index (1-based position in vn_read's choices)")
        async with mode.action:
            if index is not None:
                shown = await overlay_call(native, wait_s, action="read")
                if shown.get("open") is False or shown.get("reason") in OVERLAY_NOT_YET:
                    return output({**shown, "ok": False})
                choices = [c.get("text") if isinstance(c, dict) else c for c in shown.get("choices") or []]
                if not 1 <= index <= len(choices):
                    return output({"ok": False, "reason": "no-such-choice", "index": index, "choices": choices,
                                   "hint": "index is 1-based; vn_read shows the choices on screen now"
                                   if choices else "no choices are shown: vn_forward until they appear"})
                text = choices[index - 1]
                ordinal = choices[:index].count(text) if choices.count(text) > 1 else ordinal
            result = await overlay_call(native, wait_s, action="pick", text=text, ordinal=ordinal)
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
            except GameError:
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

