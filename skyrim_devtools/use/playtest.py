"""Small playtest helpers shared by the console, dialogue and OStim tools."""

import asyncio
import re
import time
from contextlib import suppress

from .manager import GameError, input_ready


REF_ID = re.compile(r"(?:0[xX])?[0-9A-Fa-f]{1,8}")
TRAVEL = re.compile(r"^\s*(?:coc|centeroncell|(?:\w+\.)?moveto)\s", re.IGNORECASE)
CONDITION_LINE = re.compile(
    r"^(?:(?:Get|Is|Has|Can|Should|Would)\w+(?:: \w+| is)?|Perk Rank|(?:.* )?HasSpell|Has Magic Effect)"
    r"\s*>>\s*-?\d+(?:\.\d+)?$"
)


def ref_id(value):
    return f"{int(value, 16):08X}" if value and REF_ID.fullmatch(value) else None


def console_output(command, lines, raw=False):
    if raw or not TRAVEL.match(command):
        return lines, 0
    kept = [line for line in lines if not CONDITION_LINE.fullmatch(line.strip())]
    return kept, len(lines) - len(kept)


async def sweep_message_boxes(native, limit):
    if not 1 <= limit <= 20:
        raise GameError("limit must be between 1 and 20")
    dismissed = []
    box = await native("UI.messageBox")
    while box.get("open") and len(dismissed) < limit:
        prompt = box["text"]
        buttons = box["buttons"]
        here = next((button for button in buttons if button["text"].strip().casefold() == "here"), None)
        if prompt.strip().rstrip("?").casefold() == "where should the story begin" and here:
            button = here
        elif box.get("cancellable"):
            button = next((item for item in buttons if item["index"] == box.get("cancelIndex")), None)
        elif len(buttons) == 1 and buttons[0]["text"].strip().casefold() in {"ok", "continue", "close", "dismiss"}:
            button = buttons[0]
        else:
            button = None
        if not button or button["text"].strip().casefold() == "confirm":
            return {"ok": False, "reason": "no-known-dismissal", "dismissed": dismissed, "blocked": box}

        try:
            selected = await native("UI.messageBoxSelect", text=button["text"], messageText=prompt,
                                    retry_on_disconnect=False)
        except GameError as error:
            return {"ok": False, "reason": "dismissal-failed", "error": str(error),
                    "dismissed": dismissed, "blocked": box}
        dismissed.append({"text": prompt, "button": selected["text"]})
        old_box = box
        consecutive_closed = 0
        deadline = time.monotonic() + 2
        while True:
            box = await native("UI.messageBox")
            consecutive_closed = 0 if box.get("open") else consecutive_closed + 1
            if (box.get("open") and box != old_box) or consecutive_closed == 2:
                break
            if time.monotonic() >= deadline:
                return {"ok": False, "reason": "popup-did-not-change", "dismissed": dismissed, "blocked": box}
            await asyncio.sleep(0.1)
    return {"ok": not box.get("open"), "dismissed": dismissed,
            **({"reason": "limit", "blocked": box} if box.get("open") else {})}


def hour_reached(before, current, duration):
    """A second stop test from the hour itself, for waits under 20 h: GameDaysPassed can lag the hour, and a
    loop that trusts it alone ran 16 h past a 3 h target."""
    if duration >= 20:
        return False
    progress = (current["hour"] - before["hour"]) % 24
    return duration - 0.01 <= progress <= duration + 2


def blocking_menus(snapshot):
    """Open menus that stop game time (vanilla menus that pause or take input); other mods' HUD menus do not."""
    from .saves import CLOSABLE_MENUS
    return [m["name"] for m in snapshot.get("menus", [])
            if m.get("name") in CLOSABLE_MENUS or m.get("name") == "MessageBoxMenu"]


def game_clock(native, manager):
    lock = asyncio.Lock()

    async def wait_game_time(hours=None, until_hour=None, timescale=1000, timeout_s=120):
        if (hours is None) == (until_hour is None):
            raise GameError("supply exactly one of hours or until_hour (optional timescale and timeout_s)")
        if hours is not None and not 0 < hours <= 168:
            raise GameError("hours must be greater than 0 and at most 168")
        if until_hour is not None and not 0 <= until_hour < 24:
            raise GameError("until_hour must be at least 0 and less than 24")
        if not 0 < timescale <= 10000 or not 0 < timeout_s <= 300:
            raise GameError("timescale must be in (0, 10000] and timeout_s in (0, 300]")

        async with lock:
            session = manager.session_id
            snapshot = await native("Events.snapshot")
            if not input_ready(snapshot) or blocking_menus(snapshot):
                raise GameError("wait_game_time needs a playable world with no menu open; time does not pass in "
                                f"menus (open: {', '.join(blocking_menus(snapshot)) or 'loading'}). Close them "
                                "(dialogue_close, close_menu, popup_dismiss) and retry.")
            epoch = snapshot.get("loadEpoch")
            before = await native("Game.time")
            duration = hours if hours is not None else (until_hour - before["hour"]) % 24
            if duration == 0:
                return {"ok": True, "advancedHours": 0, "time": before, "timescaleRestored": True}
            target = before["daysPassed"] + duration / 24
            original = before["timescale"]
            accelerated = max(original, timescale)
            current = before
            changed = accelerated != original
            reason = "timeout"
            restored = not changed
            restore_error = None
            try:
                if changed:
                    await native("Game.setTimescale", value=accelerated, retry_on_disconnect=False)
                deadline = time.monotonic() + timeout_s
                while True:
                    if (manager.session_id != session or
                            (await native("Events.snapshot")).get("loadEpoch") != epoch):
                        reason = "world-changed"
                        break
                    sample = await native("Game.time")
                    if sample["daysPassed"] < current["daysPassed"]:
                        reason = "clock-moved-backwards"
                        break
                    current = sample
                    if current["daysPassed"] >= target or hour_reached(before, current, duration):
                        reason = None
                        break
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    game_seconds_left = (target - current["daysPassed"]) * 86400
                    await asyncio.sleep(min(remaining, max(0.05, min(0.5, game_seconds_left / accelerated))))
            finally:
                if changed and manager.session_id == session:
                    try:
                        if (await native("Events.snapshot")).get("loadEpoch") == epoch:
                            final = await native("Game.setTimescale", value=original)
                            restored = final["timescale"] == original
                            if restored:
                                if final["daysPassed"] < current["daysPassed"]:
                                    reason = "clock-moved-backwards"
                                current = final
                    except GameError as error:
                        restore_error = str(error)
                        manager.note_warning("timescaleRestore", f"Could not restore TimeScale to {original}: {error}")
            return {"ok": reason is None and restored, "reason": reason or (None if restored else "restore-failed"),
                    "advancedHours": round((current["daysPassed"] - before["daysPassed"]) * 24, 4),
                    "time": current, "timescaleRestored": restored,
                    **({"restoreError": restore_error} if restore_error else {})}

    return wait_game_time


def choose_cast(roles, candidates, overrides, radius=2000):
    """Resolve named roles by identity and reject ambiguous or busy references."""
    selected = {}
    problems = []
    for role in roles:
        character = role["characterId"]
        if character and character.casefold() == "player":
            continue
        if not character:
            if not role["optional"]:
                problems.append({**role, "reason": "unnamed-role"})
            continue
        options = candidates.get(character, [])
        nearby = [actor for actor in options if actor["loaded"] and
                  actor["distance"] is not None and actor["distance"] <= radius]
        if character.casefold() in overrides:
            options = [actor for actor in options if actor["refID"] == overrides[character.casefold()]]
        elif nearby:
            options = nearby
        if len(options) == 1 and not options[0]["busy"]:
            selected[character] = options[0]["refID"]
        elif not role["optional"] or character.casefold() in overrides:
            reason = "ambiguous" if len(options) > 1 else "busy" if options else "missing"
            problems.append({**role, "reason": reason, "candidates": sorted(actor["refID"] for actor in options)})
    return selected, problems


def bed_sleep(native, manager):
    lock = asyncio.Lock()

    async def sleep(hours, ref=None, timeout_s=90, cell=None):
        from .flows import walk_to_goal

        if not 1 <= hours <= 24 or not 5 <= timeout_s <= 300:
            raise GameError("hours must be 1 to 24 and timeout_s 5 to 300")
        ref_id_value = ref_id(ref)
        if ref is not None and not ref_id_value:
            raise GameError("ref must be a placed bed's hex reference ID")
        if cell is not None and not re.fullmatch(r"[A-Za-z0-9_]{1,128}", cell):
            raise GameError("cell must be a cell editor ID")

        async with lock:
            session = manager.session_id
            snapshot = await native("Events.snapshot")
            if not input_ready(snapshot):
                raise GameError("sleep_in_bed needs a playable world")
            epoch = snapshot["loadEpoch"]
            deadline = time.monotonic() + timeout_s
            options = {"loadEpoch": epoch, "retry_on_disconnect": False}
            if cell:
                travel = await walk_to_goal(native, manager, {"cell": cell},
                                            min(180, deadline - time.monotonic()), load_epoch=epoch)
                if not travel["ok"]:
                    return {"ok": False, "reason": "bed-cell-not-reached", "travel": travel, "candidates": []}
            try:
                beds = (await native("Sleep.beds", refID=ref_id_value, **options))["beds"]
            except GameError as error:
                if error.rpc_code != -32010 or ref_id_value is None:
                    raise
                return {"ok": False, "reason": "bed-ref-unavailable", "refID": ref_id_value,
                        "cell": cell, "candidates": []}
            beds.sort(key=lambda bed: (not bed["usable"],
                                      bed["distance"] if bed.get("distance") is not None else float("inf")))
            candidates = [{key: bed.get(key) for key in ("refID", "name", "distance", "cell", "usable", "reason")}
                          for bed in beds]
            attempts = []

            def failure(reason, **details):
                return {"ok": False, "reason": reason, "attempts": attempts, "candidates": candidates, **details}

            async def get_sleep_state():
                state = await native("Sleep.state", retry_on_disconnect=False)
                if state["loadEpoch"] != epoch or manager.session_id != session:
                    raise GameError("The world changed during sleep_in_bed")
                return state

            for bed in beds:
                if time.monotonic() >= deadline:
                    return failure("approach-timeout")
                target = bed["refID"]
                attempt = {"refID": target, "name": bed.get("name")}
                attempts.append(attempt)
                if not bed["usable"]:
                    attempt["reason"] = bed["reason"]
                    continue
                distance = bed.get("distance")
                if distance is None or distance > 90:
                    trip = await walk_to_goal(native, manager, {"refID": target, "radius": 90},
                                              min(12 if ref is None else 180, deadline - time.monotonic()),
                                              load_epoch=epoch)
                    if not trip["ok"]:
                        attempt["reason"] = trip["reason"]
                        if attempt["reason"].startswith("Interrupted by ") or attempt["reason"] == "The player died":
                            return failure("approach-interrupted")
                        continue

                if time.monotonic() >= deadline:
                    return failure("approach-timeout")
                activated = await native("Sleep.activate", refID=target, **options)
                if activated.get("reason"):
                    attempt["reason"] = activated["reason"]
                    continue

                opening_deadline = min(deadline, time.monotonic() + 2)
                while True:
                    menu = await get_sleep_state()
                    if menu["messageBox"] or menu["open"] or time.monotonic() >= opening_deadline:
                        break
                    await asyncio.sleep(0.1)
                if menu["messageBox"] or (menu["open"] and not menu["sleeping"]):
                    return failure("sleep-menu-blocked")
                if not menu["open"]:
                    attempt["reason"] = "sleep-menu-did-not-open"
                    continue

                if time.monotonic() >= deadline:
                    return failure("sleep-menu-timeout")
                await asyncio.sleep(0.3)  # Respect the vanilla menu input debounce.
                before = await native("Game.time", retry_on_disconnect=False)
                confirmed = await native("Sleep.confirm", hours=hours, **options)
                while True:
                    state = await get_sleep_state()
                    if not state["open"] and state["wakeSerial"] > confirmed["wakeSerial"]:
                        wake = await native("Game.time", retry_on_disconnect=False)
                        return {"ok": not state["interrupted"], "refID": target, "hours": hours,
                                "reason": "sleep-interrupted" if state["interrupted"] else None,
                                "wakeTime": wake, "advancedHours": round((wake["daysPassed"] - before["daysPassed"]) * 24, 4),
                                "attempts": attempts}
                    if time.monotonic() >= deadline:
                        return failure("wake-not-observed", refID=target)
                    await asyncio.sleep(0.15)

            return failure("no-usable-bed")

    return sleep
