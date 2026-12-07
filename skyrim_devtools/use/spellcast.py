"""cast_spell: cast a spell at a reference and prove it landed, by input first and by the engine as a fallback.

Pressing the cast button only works while the window has the foreground, and a projectile only counts when it
hits what a script listens on (MG01's admission stone checks OnHit with the Firebolt spell). So the tool
focuses, equips, aims at the target's drawn middle and presses the button, then watches the plugin's own hit /
spellCast / magicEffectApply / questStage events. When nothing hit, mode auto casts again the way Papyrus
Spell.Cast does (Magic.castAt), which fires the same script events without the button. Every failure names
what blocked it and the next call to make.
"""

import asyncio
import json
import time

from . import flows
from .focus import focus_game
from .manager import GameError, input_ready
from .playtest import blocking_menus, ref_id as hex_ref

PLAYER = 0x14
WATCHED = {"hit", "spellCast", "magicEffectApply", "questStage"}


def dumps(value):
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def form_int(value):
    """An id from an event ({id}), a reply ({formID}) or a bare hex string, as an int (None when absent)."""
    if isinstance(value, dict):
        value = value.get("id") or value.get("formID") or value.get("refID")
    if not value:
        return None
    try:
        return int(str(value).replace("0x", "").replace("0X", ""), 16)
    except ValueError:
        return None


def summarize(events, spell_id, target_id):
    """What the watched events prove about one cast."""
    out = {"castObserved": False, "hitTarget": False, "effectOnTarget": False, "hits": [], "questStages": []}
    for event in events:
        kind, data = event.get("type"), event.get("data") or {}
        if kind == "spellCast" and form_int(data.get("caster")) == PLAYER:
            if spell_id is None or form_int(data.get("spell")) == spell_id:
                out["castObserved"] = True
        elif kind == "hit" and form_int(data.get("aggressor")) == PLAYER:
            same_spell = spell_id is None or form_int(data.get("source")) == spell_id
            if same_spell:
                out["castObserved"] = True
                out["hits"].append({"target": data.get("target"), "source": data.get("source")})
                if target_id is not None and form_int(data.get("target")) == target_id:
                    out["hitTarget"] = True
        elif kind == "magicEffectApply" and form_int(data.get("caster")) == PLAYER:
            if target_id is not None and form_int(data.get("target")) == target_id:
                out["effectOnTarget"] = True
        elif kind == "questStage":
            out["questStages"].append(data)
    out["hits"] = out["hits"][:6]
    return out


def landed(summary, target_id):
    if target_id is None:
        return summary["castObserved"]
    return summary["hitTarget"] or summary["effectOnTarget"]


async def watch(manager, cursor, spell_id, target_id, timeout_s):
    """Collect events after `cursor` until the cast landed (plus a moment for script reactions) or timeout."""
    deadline = time.monotonic() + timeout_s
    seen = []
    settle = None
    while True:
        events, _ = manager.events_since(cursor)
        cursor += len(events)
        seen.extend(e for e in events if e.get("type") in WATCHED)
        summary = summarize(seen, spell_id, target_id)
        now = time.monotonic()
        if landed(summary, target_id) and settle is None:
            settle = now + 0.8  # scripts react to OnHit a few frames later (quest stages, packages)
        if (settle is not None and now >= settle) or now >= deadline:
            return summary
        await asyncio.sleep(0.1)


async def magicka_now(native):
    """The player's current magicka (None when the state cannot be read)."""
    try:
        state = await native("Combat.state", limit=1)
    except GameError:
        return None
    return ((state.get("player") or {}).get("magicka") or {}).get("cur")


async def ensure_foreground(manager, focus):
    """Foreground state for input casting. Headless runs report foreground false but take plugin input."""
    snapshot = await manager.call("Events.snapshot")
    if snapshot.get("foreground") or manager.mode == "headless":
        return {"foreground": bool(snapshot.get("foreground")), "headless": manager.mode == "headless"}
    state = None
    if focus and not hasattr(manager.host, "ssh"):
        state = await focus_game()
        await asyncio.sleep(0.3)
        snapshot = await manager.call("Events.snapshot")
    return {"foreground": bool(snapshot.get("foreground")), "headless": False, "focus": state}


def register(mcp, native, manager):
    async def resolve_target(target):
        if target is None or str(target).strip().casefold() in ("", "self", "player"):
            return None, None
        if form := hex_ref(str(target).strip()):
            info = await native("Ref.get", refID=form)
            return form, info
        found, failure = await flows.resolve_actor(native, manager, str(target))
        if found is None:
            raise GameError(f"cast_spell target {target!r}: {flows.not_found_hint(str(target), failure)}")
        return found["refID"], found

    async def spell_params(spell):
        form = hex_ref(spell.strip()) if len(spell.strip()) >= 5 else None
        return {"formID": form} if form else {"name": spell}

    @mcp.tool()
    async def cast_spell(spell: str, target: str | None = None, hand: str = "right", mode: str = "auto",
                         timeout_s: float = 4, focus: bool = True) -> str:
        """Cast `spell` (name, or hex form id) at `target` (hex ref id or NPC name; omit or "self" for no target)
        and verify it landed. mode input: focus the window, equip the spell in `hand`, draw, aim at the target's
        middle, press cast, then wait for the plugin's hit / magic-effect events on the target. mode papyrus:
        cast like Papyrus Spell.Cast (no button, no magicka), which fires the same OnHit / OnMagicEffectApply
        script events; use it for scripted checks (MG01's admission stone) and when the window cannot take
        input. mode auto (default): input, then papyrus when nothing hit. Returns ok, each attempt with
        castObserved / hitTarget / effectOnTarget / hits / questStages, and a hint when it failed. An unfocused
        window fails loudly instead of reporting a cast that never happened."""
        if mode not in ("auto", "input", "papyrus") or hand not in ("right", "left"):
            raise GameError("mode is auto, input or papyrus; hand is right or left")
        if not 1 <= timeout_s <= 30:
            raise GameError("timeout_s must be 1 to 30")
        snapshot = await manager.call("Events.snapshot")
        menus = blocking_menus(snapshot)
        if not input_ready(snapshot) or menus:
            raise GameError(f"cast_spell needs a playable world with no menu open (open: {', '.join(menus) or 'loading'}); "
                            "close it (close_menu / dialogue_close / popup_dismiss) and retry")
        target_id, target_info = await resolve_target(target)
        target_int = form_int(target_id)
        params = await spell_params(spell)
        result = {"ok": False, "spell": spell, "target": target_info and {
            k: target_info.get(k) for k in ("refID", "name", "type", "distance") if k in target_info},
            "attempts": []}
        spell_int = None

        if mode in ("auto", "input"):
            attempt = {"mode": "input"}
            fg = await ensure_foreground(manager, focus)
            attempt["window"] = fg
            if not fg["foreground"] and not fg["headless"]:
                attempt["skipped"] = "window-not-foreground"
                result["attempts"].append(attempt)
                if mode == "input":
                    raise GameError("Skyrim is not in the foreground, so a cast button press would do nothing. "
                                    "Call game_focus (or click the game window) and retry, or use mode=papyrus.")
            else:
                equipped = await native("Combat.equip", hand=hand, **params)
                attempt["equipped"] = equipped.get("equipped")
                spell_int = form_int(equipped.get("equipped"))
                await native("Combat.draw", on=True)
                await asyncio.sleep(1.2)  # the draw animation; a press before it ends is swallowed
                if target_id:
                    attempt["aim"] = await native("Magic.aimAt", refID=target_id)
                cursor = manager.event_total
                try:
                    pressed = await native("Combat.cast", hand=hand, face=False)
                    attempt["magickaBefore"] = pressed.get("magickaBefore")
                except GameError as error:
                    attempt["error"] = str(error)
                    pressed = None
                if pressed is not None:
                    attempt.update(await watch(manager, cursor, spell_int, target_int, timeout_s))
                    # The spellCast event is not sent for every hand cast; spent magicka proves the cast happened.
                    after = await magicka_now(native)
                    before = pressed.get("magickaBefore")
                    if after is not None and before is not None and after < before - 1:
                        attempt["magickaSpent"] = round(before - after)
                        attempt["castObserved"] = True
                result["attempts"].append(attempt)
                if pressed is not None and landed(attempt, target_int):
                    result["ok"] = True
                    result["via"] = "input"
                    return dumps(result)
                if mode == "input":
                    result["hint"] = ("the button press did not land: " +
                                      ("no cast happened (magicka, hand, window focus?)" if not attempt.get("castObserved")
                                       else "the spell was cast but hit nothing on the target (aim, range, collision)") +
                                      "; mode=papyrus casts through the engine and fires the same script events")
                    return dumps(result)

        # A projectile aimed at the target's upper half can still clip a deck or a rail in between; aim a little
        # higher each try until something lands on the target.
        for offset in ((0, 60, 120) if target_id else (0,)):
            attempt = {"mode": "papyrus", "offsetZ": offset}
            cursor = manager.event_total
            cast = await native("Magic.castAt", refID=target_id, offsetZ=offset, **params)
            attempt["cast"] = cast
            spell_int = form_int(cast.get("spell")) or spell_int
            attempt.update(await watch(manager, cursor, spell_int, target_int, timeout_s))
            result["attempts"].append(attempt)
            result["ok"] = landed(attempt, target_int)
            if result["ok"]:
                break
        if result["ok"]:
            result["via"] = "papyrus"
        else:
            result["hint"] = ("the engine cast reported no hit or effect on the target: a projectile may hit "
                              "something in between (move closer, travel_to_ref), the target may have no collision, "
                              "or the spell has no effect on that kind of reference")
        return dumps(result)

    return cast_spell
