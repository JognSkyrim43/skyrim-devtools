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
import math
import re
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


DEBATE_SCENE = "debate|argu|bicker|quarrel"
# The lecture's own scene (Tolfdir teaching) is the step attend_lecture performs, never something to wait for: it
# runs until the player casts the ward, so waiting for "any" scene used to burn the whole wait and then fail.
LECTURE_SCENE = "lectur|lesson|class|teach|ward"


# Runtime scenes carry no editor ID (sceneInfo.editorID is null), so MG01's scenes are known by form ID
# (Skyrim.esm, read with housecarl): classroom = Tolfdir's lecture, ward = "cast the ward spell", post = after it.
MG01_SCENES = {"000206C5": "MG01ClassroomScene", "0009152B": "MG01WardScene", "000E0C65": "MG01WardGetInPlace",
               "0009152F": "MG01WardPostScene", "0002002F": "MG01TourScene"}
LECTURE_FORMS = ("000206C5", "0009152B", "000E0C65", "0009152F")
WARD_SCENE = "0009152B"
LESSER_WARD = "00013018"          # WardLesser (right hand); the console add for a Tolfdir that will not talk
SPELL_FORMS = {"lesser ward": LESSER_WARD}


def scene_form(info):
    """The scene's 8-hex form ID, upper case ("0009152B"), or ""."""
    raw = str((info or {}).get("formID") or "").upper().replace("0X", "")
    return raw.zfill(8)[-8:] if raw else ""


def scene_name(info):
    """Editor ID, else the known MG01 scene name for its form ID, else the form ID. Pure, for tests."""
    return (info or {}).get("editorID") or MG01_SCENES.get(scene_form(info)[-8:]) or scene_form(info) or None


def is_lecture_info(info):
    """True for the scene that IS the lecture step: editor ID matching LECTURE_SCENE, one of MG01's classroom / ward
    scenes by form ID, or any other scene of quest MG01 while it is the lecture. Pure, for tests."""
    if not info:
        return False
    if re.search(LECTURE_SCENE, str(info.get("editorID") or ""), re.IGNORECASE):
        return True
    if scene_form(info) in LECTURE_FORMS:
        return True
    return str(info.get("questEditorID") or "").casefold() == "mg01" and scene_form(info) != "0002002F"


def blocking_scene(infos, pattern):
    """The first running scene (a Dialogue.ready sceneInfo) whose editor ID matches `pattern`, or any running scene
    when pattern is "any"; None when no such scene runs. Pure, for tests."""
    for info in infos:
        if not info or info.get("playing") is False:
            continue
        name = f"{scene_name(info) or ''} {info.get('questEditorID') or ''} {info.get('formID') or ''}"
        if pattern == "any" or re.search(pattern, name, re.IGNORECASE):
            return info
    return None


async def scene_infos(native, tolfdir):
    """sceneInfo of Tolfdir and the nearest actors (the students): who is held by which scene."""
    refs = [tolfdir]
    with suppress(GameError):
        nearby = await native("World.nearby", radius=2500, types=["actor"], limit=8)
        refs += [r["refID"] for r in nearby.get("refs", []) if r.get("refID") and r["refID"] != tolfdir
                 and not r.get("dead")][:6]
    infos = []
    for ref in refs:
        with suppress(GameError):
            ready = await native("Dialogue.ready", refID=ref)
            if ready.get("scene") and ready.get("scene") != "00000000":
                infos.append({**(ready.get("sceneInfo") or {"formID": ready["scene"]}), "actor": ready.get("name")})
    return infos


async def wait_for_scene_end(native, manager, tolfdir, pattern, max_s, poll_s=3.0):
    """Wait (bounded by max_s) until no scene matching `pattern` holds Tolfdir or the students nearby. Returns
    {waitedS, scenes: [editor IDs seen], ended: bool}; ended is False when max_s ran out first."""
    began = time.monotonic()
    seen = []
    while True:
        infos = await scene_infos(native, tolfdir)
        lecture_now = next((i for i in infos if is_lecture_info(i) and i.get("playing") is not False), None)
        # never wait on the lecture scene itself; once it runs, the lecture step is up and nothing else gates it
        others = [i for i in infos if not is_lecture_info(i)]
        hit = None if lecture_now is not None else blocking_scene(others, pattern)
        if hit is None:
            return {"waitedS": round(time.monotonic() - began, 1), "scenes": seen, "ended": True,
                    "lectureScene": scene_name(lecture_now) if lecture_now else None,
                    "otherScenes": [scene_name(i) for i in infos]}
        name = scene_name(hit)
        if name not in seen:
            seen.append(name)
        if time.monotonic() - began >= max_s:
            return {"waitedS": round(time.monotonic() - began, 1), "scenes": seen, "ended": False}
        await asyncio.sleep(poll_s)


async def wait_for_lecture(native, tolfdir, max_s, poll_s=2.0):
    """Wait (bounded) until one of MG01's lecture scenes holds Tolfdir or the students, or MG01 is done. Returns
    {found, scene, phase, waitedS, stage}; phase is "classroom" (the lecture), "ward" (cast now), "ward-post" or
    "get-in-place"; found False when max_s ran out (not an error: the cue wait still decides)."""
    began = time.monotonic()
    names = {"000206C5": "classroom", "0009152B": "ward", "0009152F": "ward-post", "000E0C65": "get-in-place"}
    while True:
        infos = await scene_infos(native, tolfdir)
        hit = next((i for i in infos if is_lecture_info(i) and i.get("playing") is not False), None)
        stage = await quest_stage(native, "MG01")
        if hit is not None or (stage is not None and stage >= 200):
            return {"found": hit is not None, "scene": scene_name(hit), "phase": names.get(scene_form(hit)) if hit else None,
                    "waitedS": round(time.monotonic() - began, 1), "stage": stage}
        if time.monotonic() - began >= max_s:
            return {"found": False, "scene": None, "phase": None, "waitedS": round(time.monotonic() - began, 1),
                    "stage": stage}
        await asyncio.sleep(poll_s)


WARD_STEP_FORMS = ("0009152B", "000E0C65")   # MG01WardScene (cast now), MG01WardGetInPlace
WARD_CUES = ("would you mind helping", "demonstration", "cast the ward")   # Tolfdir's lines at the ward step
# MG01 sits at stage 50 for the WHOLE lecture (round J: "reached via stage 50" at 0.0 s), so the stage is never evidence.


def is_ward_cue(text):
    """True for a subtitle that is Tolfdir's ward-step line. Pure, for tests."""
    low = str(text or "").casefold()
    return any(cue in low for cue in WARD_CUES)


def at_ward_step(infos, stage=None, cue_seen=False):
    """True when the class is at the ward step: the ward scene (or its get-in-place scene) holds someone, or his ward
    line was said. The MG01 stage is NOT evidence (stage 50 holds through the whole lecture). Pure, for tests."""
    if cue_seen:
        return True
    return any(scene_form(i) in WARD_STEP_FORMS and i.get("playing") is not False for i in infos or [])


async def wait_for_ward_step(native, tolfdir, max_s, poll_s=2.0, tick=None, tick_every=20.0):
    """After the classroom scene (the debate, which runs for minutes) is seen: wait, bounded by max_s, until the actual
    ward step is up (at_ward_step). `tick` (async) runs every tick_every s to keep the player in place. Returns
    {reached, waitedS, stage, via}; reached False when max_s ran out."""
    began = time.monotonic()
    next_tick = began + tick_every
    seq = None
    with suppress(GameError):
        seq = (await native("UI.hudHistory", mark=True))["cursor"]
    cue_seen = False
    while True:
        infos = await scene_infos(native, tolfdir)
        stage = await quest_stage(native, "MG01")
        if seq is not None:
            with suppress(GameError):
                hud = await native("UI.hudHistory", since=seq, limit=64)
                seq = hud.get("cursor", seq)
                cue_seen = cue_seen or any(e.get("type") == "subtitle" and is_ward_cue(e.get("text"))
                                           for e in hud.get("entries", []))
        if at_ward_step(infos, stage, cue_seen):
            via = "ward-scene" if any(scene_form(i) in WARD_STEP_FORMS for i in infos) else "ward-line"
            return {"reached": True, "waitedS": round(time.monotonic() - began, 1), "stage": stage, "via": via}
        if stage is not None and stage >= 200:
            return {"reached": True, "waitedS": round(time.monotonic() - began, 1), "stage": stage, "via": "done"}
        if time.monotonic() - began >= max_s:
            return {"reached": False, "waitedS": round(time.monotonic() - began, 1), "stage": stage, "via": None,
                    "scenes": [scene_name(i) for i in infos]}
        if tick and time.monotonic() >= next_tick:
            next_tick = time.monotonic() + tick_every
            with suppress(GameError):
                await tick()
        await asyncio.sleep(poll_s)


HALL = "Hall of the Elements"


def is_hall(cell):
    """True when a Player.state cell ({name, editorID} or a plain name) is the Hall of the Elements. Pure, for tests."""
    if isinstance(cell, str):
        cell = {"name": cell}
    text = f"{(cell or {}).get('name') or ''} {(cell or {}).get('editorID') or ''}".casefold()
    return HALL.casefold() in text or "hallofelements" in text.replace(" ", "") or "hallofthe elements" in text


async def in_hall(native):
    """(True/False, cell name): whether the player stands in the Hall of the Elements."""
    me = await native("Player.state")
    cell = me.get("cell") or {}
    name = cell if isinstance(cell, str) else cell.get("name") or cell.get("editorID")
    return is_hall(cell), name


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


async def watch_hud(native, manager, cursor, wanted, timeout_s, stage_check=None, tick=None, tick_every=20.0):
    """Wait for a subtitle containing `wanted` after `cursor` (or stage_check() turning true). Returns the entry,
    {"stage": ...} for a stage, or None on timeout. `tick` (an async callable) runs every `tick_every` seconds
    while waiting, for a scene that needs the player to be re-placed."""
    deadline = time.monotonic() + timeout_s
    seq = cursor["seq"]
    next_tick = time.monotonic() + tick_every
    while time.monotonic() < deadline:
        if tick and time.monotonic() >= next_tick:
            next_tick = time.monotonic() + tick_every
            with suppress(GameError):
                await tick()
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
                                  release_stage, stand_at, face, timeout_s, full_magicka, restand=None,
                                  cue_fallback=None, cue_fallback_s=None):
    """cue_fallback: async callable true when the scene is known to be at the cast step even though the cue line was
    not seen (a line said while the player was walking there); checked after cue_fallback_s seconds."""
    if hand not in HAND_CONTROL:
        raise GameError("hand is right or left")
    snapshot = await manager.call("Events.snapshot")
    menus = blocking_menus(snapshot)
    if not input_ready(snapshot) or menus:
        raise GameError(f"needs a playable world with no menu open (open: {', '.join(menus) or 'loading'}); close it "
                        "(dialogue_close / close_menu / popup_dismiss) and retry")
    result = {"ok": False, "spell": spell, "waitFor": text, "steps": []}
    # The cursor is taken now, not after the walk / equip: the cue line may be said while the player is still getting
    # into place (round H lost it that way and then waited 120 s for a line that had gone by).
    early = await native("UI.hudHistory", mark=True)
    cursor = {"seq": early["cursor"]}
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
    try:
        equipped = await native("Combat.equip", hand=hand, name=spell)
    except GameError as error:
        if "Nothing in the inventory" in str(error):
            result.update(reason="spell-unknown", step="equip", hint=(
                f"{spell!r} is not in the spell list or inventory. For the lecture's Lesser Ward take the topic "
                "'I don't know any Ward spells' with Tolfdir first (attend_lecture does)."))
            return result
        raise
    result["equipped"] = equipped.get("equipped")
    if full_magicka:
        await native("Console.execute", command="player.restoreav magicka 9999", target="none")
    result["magickaBefore"] = await magicka(native)
    window = await ensure_foreground(manager, focus=True)
    if not window["foreground"] and not window["headless"]:
        raise GameError("Skyrim is not in the foreground, so the cast button would do nothing. Call game_focus "
                        "and retry.")
    await native("Combat.draw", on=True)
    seen = None
    if cue_fallback and cue_fallback_s and cue_fallback_s < timeout_s:
        seen = await watch_hud(native, manager, cursor, text, cue_fallback_s, tick=restand)
        if not seen and await cue_fallback():
            seen = {"speaker": None, "text": "(cue not seen; the scene is at the cast step, casting)"}
            result["cueFallback"] = True
            result["steps"].append(f"cue line not seen after {cue_fallback_s:.0f} s but the scene is at the cast step: casting")
        elif not seen:
            seen = await watch_hud(native, manager, cursor, text, max(1.0, timeout_s - cue_fallback_s), tick=restand)
    else:
        seen = await watch_hud(native, manager, cursor, text, timeout_s, tick=restand)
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
    done_cursor = {"seq": (await native("UI.hudHistory", mark=True))["cursor"]}
    await native("Input.control", name=control, phase="down", retry_on_disconnect=False)
    try:
        async def stage_ok():
            stage = await quest_stage(native, release_quest)
            return stage if (stage is not None and release_stage is not None and stage >= release_stage) else None
        async def keep_up():
            # a concentration ward drains magicka and the scene needs it kept up: refill, stay in place
            with suppress(GameError):
                await native("Console.execute", command="player.restoreav magicka 9999", target="none")
            if restand:
                with suppress(GameError):
                    await restand()
        ended = await watch_hud(native, manager, done_cursor, release_text, release_after,
                                stage_check=stage_ok if release_quest else None, tick=keep_up, tick_every=8.0)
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
    async def attend_lecture(spell: str = "Lesser Ward", timeout_s: float = 120, topics: list[str] | None = None,
                             stand_at: str = LECTURE_SPOT, face: str = TOLFDIR, hold_s: float = 40,
                             wait_scene: str = DEBATE_SCENE, scene_wait_s: float = 45,
                             lecture_wait_s: float = 30, allow_console_spell: bool = True,
                             ward_wait_s: float = 240, go_to_hall: bool = False) -> str:
        """The vanilla College lecture of MG01 (First Lessons) in one call, bounded by timeout_s (default 120,
        10-300): takes the dialogue topics it needs (`topics` in order, else the "I don't know any Ward spells"
        topic that gives the Lesser Ward, else the first topic), opens Tolfdir's conversation itself when the
        spell is still missing, walks to the lecture marker (teleports when the walk fails; re-stands and faces him
        every 20 s because the scene waits for the player at that spot), equips `spell` in the left hand, fills
        magicka, then casts right after "cast the ward spell" and holds until "Excellent" or MG01 stage 200.
        Start it in the Hall of the Elements (go_to_location "Hall of the Elements"). Vanilla runs a debate scene
        first that holds Tolfdir and the students for minutes and makes the lecture fail: before anything else it
        waits only for a scene that really holds Tolfdir or the students and is NOT the lecture itself (editor ID
        matching `wait_scene`, a regex, default debate|argu|bicker|quarrel; "any" = any scene except the lecture
        scene, which runs until the cast and is never waited for; "" skips the wait). The wait ends at once when no
        such scene runs or when Tolfdir's lecture scene is already up, lasts at most scene_wait_s (0-600, default
        45; NOT counted in timeout_s) and is not an error when it runs out: the reply's `sceneWait` lists the
        scenes seen, how long it waited and `ended`, and the cast cue wait goes on. Apart from that wait it never waits past
        timeout_s: on failure the reply has `stuckAt` (the step), what it did (`steps`) and a hint. Reply as
        cast_when_subtitle plus the MG01 stage before and after and the topics taken (`conversation`).
        Runtime scenes have no editor ID, so the lecture is recognised by its form ID / quest (MG01ClassroomScene
        000206C5, MG01WardScene 0009152B, MG01WardGetInPlace 000E0C65, MG01WardPostScene 0009152F): it waits up to
        lecture_wait_s (0-300, default 30, not counted in timeout_s) for one of them, `lectureWait` in the reply.
        The cue is watched from the moment the call starts (a line said while walking is not lost) and, when
        it is not seen within 25 s but the ward scene is up, the ward is cast anyway
        (`cueFallback`). While held, magicka is refilled every 8 s. When Tolfdir's conversation will not open
        (he is in a scene) and the spell is missing, allow_console_spell adds the Lesser Ward with the console.
        Reply: ok, `stage` (MG01 after), MG01Before/MG01After, and on failure reason, stuckAt, `scenes` (what
        holds Tolfdir now) and a hint.
        The player must stand in the Hall of the Elements: elsewhere the call fails at once (`reason`
        not-in-hall) unless go_to_hall=true, which walks there first (go_to_location). When the classroom scene
        (the debate: MG01ClassroomScene) is up it is NOT the cast step: no topics are taken and nothing is held;
        the call waits up to ward_wait_s (0-600, default 240, not counted in timeout_s) for the ward step
        (MG01WardScene / WardGetInPlace up or Tolfdir's ward line said; MG01 stage 50 is NOT the signal, it holds all lecture), standing in place, and fails with
        `debate-not-finished` when that runs out (`wardWait` in the reply)."""
        if not 10 <= timeout_s <= 300 or not 0 <= scene_wait_s <= 600 or not 0 <= lecture_wait_s <= 300 \
                or not 0 <= ward_wait_s <= 600:
            raise GameError("timeout_s is 10-300, scene_wait_s 0-600, lecture_wait_s 0-300 and ward_wait_s 0-600")
        async with mode.action:
            began = time.monotonic()
            deadline = began + timeout_s
            steps = []
            progress = {"step": "start"}
            scene_wait = None

            def left():
                return max(1.0, deadline - time.monotonic())

            def fail(reason, hint, **more):
                if scene_wait:
                    more.setdefault("sceneWait", scene_wait)
                return dumps({"ok": False, "reason": reason, "stuckAt": progress["step"], "steps": steps,
                              "elapsedS": round(time.monotonic() - began, 1), "hint": hint, **more})

            progress["step"] = "check-quest"
            before = await quest_stage(native, "MG01")
            if before is not None and before >= 200:
                return dumps({"ok": True, "reason": "already-done", "MG01": before})

            async def knows_spell():
                with suppress(GameError):
                    known = await native("Player.spells", kind="spell", limit=500)
                    return any(spell.casefold() in str(entry.get("name") or "").casefold()
                               for entry in known.get("spells", []))
                return False

            progress["step"] = "check-location"
            inside, cell_name = await in_hall(native)
            if not inside:
                if go_to_hall:
                    from .places import go_to_location_impl
                    trip = await go_to_location_impl(native, manager, HALL, 120, 3, True, None, "stop")
                    steps.append(f"went to the Hall of the Elements: {trip.get('reason')}")
                    inside, cell_name = await in_hall(native)
                if not inside:
                    return fail("not-in-hall", (
                        f"the player is in {cell_name!r}, not the {HALL}: the lecture scene only runs there and "
                        "the cast would find nobody. go_to_location 'Hall of the Elements' first, or pass "
                        "go_to_hall=true"), cell=cell_name)
            if wait_scene and scene_wait_s > 0:
                progress["step"] = "wait-for-scene"
                scene_wait = await wait_for_scene_end(native, manager, hex_ref(TOLFDIR), wait_scene, scene_wait_s)
                if scene_wait["scenes"]:
                    steps.append(f"waited {scene_wait['waitedS']} s for scene {', '.join(map(str, scene_wait['scenes']))}")
                if not scene_wait["ended"]:
                    steps.append(f"scene {', '.join(map(str, scene_wait['scenes']))} still running after "
                                 f"{scene_wait_s:.0f} s: carrying on, the cue wait decides")
                deadline = time.monotonic() + timeout_s  # the scene wait is not part of the bounded lecture
            lecture_wait = None
            if lecture_wait_s > 0:
                progress["step"] = "wait-for-lecture"
                lecture_wait = await wait_for_lecture(native, hex_ref(TOLFDIR), lecture_wait_s)
                steps.append(f"lecture scene {lecture_wait['scene'] or 'not seen'} after {lecture_wait['waitedS']} s "
                             f"(MG01 stage {lecture_wait['stage']})")
                deadline = time.monotonic() + timeout_s
                if lecture_wait.get("stage") is not None and lecture_wait["stage"] >= 200:
                    return dumps({"ok": True, "reason": "already-done", "MG01": lecture_wait["stage"],
                                  "lectureWait": lecture_wait})
            ward_wait = None
            if ward_wait_s > 0 and lecture_wait and lecture_wait.get("phase") == "classroom":
                # the classroom scene is the debate: its topics are not the lecture's, and a cast now would only drain
                # magicka. Stand at the marker and wait it out to the ward step.
                progress["step"] = "wait-for-ward-step"
                hold_spot = hex_ref(stand_at)

                async def stay():
                    me = await native("Player.state")
                    target = await native("Ref.get", refID=hold_spot)
                    if me.get("pos") and target.get("pos") and math.dist(me["pos"], target["pos"]) > 600:
                        await native("Player.teleport", refID=hold_spot)
                        await flows.wait_near(native, manager, hold_spot, 10, radius=400)
                ward_wait = await wait_for_ward_step(native, hex_ref(TOLFDIR), ward_wait_s, tick=stay)
                steps.append(f"debate: waited {ward_wait['waitedS']} s for the ward step "
                             f"({'reached via ' + str(ward_wait['via']) if ward_wait['reached'] else 'not reached'})")
                deadline = time.monotonic() + timeout_s
                if not ward_wait["reached"]:
                    return fail("debate-not-finished", (
                        f"the classroom debate was still running after {ward_wait_s:.0f} s (MG01 stage "
                        f"{ward_wait.get('stage')}, scenes {ward_wait.get('scenes')}): nothing was cast. Call "
                        "attend_lecture again (it waits again), or wait_hours/hud_text to see where the class is"),
                        wardWait=ward_wait, lectureWait=lecture_wait)
                if ward_wait.get("via") == "done":
                    return dumps({"ok": True, "reason": "already-done", "MG01": ward_wait["stage"],
                                  "lectureWait": lecture_wait, "wardWait": ward_wait})
            opening = []
            progress["step"] = "conversation"
            for _ in range(10):
                if time.monotonic() >= deadline:
                    return fail("timeout", "ran out of time in the Tolfdir conversation: dialogue_state shows where it "
                                "stands; pass topics=[...] for the exact topics", conversation=opening)
                state = await native("Dialogue.state")
                if not state.get("open"):
                    if opening or await knows_spell():
                        break
                    # The Ward only exists after its topic: open the conversation with Tolfdir to get it.
                    steps.append("open-conversation")
                    started = await flows.open_dialogue(manager, native, hex_ref(face), allow_scene=True,
                                                        name="Tolfdir")
                    if not started.get("opened"):
                        form = SPELL_FORMS.get(spell.casefold())
                        if allow_console_spell and form:
                            await native("Console.execute", command=f"player.addspell {form}", target="none")
                            steps.append(f"console: player.addspell {form} (Tolfdir's conversation would not open: "
                                         f"{started.get('reason')})")
                            await asyncio.sleep(3.5)  # the spell list shows a new spell ~3 s late
                            opening.append(None)
                            break
                        return fail("conversation-did-not-open", (
                            f"the spell {spell!r} is missing and Tolfdir's conversation would not open "
                            f"({started.get('reason')}). Stand in the Hall of the Elements with the lecture running "
                            "(go_to_location), or talk_to Tolfdir yourself and pick 'I don't know any Ward spells'."))
                    await native("Dialogue.waitIdle", skip=True, since=state.get("cursor"))
                    opening.append(None)
                    continue
                if state.get("topics"):
                    texts = [str(t.get("text") if isinstance(t, dict) else t) for t in state["topics"]]
                    wanted = None
                    if topics and len([o for o in opening if o]) < len(topics):
                        wanted = topics[len([o for o in opening if o])]
                    elif not await knows_spell():
                        wanted = next((t for t in texts if "ward" in t.casefold()), None)
                    if wanted is None and not topics and not await knows_spell():
                        # no Ward topic offered (a debate branch is showing): never pick a debate topic blindly
                        steps.append(f"no ward topic among {texts}: leaving the conversation")
                        form = SPELL_FORMS.get(spell.casefold())
                        if allow_console_spell and form:
                            await native("Console.execute", command=f"player.addspell {form}", target="none")
                            steps.append(f"console: player.addspell {form} (no Ward topic offered)")
                            await asyncio.sleep(3.5)
                        opening.append(None)
                        break
                    args = {"text": wanted} if wanted else {"index": 0}
                    picked = await native("Dialogue.select", **args)
                    opening.append(picked.get("text"))
                    steps.append(f"topic: {picked.get('text')}")
                    await flows.reply_after_select(native, picked, True)
                else:
                    await native("Dialogue.waitIdle", skip=True, since=state.get("cursor"))
            with suppress(GameError):
                await native("Dialogue.close")
            progress["step"] = "spell"
            if not await knows_spell():
                return fail("spell-unknown", (
                    f"{spell!r} is still not known after the conversation. Take the topic 'I don't know any Ward "
                    "spells' (talk_to Tolfdir topics=['I don\'t know any Ward spells']) or add it with the console."),
                    conversation=opening)
            spot = hex_ref(stand_at)

            async def restand():
                me = await native("Player.state")
                target = await native("Ref.get", refID=spot)
                if me.get("pos") and target.get("pos") and math.dist(me["pos"], target["pos"]) > 200:
                    await native("Player.teleport", refID=spot)
                    await flows.wait_near(native, manager, spot, 10, radius=400)
                await native("Combat.face", refID=hex_ref(face))

            progress["step"] = "stand-at-spot"
            steps.append("stand at the lecture marker")
            with suppress(GameError):
                await restand()
            progress["step"] = "wait-for-cue"
            async def at_cast_step():
                infos = await scene_infos(native, hex_ref(TOLFDIR))
                if any(scene_form(i) == WARD_SCENE and i.get("playing") is not False for i in infos):
                    return True
                return False

            result = await cast_when_subtitle_impl(
                native, manager, spell, DEFAULT_SUBTITLE, "left", hold_s, DEFAULT_RELEASE, "MG01", 200, None, face,
                left(), True, restand=restand, cue_fallback=at_cast_step, cue_fallback_s=25.0)
            if not result.get("ok"):
                result["stuckAt"] = progress["step"] if result.get("reason") == "subtitle-not-seen" else result.get("step", "cast")
                result["hint"] = (result.get("hint") or "") + (
                    " The lecture scene waits for the player at the marker and Tolfdir facing him; attend_lecture "
                    "re-stands every 20 s, so the scene itself may not be running (quest_get MG01, hud_text).")
            if scene_wait:
                result["sceneWait"] = scene_wait
            after = await quest_stage(native, "MG01")
            if lecture_wait:
                result["lectureWait"] = lecture_wait
            if ward_wait:
                result["wardWait"] = ward_wait
            if not result.get("ok"):
                with suppress(GameError):
                    result["scenes"] = [scene_name(i) for i in await scene_infos(native, hex_ref(TOLFDIR))]
                result["hint"] = (result.get("hint") or "") + f" MG01 is at stage {after}; scenes on Tolfdir now: {result.get('scenes')}."
            result.update(MG01Before=before, MG01After=after, stage=after, conversation=opening,
                          steps=steps, elapsedS=round(time.monotonic() - began, 1))
            return dumps(result)
