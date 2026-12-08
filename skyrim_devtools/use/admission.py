"""college_admission: Faralda's vanilla admission test (MG01 "Admission") in one verified call.

Faralda asks for ONE random test per attempt (MG01 stages 20-23: Magelight, Conjure Flame Atronach, Firebolt, Fear);
a tester that guesses the spell, casts at a ref it picked and polls the stage ends up hitting Faralda (assault stage),
casting a spell that registers nothing, or casting before the bought spell shows in the list (it shows about 3 s late).
This tool reads which test is asked, gets the spell (dialogue with Faralda, console as the last resort), casts it at
a target that is never Faralda, waits for the quest to move and falls back to the engine cast.
"""

import asyncio
import json
import re
import time
from contextlib import suppress

from . import flows
from .manager import GameError
from .playtest import ref_id as hex_ref

QUEST = "MG01"
ADMITTED = 30
# stage the quest sits at while Faralda waits for the test -> (spell name, console editor id, target regex or None)
TESTS = {
    20: ("Magelight", "Magelight", None),
    21: ("Conjure Flame Atronach", "ConjureFlameAtronach", None),
    22: ("Firebolt", "Firebolt", r"target|dummy|stone|admission|practice"),
    23: ("Fear", "Fear", r"target|dummy|stone|admission|practice"),
}
AIMED = {"Firebolt", "Fear"}   # projectiles: only cast at a chosen non-Faralda target, never into the room
ASK_TOPIC = re.compile(r"test|ready|show|prove|admit|join|accept|apprentice|college|cast|try|ok|yes", re.IGNORECASE)
SPELL_TOPIC = re.compile(r"spell|learn|teach|can do|okay|yes|buy|gold|train|pay|know|ready", re.IGNORECASE)
FAREWELL = re.compile(r"^(goodbye|bye|farewell|leave|nevermind|never mind|no\b|not now|later)", re.IGNORECASE)


def test_for_stage(stage):
    """(spell, editor id, target regex) for a stage Faralda asks a test at, else None. Pure, for tests."""
    return TESTS.get(stage) if stage is not None else None


def pick_target(refs, faralda_ref, pattern):
    """The reference to aim at: first ref whose name/editor id matches `pattern`, never Faralda or the player.
    None when there is none. Pure, for tests."""
    if not pattern:
        return None
    safe = [r for r in refs if str(r.get("refID") or "").upper() not in {str(faralda_ref or "").upper(), "00000014"}
            and "faralda" not in str(r.get("name") or "").casefold()]
    return next((r for r in safe if re.search(pattern, f"{r.get('name') or ''} {r.get('editorID') or ''}", re.IGNORECASE)), None)


def pick_topic(texts, pattern):
    """Index of the first topic matching `pattern` that is not a farewell, else of the first non-farewell, else None."""
    usable = [(i, t) for i, t in enumerate(texts) if not FAREWELL.match(t.strip())]
    hit = next((i for i, t in usable if pattern.search(t)), None)
    return hit if hit is not None else (usable[0][0] if usable else None)


def dumps(value):
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def register(mcp, native, manager, mode, cast_spell):
    async def stage():
        with suppress(GameError):
            return (await native("Quest.get", editorID=QUEST)).get("stage")
        return None

    async def knows(spell):
        with suppress(GameError):
            known = await native("Player.spells", kind="spell", limit=500)
            return any(spell.casefold() in str(e.get("name") or "").casefold() for e in known.get("spells", []))
        return False

    async def wait_known(spell, seconds):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if await knows(spell):
                return True
            await asyncio.sleep(0.5)
        return await knows(spell)

    async def talk(faralda_ref, pattern, steps, until, rounds=5):
        """Open Faralda's conversation and pick topics matching `pattern` until until() is true; always closes it."""
        started = await flows.open_dialogue(manager, native, faralda_ref, allow_scene=True, name="Faralda")
        if not started.get("opened"):
            steps.append(f"conversation did not open ({started.get('reason')})")
            return False
        try:
            for _ in range(rounds):
                state = await native("Dialogue.state")
                if not state.get("open"):
                    break
                topics = state.get("topics") or []
                if not topics:
                    await native("Dialogue.waitIdle", skip=True, since=state.get("cursor"))
                    continue
                texts = [str(t.get("text") if isinstance(t, dict) else t) for t in topics]
                at = pick_topic(texts, pattern)
                if at is None:
                    break
                picked = await native("Dialogue.select", index=topics[at].get("index", at) if isinstance(topics[at], dict) else at)
                steps.append(f"topic: {picked.get('text') or texts[at]}")
                await flows.reply_after_select(native, picked, True)
                await asyncio.sleep(1.0)
                if await until():
                    return True
            return await until()
        finally:
            with suppress(GameError):
                await native("Dialogue.close")
            await asyncio.sleep(0.5)

    @mcp.tool()
    async def college_admission(timeout_s: float = 120, faralda: str = "Faralda", target: str | None = None,
                                allow_console_spell: bool = True) -> str:
        """Pass Faralda's vanilla admission test (MG01) in one call, whichever test she asked. Reads the asked
        test from the MG01 stage (20 Magelight, 21 Conjure Flame Atronach, 22 Firebolt, 23 Fear; before that it
        talks to her to get one), makes sure the spell is known (takes her spell topic, waits for the spell list
        to show it ~3 s later, adds it with the console only when allow_console_spell and the dialogue did not
        give it), closes the dialogue, restores magicka and casts it: projectile spells (Firebolt, Fear) only at a
        target that is never Faralda (`target` hex ref/name, else a nearby target/dummy/stone; none found =
        engine cast with no target), others by input then the engine cast. Then waits up to 10 s for MG01 to
        reach stage 30 and re-casts through Papyrus once when it did not. Stand near Faralda on the bridge, dialogue
        closed. Reply: ok, test, steps, castResult, MG01 before/after, faraldaHit (true when the cast hit her;
        her assault stage is not undone), hint."""
        if not 20 <= timeout_s <= 300:
            raise GameError("timeout_s is 20-300")
        async with mode.action:
            began = time.monotonic()
            steps = []
            out = {"ok": False, "steps": steps}

            def done(**more):
                out.update(more, elapsedS=round(time.monotonic() - began, 1))
                return dumps(out)

            before = await stage()
            out["MG01Before"] = before
            if before is not None and before >= ADMITTED:
                return done(ok=True, reason="already-admitted", MG01After=before)
            found, failure = await flows.resolve_actor(native, manager, faralda)
            if found is None:
                return done(reason="faralda-not-found", hint=flows.not_found_hint(faralda, failure))
            faralda_ref = found["refID"]
            out["faralda"] = faralda_ref
            with suppress(GameError):
                if (await native("Dialogue.state")).get("open"):
                    await native("Dialogue.close")
                    steps.append("closed an open dialogue")
                    await asyncio.sleep(0.5)

            current = await stage()
            test = test_for_stage(current)
            if test is None:  # no test asked yet: ask her
                steps.append(f"MG01 stage {current}: asking Faralda for the test")

                async def asked():
                    return test_for_stage(await stage()) is not None or (await stage() or 0) >= ADMITTED
                await talk(faralda_ref, ASK_TOPIC, steps, asked, rounds=6)
                current = await stage()
                test = test_for_stage(current)
                if test is None:
                    if current is not None and current >= ADMITTED:
                        return done(ok=True, MG01After=current, reason="admitted-by-dialogue")
                    return done(reason="no-test-asked", MG01After=current, hint=(
                        f"MG01 is at stage {current} and Faralda gave no test: talk_to Faralda and read her lines "
                        "(the test comes after 'I'd like to join'); quest_get MG01 shows the stage."))
            spell, editor_id, target_pattern = test
            out["test"] = {"stage": current, "spell": spell}
            steps.append(f"test asked: {spell} (stage {current})")

            if not await knows(spell):
                async def learned():
                    return await wait_known(spell, 4)
                await talk(faralda_ref, SPELL_TOPIC, steps, learned, rounds=4)
                if not await wait_known(spell, 4):
                    if not allow_console_spell:
                        return done(reason="spell-not-learned", hint=(
                            f"{spell} is not in the spell list after Faralda's topics (it shows ~3 s late); "
                            "talk_to Faralda for the spell topic, or allow_console_spell=true"))
                    await native("Console.execute", command=f"player.addspell {editor_id}", target="none")
                    steps.append(f"console: player.addspell {editor_id} (the dialogue did not give it)")
                    out["spellAddedByConsole"] = True
                    if not await wait_known(spell, 5):
                        return done(reason="spell-not-learned", hint=f"{spell} still not listed after the console add")
            steps.append(f"{spell} known")

            await native("Console.execute", command="player.restoreav magicka 9999", target="none")
            aim_ref = None
            if spell in AIMED:
                if target:
                    aim_ref = hex_ref(target) or (await flows.resolve_actor(native, manager, target))[0] or None
                    aim_ref = aim_ref["refID"] if isinstance(aim_ref, dict) else aim_ref
                    if aim_ref and str(aim_ref).upper() == str(faralda_ref).upper():
                        return done(reason="target-is-faralda", hint="never aim the admission cast at Faralda")
                else:
                    with suppress(GameError):
                        nearby = await native("World.nearby", radius=2500, limit=120)
                        refs = nearby if isinstance(nearby, list) else nearby.get("refs", [])
                        hit = pick_target(refs, faralda_ref, target_pattern)
                        aim_ref = hit and hit.get("refID")
                steps.append(f"aim at {aim_ref}" if aim_ref else "no safe target found: engine cast without a target")
            out["target"] = aim_ref

            async def reached(seconds):
                end = time.monotonic() + seconds
                while time.monotonic() < end:
                    now = await stage()
                    if now is not None and now >= ADMITTED:
                        return now
                    await asyncio.sleep(0.5)
                return None

            def hit_faralda(result):
                try:
                    attempts = json.loads(result).get("attempts") or []
                except ValueError:
                    return False
                want = int(str(faralda_ref), 16)
                for attempt in attempts:
                    for h in attempt.get("hits") or []:
                        t = h.get("target")
                        t = t.get("id") if isinstance(t, dict) else t
                        with suppress(ValueError, TypeError):
                            if int(str(t).replace("0x", ""), 16) == want:
                                return True
                return False

            plans = []
            if spell in AIMED:
                plans.append(("papyrus" if not aim_ref else "auto", aim_ref))
            else:
                plans.append(("auto", None))
            plans.append(("papyrus", aim_ref))
            now = None
            for how, tgt in plans:
                if time.monotonic() - began > timeout_s:
                    break
                result = await cast_spell(spell=spell, target=tgt, mode=how, timeout_s=4)
                out["castResult"] = json.loads(result)
                steps.append(f"cast {spell} mode={how} target={tgt}: ok={out['castResult'].get('ok')}")
                if hit_faralda(result):
                    out["faraldaHit"] = True
                    steps.append("WARNING: the cast hit Faralda")
                now = await reached(10)
                if now is not None:
                    break
            out["MG01After"] = now if now is not None else await stage()
            if now is not None:
                return done(ok=True)
            return done(reason="stage-not-reached", hint=(
                f"{spell} was cast but MG01 stayed at {out['MG01After']}: quest_get MG01, hud_text for Faralda's reply; "
                "she may want a different test now (call college_admission again), or finish with a stage set "
                "(console setstage MG01 30)"))
