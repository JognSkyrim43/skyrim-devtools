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
    22: ("Firebolt", "Firebolt", r"target|dummy|stone|admission|practice|castmarker"),
    23: ("Fear", "Fear", r"target|dummy|stone|admission|practice|castmarker"),
}
# Faralda says which test she wants; the quest stage can still read 0 then (round H), so her words count too.
TEST_WORDS = (("magelight", 20), ("atronach", 21), ("firebolt", 22), ("fire bolt", 22), ("fear", 23))
# The ask is a chain in one conversation: "May I enter the College?" only shows once "What is this place?" was said.
# Stable text matches, in order; "complain" and the like never match.
ASK_CHAIN = (re.compile(r"what is this place", re.IGNORECASE),
             re.compile(r"may i enter the college|enter the college", re.IGNORECASE),
             re.compile(r"unravel|mysteries|study magic|learn magic|hone my", re.IGNORECASE),
             re.compile(r"take (your|the) test|i.ll take|try the test|take the test|show you", re.IGNORECASE))
NEVER_ASK = re.compile(r"complain|trouble|sorry|nothing|goodbye|bye|farewell", re.IGNORECASE)
BUSY = -32009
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


def test_from_text(text):
    """The test a spoken line names ("... the standard spell is the Firebolt"): (stage, test tuple), last mention
    wins; None when no test is named. Pure, for tests."""
    low = str(text or "").casefold()
    best = None
    for word, stage in TEST_WORDS:
        at = low.rfind(word)
        if at >= 0 and (best is None or at > best[0]):
            best = (at, stage)
    return (best[1], TESTS[best[1]]) if best else None


def pick_chain(texts, used):
    """Index of the topic for the next link of the ask chain (earliest unfinished link first, text matches only),
    skipping topics already said in this conversation and the never-pick list; None when nothing matches. Pure."""
    usable = [(i, t) for i, t in enumerate(texts) if t.strip().casefold() not in used and not NEVER_ASK.search(t)
              and not FAREWELL.match(t.strip())]
    for link in ASK_CHAIN:
        at = next((i for i, t in usable if link.search(t)), None)
        if at is not None:
            return at
    return None


def pick_topic(texts, pattern):
    """Index of the first topic matching `pattern` that is not a farewell, else of the first non-farewell, else None."""
    usable = [(i, t) for i, t in enumerate(texts) if not FAREWELL.match(t.strip()) and not NEVER_ASK.search(t)]
    hit = next((i for i, t in usable if pattern.search(t)), None)
    return hit if hit is not None else (usable[0][0] if usable else None)


def dumps(value):
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


async def safe_select(native, args, steps):
    """Dialogue.select that waits out "A line is still being spoken" (-32009) instead of failing: waits for the
    line (waitIdle, skipping it), retries, and after 3 busy answers clicks with force when the menu is still
    open. A closed menu raises a clear error."""
    for attempt in range(5):
        try:
            return await native("Dialogue.select", **args, **({"force": True} if attempt >= 3 else {}))
        except GameError as error:
            if getattr(error, "rpc_code", None) != BUSY:
                raise
            state = await native("Dialogue.state")
            if not state.get("open"):
                raise GameError("the dialogue is closed, so no topic can be picked: open it again (talk_to Faralda)") from error
            steps.append(f"line still being spoken (attempt {attempt + 1}): waiting for it to end")
            with suppress(GameError):
                await native("Dialogue.waitIdle", skip=True, timeoutMs=8000, since=state.get("cursor"))
            await asyncio.sleep(0.4)
    raise GameError("Dialogue.select stayed busy after 5 tries")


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

    def line_texts(reply):
        found = []
        for line in (reply or {}).get("lines") or []:
            found.append(str(line.get("text") if isinstance(line, dict) else line))
        return found

    async def talk(faralda_ref, pattern, steps, until, rounds=5, chain=False, lines=None):
        """Open Faralda's conversation and pick topics until until() is true; always closes it. chain=True follows
        ASK_CHAIN (what is this place -> may I enter -> ... -> take the test) by stable topic text, never repeating a
        topic; otherwise topics matching `pattern`. Every line she says is added to `lines`."""
        started = await flows.open_dialogue(manager, native, faralda_ref, allow_scene=True, name="Faralda")
        if not started.get("opened"):
            steps.append(f"conversation did not open ({started.get('reason')})")
            return False
        used = set()
        try:
            for _ in range(rounds):
                state = await native("Dialogue.state")
                if not state.get("open"):
                    break
                topics = state.get("topics") or []
                if not topics:
                    waited = await native("Dialogue.waitIdle", skip=True, since=state.get("cursor"))
                    if lines is not None:
                        lines.extend(line_texts(waited))
                    continue
                texts = [str(t.get("text") if isinstance(t, dict) else t) for t in topics]
                at = pick_chain(texts, used) if chain else None
                if at is None and chain:
                    steps.append(f"no chain topic among {texts}")
                    break
                if at is None:
                    at = pick_topic(texts, pattern)
                if at is None:
                    break
                used.add(texts[at].strip().casefold())
                picked = await safe_select(native, {"index": topics[at].get("index", at) if isinstance(topics[at], dict) else at}, steps)
                steps.append(f"topic: {picked.get('text') or texts[at]}")
                reply = await flows.reply_after_select(native, picked, True)
                if lines is not None:
                    lines.extend(line_texts(reply))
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
        her assault stage is not undone), hint.
        Asking follows the chain in ONE conversation by stable topic text ("What is this place?" -> "May I enter the
        College?" -> ... -> "I'll take your test"; "May I enter" only shows after the first), never repeating a topic
        and never "Why would I want to complain...". The test is read from the MG01 stage (20-23) or, when the stage
        still reads 0, from the spell Faralda names. A line still being spoken is waited out (waitIdle), then
        retried, then forced; it never fails the call."""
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
                said = []

                async def asked():
                    return (test_for_stage(await stage()) is not None or (await stage() or 0) >= ADMITTED
                            or test_from_text(" ".join(said)) is not None)
                await talk(faralda_ref, ASK_TOPIC, steps, asked, rounds=8, chain=True, lines=said)
                current = await stage()
                test = test_for_stage(current)
                if test is None and current is not None and current >= ADMITTED:
                    return done(ok=True, MG01After=current, reason="admitted-by-dialogue")
                if test is None:
                    named = test_from_text(" ".join(said))
                    if named:
                        steps.append(f"stage still {current}; Faralda's words name the test ({named[1][0]})")
                        current, test = named
                if test is None:
                    return done(reason="no-test-asked", MG01After=current, said=said[-6:], hint=(
                        f"MG01 is at stage {current} and Faralda named no test. The chain is 'What is this place?' -> "
                        "'May I enter the College?' -> ... -> 'I'll take your test' in one conversation; talk_to "
                        "Faralda and read her lines. quest_get MG01 shows the stage."))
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
