"""Explicit vanilla College routes audited against Skyrim.esm and the shipped quest fragments."""

import asyncio
import json
import time

from . import flows
from .manager import GameError

# Stage 11 in MG02 teleports the actors to the dig for setup. Normal play skips it.
# Stages 50/55 in MG03 are Orthorn's optional branch. Leave his fate to normal play.
ROUTES = {
    ("MG02", 200): ((10, 20, 25, 30, 40, 50, 60, 70, 200), 30, "WinterholdCollegeArchMageQuarters"),
    ("MG03", 60): ((10, 20, 30, 60), 30, "WinterholdCollegeArcanaeum"),
    ("MG03", 200): ((10, 20, 30, 60, 200), 30, "WinterholdCollegeArcanaeum"),
    ("MG04", 200): ((10, 15, 20, 30, 40, 50, 200), None, "WinterholdCollegeArchMageQuarters"),
    ("MG05", 200): ((10, 20, 25, 30, 40, 50, 200), None, "WinterholdCollegeHallOfElements"),
}

# The stage-30 fragment sends a town guard to this vanilla marker.
CONTAINMENT_TOWN_ANCHOR = "00079917"


async def resolve_containment(native, manager, state, options):
    anchor = await native("Ref.get", refID=CONTAINMENT_TOWN_ANCHOR, retry_on_disconnect=False)
    if not anchor.get("cell") or not anchor.get("pos"):
        return {"ok": False, "reason": "winterhold-marker-unavailable"}
    await native("Player.teleport", refID=CONTAINMENT_TOWN_ANCHOR, loadEpoch=options["loadEpoch"],
                 retry_on_disconnect=False)
    arrived = await flows.wait_for_arrival(manager, anchor["cell"], None, 60, anchor["pos"], 256)
    if not arrived.get("ok"):
        return {"ok": False, "reason": "winterhold-arrival-not-observed", "arrival": arrived}
    if (await state())["stage"] >= 50:
        return {"ok": True, "creatures": 0}
    result = await native("Vanilla.resolveContainment", **options)
    deadline = time.monotonic() + 20
    while (await state())["stage"] < 50:
        if time.monotonic() >= deadline:
            return {**result, "ok": False, "reason": "containment-objective-not-completed"}
        await asyncio.sleep(0.15)
    return {**result, "ok": True}


SETTLE_SECONDS = 2.5


async def settle_before_teleport(applied):
    # Forced stage fragments change NPC packages; a teleport right after can unload NPCs mid-path and crash.
    if applied:
        await asyncio.sleep(SETTLE_SECONDS)


async def advance(native, manager, mode, quest, to):
    quest = quest.strip().upper()
    target = 200 if isinstance(to, str) and to.casefold() == "done" else to
    await mode.evidence(native, "shortcut", {"tool": "vanilla_advance", "quest": quest, "to": to})
    route = ROUTES.get((quest, target))
    if route is None:
        raise GameError("No audited vanilla route for that milestone. Available: MG02-MG05 done, or MG03 60.")
    steps, collect_at, cell = route
    epoch = (await native("Events.snapshot"))["loadEpoch"]
    session = manager.session_id
    options = {"quest": quest, "loadEpoch": epoch, "retry_on_disconnect": False}

    async def state():
        if manager.session_id != session:
            raise GameError("The game session changed during vanilla_advance")
        return await native("Vanilla.routeState", **options)

    current = await state()
    start = current["stage"]
    if start >= target:
        return {"ok": start == target, "quest": quest, "stage": start, "stages": [],
                "reason": "already-at-milestone" if start == target else "past-milestone"}
    if not current["running"]:
        raise GameError("Start the vanilla quest through play before using its shortcut")
    destination = await native("Form.get", editorID=cell)
    if "interior" not in destination:
        raise GameError(f"Missing vanilla arrival cell {cell}")
    await mode.evidence(native, "vanilla-stage-range", {"quest": quest, "from": start, "to": target,
                                                       "planned": [step for step in steps if step > start]})
    applied = []
    collected = None
    encounter = None
    for stage in steps:
        current = await state()
        if current["stage"] >= stage:
            continue
        if quest == "MG05" and stage == 50:
            await mode.evidence(native, "vanilla-stage", {"quest": quest, "from": current["stage"], "to": stage,
                                                         "source": "encounter"})
            encounter = await resolve_containment(native, manager, state, options)
            if not encounter["ok"]:
                return {**encounter, "quest": quest, "stage": (await state())["stage"], "stages": applied}
            applied.append(stage)
            continue
        if collect_at is not None and stage > collect_at and collected is None and current["stage"] <= (60 if quest == "MG03" else 70):
            collected = await native("Vanilla.routeCollect", **options)
            # Allow Papyrus pickup events to run before forcing any remaining stage.
            await asyncio.sleep(0.75)
            current = await state()
            if current["stage"] >= stage:
                continue
        if stage == target:
            await settle_before_teleport(applied)
            move = await native("World.centerOnCell", timeout=185, retry_on_disconnect=False, cell=cell)
            arrival = await flows.wait_for_arrival(manager, move.get("destination") or destination, cell, 60)
            if not arrival.get("ok"):
                return {"ok": False, "quest": quest, "stage": current["stage"], "stages": applied,
                        "reason": "college-arrival-not-observed", "arrival": arrival}
        await mode.evidence(native, "vanilla-stage", {"quest": quest, "from": current["stage"], "to": stage})
        await native("Vanilla.routeStage", stage=stage, expectedStage=current["stage"], **options)
        deadline = time.monotonic() + 20
        while (await state())["stage"] < stage:
            if time.monotonic() >= deadline:
                return {"ok": False, "quest": quest, "stage": (await state())["stage"], "stages": applied,
                        "reason": "stage-not-observed", "requestedStage": stage}
            await asyncio.sleep(0.15)
        applied.append(stage)
        # The stage index can update before the fragment's queued work finishes.
        await asyncio.sleep(2.5 if quest == "MG02" and stage == 50 else 0.5)
    end = await state()
    arrived = await flows.wait_for_arrival(manager, destination, cell, 0.5)
    if not arrived.get("ok"):
        # A real pickup can have advanced the final stage before the explicit stage call.
        await settle_before_teleport(applied)
        move = await native("World.centerOnCell", timeout=185, retry_on_disconnect=False, cell=cell)
        arrived = await flows.wait_for_arrival(manager, move.get("destination") or destination, cell, 60)
    return {"ok": end["stage"] == target and arrived.get("ok", False), "quest": quest, "stage": end["stage"],
            "stages": applied, "items": collected, "encounter": encounter, "arrival": arrived}


def register(mcp, native, manager, mode):
    @mcp.tool()
    async def vanilla_advance(quest: str, to: int | str) -> str:
        """Use this for vanilla guild quests instead of clearing dungeons; never for our own quests.
        Audited shortcut: MG02 through MG05 to done, or MG03 to 60. The vanilla quest must already be running."""
        async with mode.action:
            return json.dumps(await advance(native, manager, mode, quest, to), ensure_ascii=False)

