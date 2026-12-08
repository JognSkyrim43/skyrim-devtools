"""find_door and go_to_location: reach a named interior (or any place a load door leads to) from where the player is.

nav_places only knows map locations, so "Hall of Attainment" or "Hall of Countenance" never showed up and a tester
tried door after door. Every load door knows where it leads (Ref.get destination), so these tools read that for
the doors around the player, match it against a name, and walk or teleport to the door and take it. When no door
here leads there but the player stands inside, they leave through the exit door and look again (a few hops).
"""

import asyncio
import json
import math
import re
import time
from contextlib import suppress

from . import flows
from .manager import GameError, input_ready

MAX_SCAN = 120

# Well-known vanilla interiors and the town whose exterior holds their door (go_to_location uses it when no door
# here leads there). Unlisted places: pass area="<town>" or name "<interior> in <town>".
INTERIOR_TOWNS = {
    "frozen hearth": "Winterhold", "jarl's longhouse winterhold": "Winterhold", "birna's oddments": "Winterhold",
    "candlehearth hall": "Windhelm", "palace of the kings": "Windhelm", "the bannered mare": "Whiterun",
    "bannered mare": "Whiterun", "dragonsreach": "Whiterun", "jorrvaskr": "Whiterun", "breezehome": "Whiterun",
    "the drunken huntsman": "Whiterun", "warmaiden's": "Whiterun", "arcadia's cauldron": "Whiterun",
    "the bee and barb": "Riften", "bee and barb": "Riften", "ragged flagon": "Riften", "mistveil keep": "Riften",
    "the winking skeever": "Solitude", "winking skeever": "Solitude", "blue palace": "Solitude",
    "bards college": "Solitude", "radiant raiment": "Solitude",
    "silver-blood inn": "Markarth", "understone keep": "Markarth", "temple of dibella": "Markarth",
    "dead man's drink": "Falkreath", "jarl's longhouse falkreath": "Falkreath", "windpeak inn": "Dawnstar",
    "braidwood inn": "Falkreath", "moorside inn": "Morthal", "thaumaturgist's hut": "Morthal",
    "sleeping giant inn": "Riverwood", "alvor and sabjorn's house": "Riverwood", "the sleeping giant inn": "Riverwood",
    "the vilemyr inn": "Ivarstead", "vilemyr inn": "Ivarstead", "the retching netch": "Windhelm",
    "four shields tavern": "Dragon Bridge", "the frostfruit inn": "Rorikstead", "frostfruit inn": "Rorikstead",
    "northwatch keep": "Solitude", "hall of the dead": "Whiterun", "the temple of kynareth": "Whiterun",
}


def dumps(value):
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def haystack(dest, door_name=None):
    """Every name a door destination goes by, lower-cased."""
    return [str(v).casefold() for v in (dest.get("cell"), dest.get("cellEditorID"), dest.get("location"),
                                        door_name) if v]


def name_matches(wanted, dest, door_name=None):
    """0 = no match, 1 = partial, 2 = exact, 3 = exact on the destination cell. Words may come in any order."""
    wanted = wanted.casefold().strip()
    if not wanted:
        return 0
    names = haystack(dest, door_name)
    exact_cell = {str(dest.get("cell") or "").casefold(), str(dest.get("cellEditorID") or "").casefold()}
    if wanted in exact_cell:
        return 3
    if wanted in names:
        return 2
    if any(wanted in n for n in names):
        return 1
    parts = wanted.split()
    if len(parts) > 1 and any(all(p in n for p in parts) for n in names):
        return 1
    return 0


async def scan_doors(native, radius=20000, limit=MAX_SCAN):
    """Load doors around the player with what they lead to: [{door, name, distance, dest}], nearest first."""
    nearby = await native("Nav.nearby", radius=radius, kind="door", limit=200)
    out = []
    for door in [r for r in nearby.get("refs", []) if r.get("loadDoor")][:limit]:
        try:
            info = await native("Ref.get", refID=door["refID"])
        except GameError:
            continue
        dest = dict(info.get("destination") or {})
        if not dest.get("cell") and not dest.get("cellEditorID") and dest.get("doorRefID"):
            # The far side's cell is not loaded, so the door cannot name it; the door on that side can.
            with suppress(GameError):
                far = (await native("Ref.get", refID=dest["doorRefID"])).get("cell") or {}
                dest.update(cell=far.get("name"), cellEditorID=far.get("editorID"), interior=far.get("interior"))
        if dest.get("interior") is None and dest.get("worldspace"):
            dest["interior"] = False  # a destination in a worldspace is an exterior
        if not dest.get("resolved", True) and not dest.get("cell") and not dest.get("cellEditorID"):
            continue
        out.append({"door": door["refID"], "name": door.get("name"), "distance": door.get("distance"),
                    "dest": dest, "pos": info.get("pos")})
    return out


def best_door(doors, wanted):
    scored = [(name_matches(wanted, d["dest"], d.get("name")), -(d.get("distance") or 0), d) for d in doors]
    scored = [s for s in scored if s[0]]
    if not scored:
        return None
    return max(scored, key=lambda s: (s[0], s[1]))[2]


def summarize(doors, limit=12):
    return [{"door": d["door"], "name": d.get("name"), "leadsTo": d["dest"].get("cell") or d["dest"].get("cellEditorID"),
             "interior": d["dest"].get("interior"), "distance": d.get("distance")} for d in doors[:limit]]


def name_in_area(cell, area):
    """True when the player's current cell is already the area's (name or editor ID carries the town)."""
    area = (area or "").casefold()
    return bool(cell) and bool(area) and area in (str(cell.get("name") or "") + " " + str(cell.get("editorID") or "")).casefold()


def cell_matches(wanted, cell):
    wanted = wanted.casefold().strip()
    return bool(cell) and wanted in {str(cell.get("name") or "").casefold(), str(cell.get("editorID") or "").casefold()}


async def take_door(native, manager, door, deadline, on_combat="stop"):
    """Walk to a load door and activate it (a closed door can stall a walk: then teleport onto it and activate).
    Returns {ok, via, ...} after the new cell is loaded and playable."""
    before = (await native("Player.state")).get("cell") or {}
    trip = {"door": door}
    # Run (a walk across the College courtyard took longer than the old 45 s cap once in five) and spend most of
    # the time left, keeping 20 s for the load and the teleport fallback.
    budget = max(8, min(75, deadline - time.monotonic() - 20))
    walk = await flows.walk_to_goal(native, manager, {"refID": door, "radius": 90}, budget, activate=True, run=True,
                                    on_combat=on_combat)
    trip["via"] = "walk"
    in_combat = False
    if not walk.get("ok") and on_combat == "stop":
        with suppress(GameError):
            in_combat = bool((await native("Player.state")).get("inCombat"))
    if flows.combat_stopped(walk) or in_combat:
        # Never teleport past a fight: hand it to the caller (combat_fight, then call again)
        return {"ok": False, **trip, "reason": "combat", "combat": await flows.combat_report(native),
                "hint": COMBAT_HINT}
    if not walk.get("ok"):
        trip.update(walkFailed=walk.get("reason"), via="teleport")
        near = None
        with suppress(GameError):
            me, target = await native("Player.state"), await native("Ref.get", refID=door)
            if me.get("pos") and target.get("pos") and (me.get("cell") or {}).get("formID") == (target.get("cell") or {}).get("formID"):
                near = math.dist(me["pos"], target["pos"])
        trip["distanceAfterWalk"] = None if near is None else round(near)
        if near is None or near > 250:
            # a timed-out walk that still stands far from the door: step onto it (never across a map)
            moved = await flows.safe_teleport(native, manager, door)
            if not moved["ok"] and str(moved.get("reason", "")).startswith(("teleport-refused", "teleport-fell")):
                return {"ok": False, **trip, "reason": moved["reason"], "hint": (
                    f"the walk to the door failed ({walk.get('reason')}) and teleporting onto it was refused "
                    f"({moved['reason']}): a door across a ladder or trapdoor gap has no valid point here. Reach it "
                    "by a route that walks (nav_goto a nearer ref, the ladder/stairs) instead of a teleport")}
        else:
            trip["via"] = "walk-then-activate"  # close enough: the walk only missed the activation
        with suppress(GameError):
            await native("Ref.activate", refID=door, force=True)
    end = min(deadline, time.monotonic() + 30)
    while time.monotonic() < end:
        await asyncio.sleep(0.3)
        try:
            me = await native("Player.state", retry_on_disconnect=False)
            cell = me.get("cell") or {}
            if cell.get("formID") != before.get("formID"):
                if input_ready(await manager.call("Events.snapshot")):
                    return {"ok": True, **trip, "cell": cell, "pos": me.get("pos")}
        except (GameError, TimeoutError):
            continue
    # one more try: walking stopped short of the door
    with suppress(GameError):
        await native("Ref.activate", refID=door, force=True)
    await asyncio.sleep(2)
    me = await native("Player.state")
    if (me.get("cell") or {}).get("formID") != before.get("formID"):
        return {"ok": True, **trip, "cell": me.get("cell"), "pos": me.get("pos")}
    return {"ok": False, **trip, "reason": "door-did-not-open",
            "hint": "the door did not load a new cell (locked? an open menu or message box?): check snapshot"}


# Cells whose goals lie below a ladder or trapdoor: Nav.goto cannot climb them and activating the ladder from the
# top room leaves through the exterior door. travel_to_ref (a relocation: log it) reaches the goal.
LADDER_NOTES = {
    "midden": ("the Midden's forge and pedestal are on a LOWER level; nav_goto stops at the ladder (Ladder 00055DA5) "
               "and activating it leaves to the exterior. Fallback: travel_to_ref 0010F73A (the forge pedestal), "
               "a relocation to log. go_to_location only reaches the upper room"),
}
LADDER_BLOCKERS = re.compile(r"ladder|trapdoor|height", re.IGNORECASE)

def ladder_hint(last, goal=None):
    """A hint for a navigation that ended stuck or failed at a ladder, trapdoor or height gap (Nav cannot climb them):
    travel_to_ref reaches the goal by relocation. None when the failure does not look like one. Pure, for tests."""
    blob = json.dumps(last or {}, default=str)
    if not LADDER_BLOCKERS.search(blob):
        return None
    ref = (goal or {}).get("refID") if isinstance(goal, dict) else None
    where = f" {ref}" if ref else " <the goal's ref>"
    return ("a ladder, trapdoor or height gap blocks the walk and Nav cannot climb it (activating the ladder may even "
            f"leave the cell). Fallback: travel_to_ref{where} (a relocation: log it). The Midden's forge pedestal is "
            "0010F73A; its ladder is 00055DA5")


COMBAT_HINT = ("combat interrupted the walk and nothing was teleported. combat is the enemy list: combat_fight (or flee "
               "with nav_goto), then call go_to_location again; on_combat=\"fight\" fights and carries on by itself, "
               "\"pause\" waits for the fight to end, \"ignore\" walks on")


def split_area(name, area=None):
    """('Frozen Hearth in Winterhold') -> ('Frozen Hearth', 'Winterhold'); an explicit area wins; else the table."""
    if area:
        return name, area
    head, sep, tail = name.rpartition(" in ")
    if sep and head.strip() and tail.strip():
        return head.strip(), tail.strip()
    key = name.casefold().strip()
    town = INTERIOR_TOWNS.get(key) or next((t for k, t in INTERIOR_TOWNS.items() if k in key or key in k), None) \
        if len(key) >= 5 else None
    return name, town


async def go_to_area(native, manager, area, deadline, on_combat="stop"):
    """Walk the player to a town's map marker (Nav.goto place), leaving a building through its exit first (Nav does
    that, one door hop). Returns {ok, ...}. Never teleports."""
    found = await native("Nav.places", contains=area, limit=10)
    places = found.get("places") or []
    if not places:  # Nav.places matches case-sensitively
        places = (await native("Nav.places", contains=area.title(), limit=10)).get("places") or []
    place = next((p for p in places if str(p.get("name") or "").casefold() == area.casefold()), places[0] if places else None)
    if place is None:
        return {"ok": False, "reason": "area-not-found", "area": area,
                "hint": f"no map marker named like {area!r}: nav_places lists them"}
    budget = max(15, min(240, deadline - time.monotonic() - 25))
    walk = await flows.walk_to_goal(native, manager, {"place": place.get("location") or place["name"]}, budget, run=True,
                                    on_combat=on_combat)
    if flows.combat_stopped(walk):
        return {"ok": False, "reason": "combat", "area": place.get("name"), "combat": await flows.combat_report(native),
                "hint": COMBAT_HINT}
    if not walk.get("ok"):
        return {"ok": False, "reason": "area-walk-failed", "area": place.get("name"), "walk": walk.get("reason"),
                "hint": f"nav_goto goal={{\"place\": \"{place.get('name')}\"}} yourself, then call go_to_location again"}
    return {"ok": True, "area": place.get("name"), "elapsedS": round(budget, 1)}


async def go_to_location_impl(native, manager, name, timeout_s, hops, enter, area=None, on_combat="stop"):
    deadline = time.monotonic() + timeout_s
    result = {"ok": False, "name": name, "steps": []}
    me = await native("Player.state")
    if cell_matches(name, me.get("cell")):
        return {**result, "ok": True, "reason": "already-there", "cell": me.get("cell")}
    name, area = split_area(name, area)
    routed = False
    for hop in range(hops):
        if time.monotonic() >= deadline:
            result["reason"] = "timeout"
            break
        doors = await scan_doors(native)
        door = best_door(doors, name)
        here = (await native("Player.state")).get("cell") or {}
        step = {"cell": here.get("name") or here.get("editorID"), "doorsSeen": len(doors)}
        result["steps"].append(step)
        if door:
            step.update(door=door["door"], leadsTo=door["dest"].get("cell"), distance=door.get("distance"))
            if not enter:
                result.update(ok=True, reason="found", door=door["door"], leadsTo=door["dest"],
                              pos=door.get("pos"), cell=here)
                return result
            entered = await take_door(native, manager, door["door"], deadline, on_combat)
            step["entered"] = {k: entered.get(k) for k in ("ok", "via", "walkFailed", "distanceAfterWalk", "reason")}
            if not entered["ok"]:
                result.update(reason=entered["reason"], hint=entered.get("hint"), **({"combat": entered["combat"]} if entered.get("combat") else {}))
                return result
            cell = entered.get("cell") or {}
            result.update(ok=True, reason="arrived", cell=cell, pos=entered.get("pos"))
            if entered.get("via") == "teleport":
                # the walk was stuck (a closed gate, an obstacle): the player was put on the door. Say so loudly.
                result["teleported"] = True
                result["teleportNote"] = (f"the walk to the door failed ({entered.get('walkFailed')}): the player was "
                                          "teleported onto it. Log this as a relocation in a report")
            here = f"{cell.get('name') or ''} {cell.get('editorID') or ''}".casefold()
            if ladder_note := next((note for key, note in LADDER_NOTES.items() if key in here), None):
                result["ladderNote"] = ladder_note
            if not cell_matches(name, cell):
                result["note"] = f"arrived in {cell.get('name') or cell.get('editorID')!r}, a close match for {name!r}"
            return result
        if area and not routed and enter and not name_in_area(here, area):
            # the place is in another town: walk to that town's exterior first, then look for the door there
            routed = True
            deadline = max(deadline, time.monotonic() + 150)  # a town-to-town walk needs more than the default 90 s
            step["routeThrough"] = area
            moved = await go_to_area(native, manager, area, deadline, on_combat)
            step["areaTrip"] = {k: v for k, v in moved.items() if k != "hint"}
            if not moved["ok"]:
                result.update(reason=moved["reason"], hint=moved.get("hint"), **({"combat": moved["combat"]} if moved.get("combat") else {}))
                return result
            continue
        # nothing here leads there: from inside a building, leave by the exit door and look again
        exits = [d for d in doors if d["dest"].get("interior") is False]
        if not here.get("interior") or not exits:
            result["doorsSeen"] = summarize(doors)
            result["reason"] = "no-door-found"
            result["hint"] = (f"no load door within 20000 units of here leads to {name!r}. doorsSeen lists where the "
                              "doors lead; go to the area that holds the place (travel_to_npc, nav_goto) and call "
                              "again, or use center_on_cell if you know the cell editor ID")
            return result
        step["exit"] = exits[0]["door"]
        left = await take_door(native, manager, exits[0]["door"], deadline, on_combat)
        if not left["ok"]:
            result.update(reason=left["reason"], hint=left.get("hint"), **({"combat": left["combat"]} if left.get("combat") else {}))
            return result
    result.setdefault("reason", "too-many-hops")
    return result


def register(mcp, native, manager):
    @mcp.tool()
    async def find_door(name: str, radius: float = 20000) -> str:
        """List the load doors around the player whose destination matches `name` (a cell name or editor ID,
        a location name, or the door's own name; case-insensitive, partial words ok), best match first, each with
        what it leads to and its distance. Moves nothing. Use it to learn which door goes to the Hall of
        Attainment before walking; go_to_location does the walk too."""
        doors = await scan_doors(native, min(20000, max(100, radius)))
        scored = sorted(((name_matches(name, d["dest"], d.get("name")), d) for d in doors),
                        key=lambda s: (-s[0], s[1].get("distance") or 0))
        found = [{"door": d["door"], "name": d.get("name"), "leadsTo": d["dest"].get("cell"),
                  "cellEditorID": d["dest"].get("cellEditorID"), "interior": d["dest"].get("interior"),
                  "distance": d.get("distance"), "pos": d.get("pos"), "match": score} for score, d in scored if score]
        out = {"ok": bool(found), "name": name, "doors": found, "doorsSeen": len(doors)}
        if not found:
            out["leadsToSeen"] = summarize(doors)
            out["hint"] = "no door here leads there; go_to_location also leaves a building and looks again"
        return dumps(out)

    @mcp.tool()
    async def go_to_location(name: str, timeout_s: float = 90, hops: int = 3, enter: bool = True,
                             area: str | None = None, on_combat: str = "report") -> str:
        """Go to a named place through doors: resolves `name` (an interior such as "Hall of Attainment", a cell
        editor ID or a location name) to the load door near the player that leads there, walks to it (teleports
        onto a door the walk cannot reach), activates it and waits for the new cell to be playable. When no door
        here leads there and the player is inside a building, it leaves by the exit door and looks again (up to
        `hops`). enter=false only reports the door. Fails within timeout_s (1-300) with the step it got stuck
        on, the doors it saw and the next thing to try. Never teleports across the map.
        An interior in ANOTHER town (Frozen Hearth is in Winterhold): when no door within reach leads there,
        it walks to that town through the exterior (Nav.goto place, from a building via its exit), then finds the
        door there. The town comes from area="Winterhold", from a name like "Frozen Hearth in Winterhold" or from
        a built-in list of well-known vanilla inns and palaces; unknown place elsewhere: pass area. The
        budget is extended to at least 150 s from the moment the walk starts.
        Combat: on_combat="report" (default) stops the walk when a fight starts and returns reason=combat with
        `combat` (the hostiles, nearest first, and your health): nothing is teleported past the fight, you decide
        (combat_fight, flee, call again). "fight" fights the nearest enemy and carries on, "pause" waits until the
        fight is over, "ignore" walks on."""
        if not 1 <= timeout_s <= 300 or not 1 <= hops <= 5:
            raise GameError("timeout_s is 1-300 and hops 1-5")
        if on_combat not in ("report", "fight", "pause", "ignore"):
            raise GameError("on_combat is report, fight, pause or ignore")
        policy = "stop" if on_combat == "report" else on_combat
        return dumps(await go_to_location_impl(native, manager, name, timeout_s, hops, enter, area, policy))
