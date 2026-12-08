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


def blocking_scene(infos, pattern):
    """The first running scene (a Dialogue.ready sceneInfo) whose editor ID matches `pattern`, or any running scene
    when pattern is "any"; None when no such scene runs. Pure, for tests."""
    for info in infos:
        if not info or info.get("playing") is False:
            continue
        name = str(info.get("editorID") or info.get("formID") or "")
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
        lecture_now = blocking_scene(infos, LECTURE_SCENE)
        # never wait on the lecture scene itself; once it runs, the lecture step is up and nothing else gates it
        others = [i for i in infos if i is not lecture_now and not re.search(LECTURE_SCENE, str(i.get("editorID") or ""), re.IGNORECASE)]
        hit = None if lecture_now is not None else blocking_scene(others, pattern)
        if hit is None:
            return {"waitedS": round(time.monotonic() - began, 1), "scenes": seen, "ended": True,
                    "lectureScene": lecture_now.get("editorID") if lecture_now else None,
                    "otherScenes": [i.get("editorID") for i in infos]}
        name = hit.get("editorID") or hit.get("formID")
        if name not in seen:
            seen.append(name)
        if time.monotonic() - began >= max_s:
            return {"waitedS": round(time.monotonic() - began, 1), "scenes": seen, "ended": False}
        await asyncio.sleep(poll_s)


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
                                  release_stage, stand_at, face, timeout_s, full_magicka, restand=None):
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
    mark = await native("UI.hudHistory", mark=True)
    cursor = {"seq": mark["cursor"]}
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
    async def attend_lecture(spell: str = "Lesser Ward", timeout_s: float = 120, topics: list[str] | None = None,
                             stand_at: str = LECTURE_SPOT, face: str = TOLFDIR, hold_s: float = 40,
                             wait_scene: str = DEBATE_SCENE, scene_wait_s: float = 45) -> str:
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
        cast_when_subtitle plus the MG01 stage before and after and the topics taken (`conversation`)."""
        if not 10 <= timeout_s <= 300 or not 0 <= scene_wait_s <= 600:
            raise GameError("timeout_s is 10-300 and scene_wait_s 0-600")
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

            if wait_scene and scene_wait_s > 0:
                progress["step"] = "wait-for-scene"
                scene_wait = await wait_for_scene_end(native, manager, hex_ref(TOLFDIR), wait_scene, scene_wait_s)
                if scene_wait["scenes"]:
                    steps.append(f"waited {scene_wait['waitedS']} s for scene {', '.join(map(str, scene_wait['scenes']))}")
                if not scene_wait["ended"]:
                    steps.append(f"scene {', '.join(map(str, scene_wait['scenes']))} still running after "
                                 f"{scene_wait_s:.0f} s: carrying on, the cue wait decides")
                deadline = time.monotonic() + timeout_s  # the scene wait is not part of the bounded lecture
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
            result = await cast_when_subtitle_impl(
                native, manager, spell, DEFAULT_SUBTITLE, "left", hold_s, DEFAULT_RELEASE, "MG01", 200, None, face,
                left(), True, restand=restand)
            if not result.get("ok"):
                result["stuckAt"] = progress["step"] if result.get("reason") == "subtitle-not-seen" else result.get("step", "cast")
                result["hint"] = (result.get("hint") or "") + (
                    " The lecture scene waits for the player at the marker and Tolfdir facing him; attend_lecture "
                    "re-stands every 20 s, so the scene itself may not be running (quest_get MG01, hud_text).")
            if scene_wait:
                result["sceneWait"] = scene_wait
            result.update(MG01Before=before, MG01After=await quest_stage(native, "MG01"), conversation=opening,
                          steps=steps, elapsedS=round(time.monotonic() - began, 1))
            return dumps(result)
