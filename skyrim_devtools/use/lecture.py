"""cast_when_subtitle and attend_lecture: cast a spell the moment a subtitle appears, and the College lecture on top.

Vanilla MG01 ("First Lessons") ends its lecture with Tolfdir saying
"Now, cast the ward spell", then waits for the player to hold a ward at him until "Excellent work!". A tester that
polls with separate calls misses the window (the spell must be up while he looks), drains magicka with short
tries and loses minutes. These tools fold the whole sequence into one call: stand at the spot, equip, face,
fill magicka, focus the window, wait for the subtitle, press and hold the cast button, release when a second
subtitle or a quest stage says it worked.
"""

import asyncio
import json
import time
from contextlib import suppress

from . import flows
from .manager import GameError, input_ready
from .playtest import blocking_menus, ref_id as hex_ref
from .spellcast import ensure_foreground

HAND_CONTROL = {"right": "Right Attack/Block", "left": "Left Attack/Block"}
LECTURE_SPOT = "000F9363"      # the marker in the Hall of the Elements where the students stand
TOLFDIR = "0001C1A1"
DEFAULT_SUBTITLE = "cast the ward"
DEFAULT_RELEASE = "excellent"


def dumps(value):
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def matches(entry, wanted):
    """A subtitle entry whose text holds `wanted` (case-insensitive)."""
    return entry.get("type") == "subtitle" and wanted.casefold() in str(entry.get("text") or "").casefold()


async def magicka(native):
    with suppress(GameError):
        state = await native("Combat.state", limit=1)
        return ((state.get("player") or {}).get("magicka") or {}).get("cur")
    return None


async def quest_stage(native, quest):
    if not quest:
        return None
    with suppress(GameError):
        return (await native("Quest.get", editorID=quest)).get("stage")
    return None


async def watch_hud(native, manager, cursor, wanted, timeout_s, stage_check=None):
    """Wait for a subtitle containing `wanted` after `cursor` (or stage_check() turning true). Returns the entry,
    {"stage": ...} for a stage, or None on timeout."""
    deadline = time.monotonic() + timeout_s
    seq = cursor["seq"]
    while time.monotonic() < deadline:
        state = await native("UI.hudHistory", since=seq, limit=64)
        for entry in state.get("entries", []):
            if matches(entry, wanted):
                return entry
        seq = state.get("cursor", seq)
        if stage_check:
            stage = await stage_check()
            if stage:
                return {"stage": stage}
        await asyncio.sleep(0.12)
    return None


async def cast_when_subtitle_impl(native, manager, spell, text, hand, hold_s, release_text, release_quest,
                                  release_stage, stand_at, face, timeout_s, full_magicka):
    if hand not in HAND_CONTROL:
        raise GameError("hand is right or left")
    snapshot = await manager.call("Events.snapshot")
    menus = blocking_menus(snapshot)
    if not input_ready(snapshot) or menus:
        raise GameError(f"needs a playable world with no menu open (open: {', '.join(menus) or 'loading'}); close it "
                        "(dialogue_close / close_menu / popup_dismiss) and retry")
    result = {"ok": False, "spell": spell, "waitFor": text, "steps": []}
    if stand_at:
        spot = hex_ref(stand_at)
        leg = await flows.walk_to_goal(native, manager, {"refID": spot, "radius": 120}, 45)
        if not leg["ok"]:
            await native("Player.teleport", refID=spot)
            await flows.wait_near(native, manager, spot, 20, radius=400)
            leg = {"ok": True, "via": "teleport", "walkFailed": leg.get("reason")}
        result["steps"].append({"standAt": spot, **{k: leg.get(k) for k in ("ok", "via", "walkFailed")}})
    if face:
        await native("Combat.face", refID=hex_ref(face))
        result["steps"].append({"face": hex_ref(face)})
    equipped = await native("Combat.equip", hand=hand, name=spell)
    result["equipped"] = equipped.get("equipped")
    if full_magicka:
        await native("Console.execute", command="player.restoreav magicka 9999", target="none")
    result["magickaBefore"] = await magicka(native)
    window = await ensure_foreground(manager, focus=True)
    if not window["foreground"] and not window["headless"]:
        raise GameError("Skyrim is not in the foreground, so the cast button would do nothing. Call game_focus "
                        "and retry.")
    await native("Combat.draw", on=True)
    mark = await native("UI.hudHistory", mark=True)
    cursor = {"seq": mark["cursor"]}
    seen = await watch_hud(native, manager, cursor, text, timeout_s)
    if not seen:
        result.update(reason="subtitle-not-seen", hint=(
            f"no subtitle containing {text!r} appeared within {timeout_s:.0f} s. hud_text shows what was said; the "
            "scene may not have started (be in the room, dialogue closed) or already passed this line"))
        return result
    result["subtitle"] = {k: seen.get(k) for k in ("speaker", "text")}
    # Pressed at once: the window after the line is short. Hold the button, release on the success line / stage.
    control = HAND_CONTROL[hand]
    release_after = float(hold_s)
    started = time.monotonic()
    after_mark = await native("UI.hudHistory", mark=True)
    done_cursor = {"seq": after_mark["cursor"]}
    await native("Input.control", name=control, phase="down", retry_on_disconnect=False)
    try:
        async def stage_ok():
            stage = await quest_stage(native, release_quest)
            return stage if (stage is not None and release_stage is not None and stage >= release_stage) else None
        ended = await watch_hud(native, manager, done_cursor, release_text, release_after,
                                stage_check=stage_ok if release_quest else None)
    finally:
        with suppress(GameError):
            await native("Input.control", name=control, phase="up", retry_on_disconnect=False)
        with suppress(GameError):
            await native("Input.releaseAll")
    result["heldS"] = round(time.monotonic() - started, 1)
    result["releasedBy"] = ended and (ended.get("text") or f"stage {ended.get('stage')}") or f"hold_s ({hold_s} s)"
    result["magickaAfter"] = await magicka(native)
    if release_quest:
        result["questStage"] = await quest_stage(native, release_quest)
    result["ok"] = bool(ended)
    if not ended:
        result["hint"] = (f"the button was held {hold_s} s and no {release_text!r} line or stage followed: check the "
                          "spell reached the target (face it, stand close), magicka, and hud_text for the reply")
    return result


def register(mcp, native, manager, mode):
    @mcp.tool()
    async def cast_when_subtitle(spell: str, text: str, hand: str = "right", hold_s: float = 20,
                                 release_text: str = DEFAULT_RELEASE, release_quest: str | None = None,
                                 release_stage: int | None = None, stand_at: str | None = None,
                                 face: str | None = None, timeout_s: float = 120, full_magicka: bool = True) -> str:
        """Wait for a subtitle containing `text`, then cast `spell` at once and hold the button until a
        subtitle containing `release_text` shows, quest `release_quest` reaches `release_stage` or hold_s (up to
        120) runs out. For scripted checks that need the spell up in a short window (a lecture's "cast the ward").
        Beforehand it can walk to a marker (stand_at, hex ref; teleports when the walk fails), face a reference
        (face), equip the spell in `hand`, fill magicka (full_magicka) and focus the window. One call replaces
        equip + turn + a timed cast. Reply: ok, the subtitle seen, heldS, releasedBy, magicka and quest stage."""
        if not 1 <= timeout_s <= 900 or not 0.2 <= hold_s <= 120:
            raise GameError("timeout_s is 1-900 and hold_s 0.2-120")
        async with mode.action:
            return dumps(await cast_when_subtitle_impl(native, manager, spell, text, hand, hold_s, release_text,
                                                       release_quest, release_stage, stand_at, face, timeout_s,
                                                       full_magicka))

    @mcp.tool()
    async def attend_lecture(spell: str = "Lesser Ward", timeout_s: float = 420, topics: list[str] | None = None,
                             stand_at: str = LECTURE_SPOT, face: str = TOLFDIR, hold_s: float = 40) -> str:
        """The vanilla College lecture of MG01 (First Lessons) in one call: finishes any open Tolfdir conversation
        (picks `topics` in order, else the first topic until it closes), stands at the lecture marker, equips
        `spell` in the left hand, faces Tolfdir, fills magicka, then casts right after "cast the ward spell" and
        holds until "Excellent" or MG01 stage 200. Start it in the Hall of the Elements with the lecture running
        (entering the hall starts it). Reply as cast_when_subtitle plus the MG01 stage before and after."""
        if not 10 <= timeout_s <= 900:
            raise GameError("timeout_s is 10-900")
        async with mode.action:
            before = await quest_stage(native, "MG01")
            if before is not None and before >= 200:
                return dumps({"ok": True, "reason": "already-done", "MG01": before})
            opening = []
            for _ in range(8):
                state = await native("Dialogue.state")
                if not state.get("open"):
                    break
                if state.get("topics"):
                    wanted = topics[len(opening)] if topics and len(opening) < len(topics) else None
                    picked = await native("Dialogue.select", **({"text": wanted} if wanted else {"index": 0}))
                    opening.append(picked.get("text"))
                    await flows.reply_after_select(native, picked, True)
                else:
                    await native("Dialogue.waitIdle", skip=True, since=state.get("cursor"))
            with suppress(GameError):
                await native("Dialogue.close")
            result = await cast_when_subtitle_impl(
                native, manager, spell, DEFAULT_SUBTITLE, "left", hold_s, DEFAULT_RELEASE, "MG01", 200, stand_at, face,
                timeout_s, True)
            result.update(MG01Before=before, conversation=opening)
            return dumps(result)
