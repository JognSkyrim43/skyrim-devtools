"""Tools that fold a common multi-call playtest sequence into one call.

Each tool replaces a chain an agent otherwise drives one round trip at a time: finding an NPC, walking up,
opening the conversation and picking topics (`talk_to`), or setting a stage and polling the quest until its
stage and objectives match (`quest_check`). They return structured state, so no screenshot is needed to see
what happened, and report a mismatch as `ok: false` with the state found instead of raising.
"""

import asyncio
import difflib
import json
import math
import re
import time
from contextlib import suppress

from .manager import GameError, input_ready
from .modtest import HEX_ID
from .playtest import ref_id

APPROACH_DISTANCE = 400.0
SEARCH_RADIUS = 6000
START_ATTEMPTS = 3
SHOWN_STATES = {"displayed", "completedDisplayed", "failedDisplayed"}


ANY_STORY = "*"


def story_filter(value):
    """wait_for_story arrives as a story id (str), a bool or an int (agents pass true / 1 for "any story"). Returns
    None when off (None, False, 0, "", "false"), ANY_STORY for true / 1 / "true" / "any", else the story id."""
    if value is None or value is False:
        return None
    if value is True:
        return ANY_STORY
    if isinstance(value, int):
        return ANY_STORY if value == 1 else None if value == 0 else str(value)
    text = str(value).strip()
    if text.casefold() in {"", "false", "no", "off", "0", "none"}:
        return None
    if text.casefold() in {"true", "yes", "on", "1", "any", "*"}:
        return ANY_STORY
    return text


def goal_dict(goal):
    """nav_goto goal as a dict; a string is a placed ref id (hex, optional 0x) or a JSON object."""
    if isinstance(goal, dict):
        return goal
    if isinstance(goal, str):
        text = goal.strip()
        if text.startswith("{"):
            try:
                value = json.loads(text)
            except ValueError:
                value = None
            if isinstance(value, dict):
                return value
        if re.fullmatch(r"(?:0[xX])?[0-9A-Fa-f]{1,8}", text):
            return {"refID": text}
    raise GameError('goal is an object like {"refID": "0001A2B3"} or a placed reference id string')


def dumps(value):
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def hud_cursor(manager, state):
    return {"session": manager.session_id, "loadEpoch": state["loadEpoch"], "seq": state["cursor"]}


def spoken(lines):
    return [{"speaker": line.get("speaker"), "text": line.get("text")} for line in lines or []]


def topic_texts(state):
    return [topic.get("text") for topic in (state or {}).get("topics") or []]


VN_TOPIC = re.compile(r"\[\s*vn\s*\]", re.IGNORECASE)


def shown_topics(state):
    """[(index, text)] of the topics on screen in a Dialogue.state reply."""
    return [(topic.get("index", i), str(topic.get("text") or ""))
            for i, topic in enumerate((state or {}).get("topics") or []) if isinstance(topic, dict)]


def topic_present(state, wanted):
    """True when some topic on screen holds `wanted` (case-insensitive substring). Pure."""
    wanted = str(wanted).casefold().strip()
    return any(wanted in text.casefold() for _, text in shown_topics(state))


def resolve_topic(state, wanted):
    """Which topic `wanted` means: an exact text (case-insensitive) first, then the one clearly best substring
    match. Returns {"index", "text", "how"} ("exact" | "unique" | "best"), {"ambiguous": [{"index", "text"}...]} when several
    match about equally, or None when none holds it (the caller passes the text on unchanged). Pure, for tests."""
    wanted = str(wanted).casefold().strip()
    topics = shown_topics(state)
    exact = [(i, t) for i, t in topics if t.casefold().strip() == wanted]
    if len(exact) == 1:
        return {"index": exact[0][0], "text": exact[0][1], "how": "exact"}
    pool = exact or [(i, t) for i, t in topics if wanted in t.casefold()]
    if not pool:
        return None
    if len(pool) == 1:
        return {"index": pool[0][0], "text": pool[0][1], "how": "unique"}
    scored = sorted(((difflib.SequenceMatcher(None, wanted, t.casefold()).ratio(), i, t) for i, t in pool), reverse=True)
    if scored[0][0] - scored[1][0] >= 0.2:
        return {"index": scored[0][1], "text": scored[0][2], "how": "best"}
    return {"ambiguous": [{"index": i, "text": t} for _, i, t in scored]}


async def reopen_conversation(manager, native, ref_id, name=None, skip=True, timeout_ms=None):
    """Close the dialogue menu and talk to the actor again (a first talk often opens a random vanilla greeting branch
    without the [VN] topic). Returns the new Dialogue.state, or None when it would not reopen."""
    with suppress(GameError):
        await native("Dialogue.close")
    await asyncio.sleep(0.6)
    started = await open_dialogue(manager, native, ref_id, allow_scene=True, name=name)
    if not started.get("opened"):
        return None
    state = await native("Dialogue.state")
    return await native("Dialogue.waitIdle", timeoutMs=timeout_ms, skip=skip, since=state.get("cursor"))


def pick_actor(refs, npc):
    """The actor a name or reference id means: an exact name before a partial one, the nearest first."""
    if HEX_ID.fullmatch(npc):
        wanted = npc.replace("0x", "").upper()
        return next((r for r in refs if (r.get("refID") or "").upper() == wanted), {"refID": wanted})
    name = npc.lower()
    living = [r for r in refs if not r.get("dead")]
    exact = [r for r in living if (r.get("name") or "").lower() == name]
    partial = [r for r in living if name in (r.get("name") or "").lower()]
    return (exact or partial or [None])[0]


async def resolve_actor(native, manager, npc):
    """Pin a name to a placed NPC before moving anyone. Report ambiguous remote matches."""
    npc = npc.strip()
    if not npc:
        raise GameError("npc needs a name or placed reference ID")
    if manager.has_method("World.findActors"):
        if form := ref_id(npc):
            try:
                target = await native("Ref.get", refID=form)
            except GameError as error:
                if error.rpc_code != -32010:
                    raise
                target = None
            if target and target.get("type") == "actor" and form != "00000014":
                return target, {}
            return None, {"reason": "npc-not-found"}
        found = (await native("World.findActors", name=npc))["refs"]
        if not found:
            return None, {"reason": "npc-not-found"}
        rank = (found[0]["exact"], found[0]["loaded"])
        matches = [actor for actor in found if (actor["exact"], actor["loaded"]) == rank]
        if len(matches) > 1 and not rank[1]:
            return None, {"reason": "ambiguous-npc", "candidates": matches}
        return found[0], {}
    nearby = await native("World.nearby", radius=SEARCH_RADIUS, types=["actor"], limit=200)
    refs = nearby if isinstance(nearby, list) else nearby["refs"]
    return pick_actor(refs, npc), {
        "reason": "npc-not-found",
        "nearbyActors": sorted({r["name"] for r in refs if r.get("name") and not r.get("dead")})[:40],
    }


NAV_BUSY = -32009


async def clear_nav(native):
    """Cancel whatever navigation or scripted walk the plugin holds, with or without its id, and let go of the
    movement keys. Returns True when none is left. A tool that starts a navigation calls this on every exit, so a
    later nav_goto never meets "A navigation is running"."""
    left = None
    for _ in range(3):
        try:
            nav = await native("Nav.status", retry_on_disconnect=False)
        except GameError:
            return False
        left = bool(nav.get("active"))
        if not left:
            break
        with suppress(GameError):
            await native("Nav.cancel", id=(nav.get("nav") or {}).get("id"), retry_on_disconnect=False)
        with suppress(GameError):
            await native("Nav.cancel", retry_on_disconnect=False)
        await asyncio.sleep(0.15)
    if left is not False:
        with suppress(GameError):
            await native("Nav.cancel", retry_on_disconnect=False)
    for method in ("Move.stop", "Input.releaseAll"):
        with suppress(GameError):
            await native(method, retry_on_disconnect=False)
    return left is False


FOLLOW_WHY = {
    "dialogue": "a conversation opened (speaker {speaker}): answer it, then follow_npc again",
    "scene-started": "the NPC entered a scene ({scene})",
    "combat": "you or the NPC entered combat",
    "menu": "a message box or menu opened (check snapshot)",
    "lost": "the NPC left and no path to them followed",
    "timeout": "timeout_s ran out ({seconds} s) with the NPC still leading",
    "session-changed": "the game session changed (restart or reload)",
    "error": "a call failed (see error)",
}


def quest_event_is(event, quest):
    """A questStage event's `quest` (a form summary or an id string) against an editor id, name or hex id."""
    value = event.get("quest")
    names = [value] if not isinstance(value, dict) else [value.get(k) for k in ("editorID", "name", "formID", "id")]
    return any(str(n).casefold().replace("0x", "") == quest.casefold().replace("0x", "") for n in names if n)


class IdleTracker:
    """How long a followed NPC has stood still. Still = within `radius` units of the spot where they paused, however
    long the steps in between; a quest stage change (the tour moving on, a scene advancing) restarts the clock,
    because an NPC who waits for the player while the quest is still progressing is not finished."""

    def __init__(self, radius=60.0):
        self.radius = radius
        self.anchor = None
        self.since = None

    def update(self, pos, now, stage_changed=False):
        """Feed the NPC's position; returns the seconds they have been idle (0 while moving or after a stage change)."""
        if pos is None:
            return 0.0
        if self.anchor is None or math.dist(pos, self.anchor) > self.radius or stage_changed:
            self.anchor, self.since = pos, now
            return 0.0
        return now - self.since


async def start_nav(native, **params):
    """Nav.goto that heals a stale navigation: on "a navigation is running" (or a scripted walk holding the
    player) it cancels that and starts again once. Raises with the next step when it still cannot start."""
    try:
        return await native("Nav.goto", retry_on_disconnect=False, **params)
    except GameError as error:
        if error.rpc_code != NAV_BUSY:
            raise
        first = str(error)
    if not await clear_nav(native):
        raise GameError(f"{first}; the old navigation could not be cancelled. Call nav_cancel, then nav_status; "
                        "if it stays active, game_stop and game_start.")
    return await native("Nav.goto", retry_on_disconnect=False, **params)


def combat_stopped(walk):
    """True when a walk_to_goal result ended because combat interrupted it."""
    nav = walk.get("navigation") or {}
    blob = " ".join(str(x) for x in (walk.get("reason"), nav.get("reason"), nav.get("error"), nav.get("interruption")) if x)
    return not walk.get("ok") and "combat" in blob.casefold()


async def combat_report(native, radius=3000):
    """Who is fighting the player right now: the hostiles (nearest first), player health, for a reply that hands the
    decision to the caller (combat_fight, flee, or go on)."""
    out = {}
    with suppress(GameError):
        state = await native("Combat.state", radius=radius, limit=5)
        out["hostiles"] = [{k: h.get(k) for k in ("refID", "name", "distance", "level", "targetsPlayer") if k in h}
                           | {"healthPct": (h.get("health") or {}).get("pct")} for h in state.get("hostiles", [])]
        out["hostileTotal"] = state.get("hostileTotal")
        out["playerHealthPct"] = ((state.get("player") or {}).get("health") or {}).get("pct")
    return out


async def walk_to_goal(native, manager, goal, timeout_s, *, load_epoch=None, route="local", activate=False, run=False,
                       on_combat="stop"):
    """Walk a reference or cell goal through load doors via Nav.goto and cancel on interruption. on_combat is the
    Nav.goto policy (stop = end the walk with a combat reason, see combat_stopped; fight, pause, ignore)."""
    session = manager.session_id
    deadline = time.monotonic() + timeout_s
    trip = await start_nav(native, goal=goal, route=route, run=run, onCombat=on_combat,
                           onDialogue="stop", onMessageBox="stop", onMenu="stop", timeoutS=timeout_s,
                           loadEpoch=load_epoch, activate=True if activate else None)
    status = {}
    try:
        while manager.session_id == session:
            nav = await native("Nav.status", retry_on_disconnect=False)
            if not nav["active"]:
                status = nav.get("last") or {}
                if status.get("id") != trip["id"]:
                    return {"ok": False, "reason": "navigation-replaced"}
                break
            if nav["nav"]["id"] != trip["id"]:
                return {"ok": False, "reason": "navigation-replaced"}
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            await asyncio.sleep(min(0.15, remaining))
    finally:
        if manager.session_id == session and not status:
            await clear_nav(native)
    if manager.session_id != session:
        return {"ok": False, "reason": "session-changed"}
    return {"ok": status.get("state") == "arrived", "id": trip["id"],
            "reason": status.get("reason") or (None if status.get("state") == "arrived" else "travel-timeout"),
            "navigation": status}


def scene_hint(start, name):
    """Turn an actor-in-scene refusal into the scene's name and what to do about it."""
    info = start.get("sceneInfo") or {}
    scene = info.get("editorID") or info.get("formID") or start.get("scene")
    quest = info.get("questEditorID") or info.get("quest")
    where = f"scene {scene}" + (f" of quest {quest} (stage {info.get('questStage')})" if quest else "")
    return (f"{name or 'the NPC'} is held by {where}. The game often still allows talking: pass in_scene=true to "
            "activate anyway, or advance that quest/scene first (quest_get, vanilla_advance, wait_hours).")


def not_found_hint(npc, failure):
    reason = failure.get("reason")
    if reason == "ambiguous-npc":
        names = [f"{c.get('name')} {c.get('refID')} in {(c.get('cell') or {}).get('editorID')}"
                 for c in failure.get("candidates", [])[:6]]
        return f"several unloaded actors match {npc!r}: {'; '.join(names)}. Pass the hex refID of the one you mean."
    return (f"no living, enabled actor named {npc!r} exists in the game data (spelling? a disabled or dead NPC?). "
            "Pass a hex refID instead (quest_targets / quest_get show alias refs), or enable the NPC first.")


FALL_DEPTH = 1200   # units below the landing point that count as having fallen through the world


def teleport_refusal(me, target, plan):
    """Why a teleport onto `target` (a Ref.get reply) must not happen, or None. Refuses a target in another cell (a
    load door's far side: the position belongs to the other cell's coordinates, round J fell to z -5795 there) and one
    with no valid navmesh point (Nav.plan found nothing and the goal is not on the mesh). plan None = unknown, allowed
    when the cells match. Pure, for tests."""
    here = ((me or {}).get("cell") or {}).get("formID")
    there = ((target or {}).get("cell") or {}).get("formID")
    if not (target or {}).get("pos"):
        return "target-has-no-position"
    if here and there and here != there:
        return "target-in-another-cell"
    if not here or not there:
        return "cell-unknown"
    if isinstance(plan, dict) and not plan.get("found") and not plan.get("goalOnMesh"):
        return "no-navmesh-point"
    return None


def plan_unreachable(plan):
    """True when a Nav.plan reply says the goal cannot be walked to from here: nothing found, not complete and the goal
    is not on the mesh (a ladder, trapdoor or cliff in between). Missing/odd replies are NOT unreachable. Pure."""
    return isinstance(plan, dict) and plan.get("found") is False and not plan.get("goalOnMesh")


async def unreachable_goal(native, goal, via=None, route=None):
    """A refusal dict for nav_goto when the goal is a reference in the player's own cell, close by (under 6000 units,
    no waypoints, no global route) and Nav.plan finds no walkable way (round J: the Midden's lower level lies
    across a ladder, the walk went off the edge). None when it may go ahead or anything is unknown."""
    if not isinstance(goal, dict) or not goal.get("refID") or via or route == "global":
        return None
    with suppress(GameError, TimeoutError, KeyError, TypeError):
        me = await native("Player.state")
        target = await native("Ref.get", refID=goal["refID"])
        same = ((me.get("cell") or {}).get("formID") == (target.get("cell") or {}).get("formID"))
        if not same or not me.get("pos") or not target.get("pos") or math.dist(me["pos"], target["pos"]) >= 6000:
            return None
        plan = await native("Nav.plan", refID=goal["refID"])
        if plan_unreachable(plan):
            return {"ok": False, "reason": "no-navmesh-path", "goal": goal,
                    "plan": {k: plan.get(k) for k in ("found", "complete", "goalOnMesh", "note")},
                    "hint": ("no walkable path from here to the goal (a ladder, trapdoor or cliff in between): nothing "
                             "was started. Take the ladder/stairs first (nav_goto its ref with activate), or "
                             "travel_to_ref the goal (a relocation: log it)")}
    return None


async def safe_teleport(native, manager, ref_id, wait_s=15, radius=400):
    """Player.teleport onto a reference, only when teleport_refusal allows it, then undo it when the player fell through
    the world. Returns {ok, reason?, ...}; never leaves the player below the floor."""
    me = await native("Player.state")
    target = await native("Ref.get", refID=ref_id)
    plan = None
    with suppress(GameError):
        plan = await native("Nav.plan", refID=ref_id)
    refusal = teleport_refusal(me, target, plan)
    if refusal:
        return {"ok": False, "reason": f"teleport-refused:{refusal}", "refID": ref_id}
    origin = me.get("pos")
    await native("Player.teleport", refID=ref_id)
    arrived = await wait_near(native, manager, ref_id, wait_s, radius=radius)
    with suppress(GameError):
        after = await native("Player.state")
        floor = target["pos"][2] - FALL_DEPTH
        if after.get("pos") and after["pos"][2] < floor:
            if origin:
                await native("Player.teleport", x=origin[0], y=origin[1], z=origin[2] + 20)
            return {"ok": False, "reason": "teleport-fell", "refID": ref_id, "fellTo": after["pos"][2],
                    "returnedTo": origin}
    return {"ok": bool(arrived.get("ok")), "arrival": arrived, "refID": ref_id}


async def wait_near(native, manager, ref_id, timeout_s, radius=1500):
    """After a teleport onto an actor: wait until the world is loaded and the player is within `radius` of it.
    The cell id from a lookup can be stale (unloaded persistent actors), so position decides, not the cell; an
    NPC's forced greeting opening on arrival counts as arrived."""
    began = time.monotonic()
    deadline = began + max(1, min(180, timeout_s))
    last = {}
    far_since = None
    while time.monotonic() < deadline:
        try:
            snapshot = await manager.call("Events.snapshot", timeout=3, retry_on_disconnect=False)
            menus = {m.get("name") for m in snapshot.get("menus", [])}
            loaded = snapshot.get("playable") and not snapshot.get("uiBusy") and "Fader Menu" not in menus                 and "Loading Menu" not in menus
            if loaded:
                me = await native("Player.state", retry_on_disconnect=False)
                npc = await native("Ref.get", refID=ref_id, retry_on_disconnect=False)
                if me.get("pos") and npc.get("pos"):
                    last = {"distance": round(math.dist(me["pos"], npc["pos"])), "cell": me.get("cell")}
                    if last["distance"] <= radius:
                        return {"ok": True, "arrived": True, **last, "dialogueOpen": "Dialogue Menu" in menus,
                                "waitedMs": round((time.monotonic() - began) * 1000)}
                    # The world is loaded and the player is still far from the reference: an unloaded actor
                    # reports the spot it was saved at, not where it walked to. Waiting longer does not help.
                    far_since = far_since or time.monotonic()
                    if time.monotonic() - far_since >= 3:
                        return {"ok": False, "arrived": False, "reason": "npc-not-here", **last,
                                "waitedMs": round((time.monotonic() - began) * 1000)}
        except TimeoutError:
            pass
        except GameError as error:
            if error.rpc_code not in (-32004, -32008):
                raise
        await asyncio.sleep(0.25)
    return {"ok": False, "arrived": False, "reason": "destination-not-ready", **last,
            "waitedMs": round((time.monotonic() - began) * 1000)}


async def teleport_near(native, manager, target, offset, timeout_s, close_greeting=True):
    """Teleport next to an actor (any cell), then step back `offset` units and face them; close a forced greeting."""
    before = None
    with suppress(GameError):
        before = (await native("Player.state")).get("pos")
    result = await native("Player.teleport", refID=target["refID"], retry_on_disconnect=False)
    arrival = await wait_near(native, manager, target["refID"], timeout_s)
    result["arrival"] = arrival
    if not arrival["ok"]:
        if arrival.get("reason") == "npc-not-here":
            return {"ok": False, "reason": "npc-not-here", **result,
                    "hint": ("the teleport landed %s units from the NPC: an NPC in an unloaded cell is not where "
                             "its saved position says. Walk in through the cell's door instead: talk_to travel=walk, "
                             "or nav_nearby kind=door + travel_to_ref <door> and then talk_to again" % arrival.get("distance"))}
        return {"ok": False, "reason": "destination-not-ready", **result,
                "hint": "the teleport did not settle next to the NPC; call snapshot to see the state, then retry"}
    npc = await native("Ref.get", refID=target["refID"])
    me = await native("Player.state")
    npc_pos, my_pos = npc.get("pos"), me.get("pos")
    out = {"ok": True, "mode": "teleport"}
    if offset and npc_pos and my_pos:
        # Try the side the player came from first, then the compass points; a spot off a bridge or a ledge makes
        # the player fall, so a landing far below the NPC is undone and the next side tried.
        dirs = []
        if before and math.hypot(before[0] - npc_pos[0], before[1] - npc_pos[1]) > 1:
            length = math.hypot(before[0] - npc_pos[0], before[1] - npc_pos[1])
            dirs.append(((before[0] - npc_pos[0]) / length, (before[1] - npc_pos[1]) / length))
        dirs += [(math.sin(math.radians(a)), math.cos(math.radians(a))) for a in range(0, 360, 45)]
        tried = 0
        for dx, dy in dirs:
            spot = [npc_pos[0] + dx * offset, npc_pos[1] + dy * offset, npc_pos[2] + 20]
            yaw = math.degrees(math.atan2(npc_pos[0] - spot[0], npc_pos[1] - spot[1])) % 360
            await native("Player.teleport", x=spot[0], y=spot[1], z=spot[2], yawDeg=yaw, retry_on_disconnect=False)
            tried += 1
            await asyncio.sleep(0.9)
            me = await native("Player.state")
            if me.get("pos") and me["pos"][2] > npc_pos[2] - 80:
                break
        else:
            # Nowhere around the NPC was safe at that distance: stand on the NPC's spot (collision pushes apart).
            yaw = me.get("rotDeg", {}).get("yaw", 0)
            await native("Player.teleport", x=npc_pos[0], y=npc_pos[1], z=npc_pos[2] + 20, yawDeg=yaw,
                         retry_on_disconnect=False)
            await asyncio.sleep(0.6)
            me = await native("Player.state")
            out["offsetUnsafe"] = True
        out["spotsTried"] = tried
    out.update(player={k: me.get(k) for k in ("cell", "pos")},
               distance=round(math.dist(npc_pos, me["pos"])) if npc_pos and me.get("pos") else None)
    await asyncio.sleep(0.4)
    state = await native("Dialogue.state")
    if state.get("open"):
        out["greetingOpened"] = True
        if close_greeting:
            closed = await native("Dialogue.close")
            out["greetingClosed"] = not closed.get("open")
    return out


async def enter_cell(native, manager, cell, timeout_s):
    """coc to a cell (a DescribeCell dict) so the actors and references in it load at their real positions."""
    editor = (cell or {}).get("editorID")
    if not editor or not re.fullmatch(r"[A-Za-z0-9_]{1,128}", editor):
        return {"ok": False, "reason": "cell-has-no-editor-id", "cell": cell}
    result = await manager.call("World.centerOnCell", timeout=185, retry_on_disconnect=False, cell=editor)
    arrival = await wait_for_arrival(manager, result.get("destination") or cell, editor, timeout_s)
    return {"ok": bool(arrival.get("arrived")), "cell": editor, "reason": arrival.get("reason")}


async def teleport_near_interior(native, manager, target, offset, timeout_s, close_greeting):
    """Load the destination before sampling the NPC, then use a point on their floor."""
    ref_id = target["refID"]
    me = await native("Player.state")
    cell_id = target["cell"].get("formID")
    out = {"ok": False, "mode": "teleport"}
    if not cell_id or (me.get("cell") or {}).get("formID") != cell_id:
        entered = await enter_cell(native, manager, target["cell"], timeout_s)
        if entered.get("reason") == "cell-has-no-editor-id" and cell_id:
            # Enter unnamed interiors by reference, then still verify the live actor and actual landing.
            await native("Player.teleport", refID=ref_id, retry_on_disconnect=False)
            arrival = await wait_for_arrival(manager, target["cell"], None, timeout_s)
            entered = {"ok": bool(arrival.get("arrived")), "cell": cell_id, "reason": arrival.get("reason")}
        out["enteredCell"] = entered
        if not entered["ok"]:
            return {**out, "reason": "cell-entry-failed"}
        me = await native("Player.state")
    npc = await native("Ref.get", refID=ref_id)
    if not npc.get("loaded") or (npc.get("cell") or {}).get("formID") != (me.get("cell") or {}).get("formID"):
        return {**out, "reason": "npc-not-here", "npcCell": npc.get("cell"), "playerCell": me.get("cell")}
    pos = npc["pos"]
    epoch = (await manager.call("Events.snapshot")).get("loadEpoch")
    # Limit the standoff indoors and look for a reachable navmesh point on the same floor.
    # A raw XY offset can land through a wall or on the far side of a railing.
    heading = math.atan2(me["pos"][0] - pos[0], me["pos"][1] - pos[1])
    distance = min(150, offset)
    for radius in dict.fromkeys((distance, min(distance, 64), 0)):
        for turn in ((0, 90, -90, 180) if radius else (0,)):
            angle = heading + math.radians(turn)
            x, y = pos[0] + radius * math.sin(angle), pos[1] + radius * math.cos(angle)
            plan = await native("Nav.plan", x=x, y=y, z=pos[2], loadEpoch=epoch, **{"from": pos})
            if not (plan.get("complete") and plan.get("goalOnMesh") and plan.get("points")):
                continue
            floor = plan.get("goalLevelZ")
            if floor is None or abs(floor - pos[2]) > 60 or plan.get("length", 0) > radius * 2 + 30:
                continue
            x, y, _ = plan["points"][-1]
            yaw = math.degrees(math.atan2(pos[0] - x, pos[1] - y)) % 360
            await native("Player.teleport", x=x, y=y, z=floor + 20, yawDeg=yaw, loadEpoch=epoch, retry_on_disconnect=False)
            await asyncio.sleep(0.4)
            me = await native("Player.state")
            npc = await native("Ref.get", refID=ref_id)
            gap = math.dist(me["pos"], npc["pos"])
            out.update(distance=round(gap), player={k: me.get(k) for k in ("cell", "pos")})
            if (npc.get("loaded") and me.get("cell") == npc.get("cell") and
                    gap <= max(96, distance + 35) and abs(me["pos"][2] - npc["pos"][2]) <= 65):
                out["ok"] = True
                greeting = await native("Dialogue.state")
                if greeting.get("open"):
                    out["greetingOpened"] = True
                    if close_greeting:
                        out["greetingClosed"] = not (await native("Dialogue.close")).get("open")
                return out
    return {**out, "reason": "no-nearby-landing"}


async def teleport_near_resolved(native, manager, target, offset, timeout_s, close_greeting=True):
    """teleport_near, and when the NPC is not where its saved position says (npc-not-here: its cell was not loaded)
    go to the NPC's cell first, look the NPC up again at its loaded position and teleport once more."""
    if (target.get("cell") or {}).get("interior") and manager.has_method("Nav.plan"):
        return await teleport_near_interior(native, manager, target, offset, timeout_s, close_greeting)
    trip = await teleport_near(native, manager, target, offset, timeout_s, close_greeting)
    if trip.get("reason") != "npc-not-here":
        return trip
    entered = await enter_cell(native, manager, target.get("cell"), timeout_s)
    if not entered["ok"]:
        return {**trip, "enteredCell": entered}
    again = await refresh_target(native, manager, target)
    retry = await teleport_near(native, manager, again, offset, timeout_s, close_greeting)
    retry["enteredCell"] = entered
    if not retry.get("ok"):
        retry["hint"] = ("went to the NPC's cell (%s) and the NPC is still not there: it is somewhere else now "
                         "(a travelling or scheduled NPC). Look it up with travel_to_npc / quest_targets, or wait." %
                         entered["cell"])
    return retry


def quest_goal_summary(reply, wanted):
    """The quests a Quest.targets reply names, for an explicit quest choice: (editor-or-form id, first entry per
    quest). A wanted text that is not an editor id or form id can match several quests; the caller refuses then."""
    seen = {}
    for entry in reply.get("targets", []):
        seen.setdefault(entry.get("quest") or entry.get("formID"), entry)
    return seen


async def pin_quest_goal(native, goal, quest=None):
    """For a questTarget goal: resolve which quest and alias the compass walk will use and pin the goal to that quest's
    editor id, so it never follows another running quest. Returns (goal, info); info says quest, objective, alias."""
    if "questTarget" not in goal and not quest:
        return goal, None
    if quest and set(goal) - {"questTarget", "radius", "trackedOnly"}:
        raise GameError("quest applies to a questTarget goal, not to refID/cell/place goals")
    wanted = (quest or goal.get("questTarget") or "")
    wanted = wanted.strip() if isinstance(wanted, str) else ""
    try:
        reply = await native("Quest.targets", quest=wanted or None, limit=50)
    except GameError as error:
        if error.rpc_code == -32010 and wanted:
            raise GameError(f"no quest matches {wanted!r}: pass the quest's editor id or hex form id "
                            "(quest_active / quest_find list them)") from error
        raise
    found = quest_goal_summary(reply, wanted)
    if not found:
        raise GameError("no quest marker to walk to" + (f" for {wanted!r}" if wanted else "") +
                        ": quest_targets shows what the compass points at")
    if not wanted:
        first = next(iter(found.values()))
        info = {"implicit": True, "quest": first.get("quest"), "alias": first.get("alias"),
                "objective": first.get("objective"), "text": first.get("text"),
                "otherQuests": [q for q in found if q != first.get("quest")][:8]}
        if info["otherQuests"]:
            info["hint"] = ("questTarget \"\" takes the first running quest (the tracked one first); pass quest=<editor id> "
                            "to choose")
        return goal, info
    if len(found) > 1:
        raise GameError(f"{wanted!r} matches {len(found)} quests ({', '.join(map(str, found))}): "
                        "pass the editor id or hex form id of one")
    key, entry = next(iter(found.items()))
    info = {"quest": entry.get("quest"), "formID": entry.get("formID"), "alias": entry.get("alias"),
            "objective": entry.get("objective"), "text": entry.get("text")}
    return {**goal, "questTarget": key}, info


async def door_to_cell(native, cell, radius=8000, limit=40):
    """The load door near the player that leads into `cell` (a DescribeCell dict). Returns (door ref id, scanned),
    door None when no nearby door leads there; scanned lists what the doors lead to, for the error hint."""
    wanted = {str(v).casefold() for v in ((cell or {}).get("editorID"), (cell or {}).get("name")) if v}
    scanned = []
    if not wanted:
        return None, scanned
    nearby = await native("Nav.nearby", radius=radius, kind="door", limit=200)
    doors = [r for r in nearby.get("refs", []) if r.get("loadDoor")]
    for door in doors[:limit]:
        try:
            info = await native("Ref.get", refID=door["refID"])
        except GameError:
            continue
        dest = info.get("destination") or {}
        leads = dest.get("cellEditorID") or dest.get("cell")
        scanned.append({"door": door["refID"], "name": door.get("name"), "leadsTo": leads,
                        "distance": door.get("distance")})
        if {str(dest.get("cellEditorID") or "").casefold(), str(dest.get("cell") or "").casefold()} & wanted:
            return door["refID"], scanned
    return None, scanned


async def refresh_target(native, manager, target):
    """The same actor looked up again (its cell and loaded state change after the player enters its cell)."""
    again, _ = await resolve_actor(native, manager, target["refID"])
    return again or target


def is_speaker(speaker, ref_id, name):
    """Whether Dialogue.state's speaker ({name, refId}) is this actor: the reference id decides when both have one."""
    if isinstance(speaker, dict):
        if speaker.get("refId") and ref_id:
            return speaker["refId"].upper().lstrip("0") == str(ref_id).upper().replace("0X", "").lstrip("0")
        speaker = speaker.get("name")
    return bool(speaker) and bool(name) and str(speaker).lower() == name.lower()


def objective_failures(objectives, expected):
    """Expected objectives ({index?, text?, state?}) that no objective of the quest satisfies."""
    failures = []
    for want in expected or []:
        if not isinstance(want, dict) or not ({"index", "text"} & set(want)):
            raise GameError("each expected objective needs an index or a text (and optionally a state)")
        matches = [o for o in objectives
                   if ("index" not in want or o.get("index") == want["index"]) and
                   ("text" not in want or str(want["text"]).lower() in (o.get("text") or "").lower())]
        state = want.get("state")
        if state == "shown":
            good = [o for o in matches if o.get("state") in SHOWN_STATES]
        else:
            good = [o for o in matches if state is None or o.get("state") == state]
        if not good:
            found = [{"index": o.get("index"), "state": o.get("state")} for o in matches]
            failures.append({"objective": want, "found": found or "no such objective"})
    return failures


def quest_failures(quest, stage=None, min_stage=None, status=None, objectives=None):
    failures = []
    if stage is not None and quest.get("stage") != stage:
        failures.append({"stage": quest.get("stage"), "expected": stage})
    if min_stage is not None and (quest.get("stage") or 0) < min_stage:
        failures.append({"stage": quest.get("stage"), "expectedAtLeast": min_stage})
    if status is not None and quest.get("status") != status:
        failures.append({"status": quest.get("status"), "expected": status})
    return failures + objective_failures(quest.get("objectives") or [], objectives)


async def wait_for_arrival(manager, destination, editor_id, timeout_s, target_pos=None, tolerance=0, epoch=None):
    """Wait for the actual destination and usable world input after an engine move. With `epoch` (the loadEpoch
    before the move), a save load that happens meanwhile ends the wait with reason save-reloaded."""
    began = time.monotonic()
    deadline = began + max(0, min(180, timeout_s))
    state = {}
    while True:
        try:
            budget = max(0.1, min(3, deadline - time.monotonic()))
            player = await manager.call("Player.state", timeout=budget, retry_on_disconnect=False)
            state = {key: player.get(key) for key in ("cell", "worldspace", "pos")}
            current = state["cell"] or {}
            if destination.get("formID"):
                in_cell = current.get("formID") == destination["formID"]
            else:
                in_cell = bool(editor_id) and (current.get("editorID") or "").casefold() == editor_id.casefold()
            position_ok = target_pos is None or (
                state["pos"] is not None and math.dist(target_pos, state["pos"]) <= tolerance)
            if epoch is not None:
                seen = (await manager.call("Events.snapshot", timeout=budget, retry_on_disconnect=False)).get("loadEpoch")
                if seen is not None and seen != epoch:
                    return {"ok": False, "arrived": False, "reason": "save-reloaded", "player": state,
                            "loadEpochBefore": epoch, "loadEpochAfter": seen,
                            "hint": reload_hint(),
                            "waitedMs": round((time.monotonic() - began) * 1000)}
            if in_cell and position_ok:
                snapshot = await manager.call("Events.snapshot", timeout=budget, retry_on_disconnect=False)
                if input_ready(snapshot):
                    return {"ok": True, "arrived": True, "player": state,
                            "waitedMs": round((time.monotonic() - began) * 1000)}
        except TimeoutError:
            pass
        except GameError as error:
            if error.rpc_code not in (-32004, -32008):
                raise
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return {"ok": False, "arrived": False, "reason": "destination-not-ready", "player": state,
                    "waitedMs": round((time.monotonic() - began) * 1000)}
        await asyncio.sleep(min(0.2, remaining))


def reload_hint():
    return ("the game loaded a save while moving (not this tool: Skyrim reloads the last save when the player dies, "
            "e.g. by falling through unloaded ground after a teleport into a cell that is not ready). Game time, "
            "quest stages and scene state went back to that save: check player_state and quest_get before going "
            "on. Reach far places through doors (go_to_location), travel_to_npc mode=walk, or center_on_cell.")


async def far_exterior_refusal(native, target):
    """Why a teleport onto `target` (a Ref.get reply) is refused, or None. A reference in an exterior of another
    worldspace whose cell is not loaded has no ground yet: the player drops and dies, and Skyrim then reloads the
    last save. Interiors are fine (their floors load with the cell) and so is anything in the loaded world."""
    cell = target.get("cell") or {}
    if cell.get("interior") or target.get("sameSpace") is not False or target.get("loaded"):
        return None
    return {"ok": False, "arrived": False, "reason": "far-exterior-target", "refID": target.get("refID"),
            "cell": cell, "worldspace": target.get("worldspace"),
            "hint": ("refused: this reference is in an exterior that is not loaded (another worldspace or far away), "
                     "where a teleport can drop the player through the ground and make Skyrim reload the save. "
                     "Go through a door (go_to_location name=...), walk (travel_to_npc mode=walk, nav_goto) or "
                     "center_on_cell a nearby interior; pass allow_unloaded=true to teleport anyway.")}


async def actor_readiness(native, ref_id, timeout_s, max_distance=None, allow_scene=False):
    """Wait for a ready actor and stable package across multiple UI samples."""
    timeout_s = max(0, min(timeout_s, 30))
    deadline = time.monotonic() + timeout_s
    ready_since = None
    package = None
    while True:
        state = await native("Dialogue.ready", refID=ref_id, maxDistance=max_distance, allowScene=allow_scene or None)
        ref_id = state.get("refId") or ref_id  # Pin a nearest-actor lookup to its first result.
        now = time.monotonic()
        if state.get("ready"):
            if ready_since is None or package != state.get("package"):
                ready_since = now
            if timeout_s == 0 or now - ready_since >= 0.3:
                return state
        else:
            ready_since = None
            if state.get("reason") in {"not-an-npc", "actor-disabled", "actor-dead"}:
                return state
        package = state.get("package")
        if now >= deadline:
            return {**state, "ready": False, "reason": state.get("reason", "package-not-settled")}
        await asyncio.sleep(min(0.15, deadline - now))


def menu_speaker_is(state, ref_id, name):
    """Whether the open dialogue belongs to this actor. A forced greeting can open the menu before it names a
    speaker; then the speaker of the last subtitle decides."""
    if state.get("speaker"):
        return is_speaker(state["speaker"], ref_id, name)
    line = (state.get("lastLine") or {}).get("speaker")
    return bool(name) and is_speaker(line, None, name)


async def open_dialogue(manager, native, ref_id, ready_timeout_s=5, max_distance=None, initial_state=None,
                        allow_scene=False, name=None):
    """Pin the actor, verify actual menu ownership, and retry transient activation failures once."""
    modern = manager.has_method("Dialogue.ready")
    state = initial_state if initial_state is not None else await native("Dialogue.state")
    if state.get("open"):
        opened = ref_id is None or menu_speaker_is(state, ref_id, name)
        return {"opened": opened, "activated": False, "menuState": state, "refId": ref_id,
                **({} if opened else {"reason": "different-speaker"})}
    result = {}
    for attempt in range(2 if modern else 1):
        if modern:
            ready = await actor_readiness(native, ref_id, ready_timeout_s, max_distance, allow_scene)
            ref_id = ready.get("refId") or ref_id
            if not ready.get("ready"):
                return {**ready, "opened": False, "activated": False, "activationAttempts": attempt}
            options = {"maxDistance": max_distance, "allowScene": allow_scene or None}
        else:
            options = {}
        result = await native("Dialogue.start", refID=ref_id, retry_on_disconnect=False, **options)
        result["activationAttempts"] = attempt + 1
        if result.get("opened"):
            return result
        state = await native("Dialogue.state")
        expected = ref_id or result.get("refId")
        if state.get("open"):
            result["opened"] = bool(expected and menu_speaker_is(state, expected, name))
            if result["opened"]:
                result.pop("reason", None)
            else:
                result["reason"] = "different-speaker"
            break
        if result.get("reason") not in ("activation-rejected", "menu-did-not-open"):
            break
    if not result.get("opened"):
        result.setdefault("reason", "menu-did-not-open" if result.get("activated") else "activation-rejected")
        result["menuState"] = state
    return result


async def wait_for_topic_end(manager, ticket, deadline):
    """Match the engine notification to this click, including silent INFOs with no subtitle."""
    cursor = ticket["eventCursor"]
    while True:
        if ticket["session"] != manager.session_id:
            return {"ok": False, "reason": "session-changed"}
        events, lost = manager.events_since(cursor)
        cursor = manager.event_total
        if lost:
            return {"ok": False, "reason": "event-history-lost", "lost": lost}
        for event in events:
            if event["type"] == "loadGame":
                return {"ok": False, "reason": "save-loaded"}
            if event["type"] != "dialogueTopicEnd":
                continue
            data = event["data"]
            if ((ticket.get("infoId") and ticket["infoId"] == data.get("infoId") or
                 ticket.get("topicId") and ticket["topicId"] == data.get("topicId")) and
                    (data.get("speaker") or {}).get("id") == ticket["speaker"]):
                return {"ok": True, **data}
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return {"ok": False, "reason": "topic-end-timeout"}
        await asyncio.sleep(min(0.1, remaining))


async def reply_after_select(native, picked, skip, timeout_ms=None, start_timeout=6.0):
    """Dialogue.waitIdle for the reply to a topic just picked. Right after the click the menu can still look
    settled (selectable for 300 ms before it), so waitIdle alone may answer at once with no lines. Wait until
    the reply shows (a new line, a phase other than topics, or the menu closed), at most start_timeout."""
    cursor = picked.get("cursor")
    deadline = time.monotonic() + start_timeout
    while time.monotonic() < deadline:
        state = await native("Dialogue.state")
        if (not state.get("open") or state.get("phase") != "topics" or
                (cursor is not None and (state.get("cursor") or 0) > cursor)):
            break
        await asyncio.sleep(0.05)
    return await native("Dialogue.waitIdle", timeoutMs=timeout_ms, skip=skip, since=cursor)


def register(mcp, native, manager, dismiss_popup_sweep):
    async def snapshot_ready(timeout):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                if input_ready(await manager.call("Events.snapshot")):
                    return True
            except GameError:
                pass
            await asyncio.sleep(0.2)
        return False

    @mcp.tool()
    async def talk_to(npc: str, topics: list[str | int] | None = None, approach: bool = True, skip: bool = True,
                      close: bool = False, timeout_ms: int | None = None, dismiss_popups: bool = False,
                      travel_timeout_s: float = 60, travel: str = "auto", in_scene: bool = False,
                      restart: bool = False, retry_vn: bool = True) -> str:
        """Open a conversation by NPC name or placed hex reference and pick topics in one call. Exact
        names win. With approach=true, walks through load doors when the NPC is in a different space
        and approaches NPCs farther than 400 units. `topics` are topic texts to pick in order
        (case-insensitive; an exact text wins over a partial one). skip=true captures each line and skips its
        audio. Returns ok, the NPC, each step's spoken lines, the final status and the topics on screen. A missing
        topic stops the walk with ok=false and the topics that were offered. A conversation already open with this
        NPC is continued; one with someone else is closed first. close=true leaves the conversation at the end.
        dismiss_popups=true first clears supported tutorials and message boxes that offer a cancel action.
        Pass the returned hudCursor to hud_text to read subsequent HUD subtitles and notifications.
        travel: auto (walk through doors, teleport next to the NPC when walking fails), walk, or teleport. NPCs in
        other cells are found by name too. in_scene=true talks to an NPC a vanilla scene holds (the game allows
        it; the refusal otherwise names the scene and quest).
        topics is a path: each entry is a topic text, "Text > Text" (several steps), or an integer (the 0-based
        index of a topic on screen, as dialogue_select). A conversation that is open with this NPC is continued
        where it stands (restart=true closes and reopens it first); the reply's `path` is every topic picked so
        far in this conversation, so after a dialogue_close pass it again as topics to get back to the same place.
        An NPC inside an unloaded interior is reached through the door that leads there, and a failed trip says
        which door to use next.
        retry_vn (default true): when the FIRST topic asked for holds "[VN]" and is not on screen (the first talk often
        opens a random vanilla greeting branch without it: J'zargo, Nirya, Onmund), the conversation is closed and
        opened once more before giving up; the reply says so in `retried`. A topic text is matched exactly first,
        then by the one clearly best partial match; two near-equal matches are refused with the candidates listed.
        The reply has `teleported` true when the player was moved next to the NPC (travel=auto fell back to a
        teleport, or the NPC was farther than 400 units and was reached by teleport)."""
        if not 1 <= travel_timeout_s <= 180:
            raise GameError("travel_timeout_s must be 1 to 180")
        if travel not in ("auto", "walk", "teleport"):
            raise GameError("travel is auto, walk or teleport")
        popups = {}
        if dismiss_popups:
            sweep = await dismiss_popup_sweep()
            popups["popups"] = sweep
            if not sweep["ok"]:
                return dumps({"ok": False, "error": "a popup is blocking dialogue", **popups})
        target, failure = await resolve_actor(native, manager, npc)
        if not target:
            return dumps({"ok": False, "error": f"could not resolve actor {npc!r}", **failure,
                          "hint": not_found_hint(npc, failure), **popups})
        ref_id, name = target["refID"], target.get("name")
        result = {"ok": True, "npc": {"refID": ref_id, "name": name, "distance": target.get("distance")},
                  "steps": [], **popups}

        async def mark_hud():
            if manager.has_method("UI.hudHistory"):
                mark = await native("UI.hudHistory", mark=True)
                result["hudCursor"] = hud_cursor(manager, mark)

        state = await native("Dialogue.state")
        continuing = bool(state.get("open")) and is_speaker(state.get("speaker"), ref_id, name) and not restart
        if state.get("open") and not continuing:
            await native("Dialogue.close")
            state = await native("Dialogue.state")
        if not continuing:
            distance = target.get("distance")
            far = target.get("cell") and (target.get("sameSpace") is False or not target.get("loaded"))
            scanned = []
            if approach and far and travel in ("auto", "walk") and (target.get("cell") or {}).get("interior"):
                # The NPC is inside a cell that is not loaded: walk in through the door that leads there. Walking
                # at the unloaded reference or teleporting onto its stale saved position both fail slowly.
                door, scanned = await door_to_cell(native, target["cell"])
                if door:
                    leg = await walk_to_goal(native, manager, {"refID": door, "radius": 90}, travel_timeout_s,
                                             activate=True)
                    result["viaDoor"] = {"door": door, "ok": leg["ok"], "reason": leg.get("reason")}
                    if leg["ok"]:
                        await snapshot_ready(20)
                        target = await refresh_target(native, manager, target)
                        distance = target.get("distance")
                        far = target.get("cell") and (target.get("sameSpace") is False or not target.get("loaded"))
            if approach and far and travel == "teleport":
                result["travel"] = await teleport_near_resolved(native, manager, target, 150, travel_timeout_s)
                if not result["travel"]["ok"]:
                    return dumps({**result, "ok": False, "error": "could not teleport to the NPC"})
                result["approached"] = True
            elif approach and far:
                result["travel"] = await walk_to_goal(native, manager, {"refID": ref_id, "radius": 150},
                                                      travel_timeout_s)
                if not result["travel"]["ok"] and travel == "auto":
                    result["walkFailed"] = result["travel"]
                    result["travel"] = await teleport_near_resolved(native, manager, target, 150, travel_timeout_s)
                if not result["travel"]["ok"]:
                    failed = result["travel"]
                    hint = failed.get("hint") or "try travel=teleport, or travel_to_ref with a door or marker near the NPC"
                    if scanned:
                        hint += (". No nearby door leads to %s; doors here lead to: %s. Go to the cell that holds that "
                                 "door first (travel_to_ref <door>, activate it), then talk_to again."
                                 % ((target.get("cell") or {}).get("name"),
                                    ", ".join(f"{d['door']} -> {d['leadsTo']}" for d in scanned[:6])))
                    return dumps({**result, "ok": False, "error": "could not travel to NPC", "hint": hint})
                result["approached"] = True
            elif approach and distance is not None and distance > APPROACH_DISTANCE:
                await native("Player.teleport", refID=ref_id)
                result["approached"] = True
                if not await snapshot_ready(15):
                    return dumps({**result, "ok": False, "error": "the world was not playable after moving to the NPC"})
            if manager.has_method("Dialogue.ready"):
                started = await open_dialogue(manager, native, ref_id, allow_scene=in_scene, name=target.get("name"))
            else:
                for attempt in range(START_ATTEMPTS):
                    if attempt:
                        await asyncio.sleep(0.5)
                    started = await native("Dialogue.start", refID=ref_id, retry_on_disconnect=False)
                    if started.get("opened"):
                        break
            if not started.get("opened"):
                failure = {**result, "ok": False, "error": "the conversation did not open", "start": started}
                if started.get("reason") == "actor-in-scene":
                    failure.update(error="the NPC is in a scene", hint=scene_hint(started, name))
                elif started.get("reason") in ("out-of-reach", "different-cell", "actor-unloaded"):
                    failure["hint"] = "pass approach=true (default) or travel=teleport, or travel_to_npc first"
                elif started.get("reason") in ("actor-in-combat",):
                    failure["hint"] = "end the fight first (safety, console stopcombat on the NPC)"
                return dumps(failure)
            state = await native("Dialogue.waitIdle", timeoutMs=timeout_ms, skip=skip, since=state.get("cursor"))
            result["steps"].append({"topic": None, "status": state.get("status"), "lines": spoken(state.get("lines"))})
        elif not state.get("selectable"):
            state = await native("Dialogue.waitIdle", timeoutMs=timeout_ms, skip=skip, since=state.get("cursor"))

        steps = []
        for entry in topics or []:
            if isinstance(entry, str):
                steps.extend(part.strip() for part in entry.split(">") if part.strip())
            else:
                steps.append(entry)
        remembered = getattr(manager, "talk_path", None)
        path = list(remembered["path"]) if continuing and remembered and remembered.get("ref") == ref_id else []
        for index, topic in enumerate(steps):
            if state.get("status", "topics") not in ("topics", None) or not state.get("topics"):
                result.update(ok=False, error=f"no topics to pick {topic!r} from (status {state.get('status')})",
                              hint="the NPC is speaking or the conversation ended: call talk_to again with the "
                                   "remaining topics (the open conversation is continued), or dialogue_state")
                break
            if (retry_vn and index == 0 and not path and isinstance(topic, str) and VN_TOPIC.search(topic)
                    and not topic_present(state, topic) and "retried" not in result):
                again = await reopen_conversation(manager, native, ref_id, name, skip, timeout_ms)
                result["retried"] = {"reason": f"{topic!r} was not on screen at the first talk", "reopened": again is not None,
                                     "topicsBefore": topic_texts(state)}
                if again is not None:
                    state = again
                    result["steps"].append({"topic": None, "status": state.get("status"), "lines": spoken(state.get("lines")),
                                            "retry": True})
            try:
                if index == len(steps) - 1:
                    await mark_hud()
                if isinstance(topic, int):
                    picked = await native("Dialogue.select", index=topic)
                else:
                    chosen = resolve_topic(state, topic)
                    if chosen and chosen.get("ambiguous"):
                        result.update(ok=False, error=f"topic {topic!r} matches several topics: pick one by its exact text or index",
                                      candidates=chosen["ambiguous"],
                                      hint="the conversation stays open; call talk_to again with the exact text or an integer index")
                        break
                    picked = await native("Dialogue.select", index=chosen["index"]) if chosen and chosen["how"] == "best"                         else await native("Dialogue.select", text=topic)
            except GameError as error:
                result.update(ok=False, error=f"topic {topic!r} not picked: {error}",
                              hint="pick one of `topics` below (text or 0-based index); the conversation stays open "
                                   "at this point, so call talk_to again with just the right topic")
                break
            state = await reply_after_select(native, picked, skip, timeout_ms)
            path.append(picked.get("text"))
            result["steps"].append({"topic": picked.get("text"), "status": state.get("status"),
                                    "lines": spoken(state.get("lines"))})
        manager.talk_path = {"ref": ref_id, "path": path}
        travel_info = result.get("travel") or {}
        if travel_info.get("mode") == "teleport" or result.get("walkFailed") or (
                result.get("approached") and "travel" not in result):
            result["teleported"] = True
        result["path"] = path
        result["status"] = state.get("status") or state.get("phase")
        if state.get("submenu"):
            result["submenu"] = state["submenu"]
        result["topics"] = topic_texts(state)
        if "hudCursor" not in result or (close and state.get("open")):
            await mark_hud()
        if close:
            closed = await native("Dialogue.close")
            result["closed"] = not closed.get("open")
            if not result["closed"]:
                result.update(ok=False, error="the conversation did not close")
        return dumps(result)

    @mcp.tool()
    async def follow_npc(npc: str, distance: float = 250, timeout_s: float = 300, idle_s: float = 45,
                         stop_on_dialogue: bool = True, until: str | None = None,
                         end_quest: str | None = None, end_stage: int | None = None) -> str:
        """Follow an NPC who leads (a tour, an escort, Faralda across the bridge) until they arrive or something
        happens. Walks after them through doors, keeping about `distance` units (100-1500) behind, and runs to
        catch up when far behind. An NPC that pauses (waits for you at a tour stop, plays an idle) is kept
        company: while they stand still you close in to about 120 units (a tour that waits for the player to be
        near moves on then) and follow again when they walk on. It stops with npc-stopped only when ALL hold: they
        stayed within 60 units of one spot for idle_s seconds (default 45; 2-300), you are close, and no quest
        stage changed in that time (a stage change restarts the idle clock). Other stops: dialogue (a conversation
        opened, e.g. a forced greeting; speaker named), scene-started (they entered a scene; scene and quest
        named), quest-stage (end_quest reached end_stage: pass the tour's quest, e.g. end_quest="MG01"
        end_stage=50, to stop exactly at the tour's end), combat, menu (a message box or menu opened), lost (they
        left and no path followed), error (a call failed; the message is in `error`), or timeout. until="dialogue"
        or "scene" ignores npc-stopped and keeps following until that happens. Always reports `why` (one sentence:
        what stopped the follow and what it saw), where they stopped, your distance, quest stage changes seen on
        the way and the time taken. The navigation is always cancelled on exit (navCleared) and a stale one left
        by an earlier call is cleared at the start, so nav_goto works right after."""
        if not 100 <= distance <= 1500 or not 5 <= timeout_s <= 900 or not 2 <= idle_s <= 300:
            raise GameError("distance is 100-1500, timeout_s 5-900, idle_s 2-300")
        if until not in (None, "dialogue", "scene", "stopped"):
            raise GameError("until is dialogue, scene or stopped")
        target, failure = await resolve_actor(native, manager, npc)
        if not target:
            return dumps({"ok": False, "npc": npc, **failure, "hint": not_found_hint(npc, failure)})
        ref = target["refID"]
        session = manager.session_id
        cursor = manager.event_total
        began = time.monotonic()
        deadline = began + timeout_s
        await clear_nav(native)  # a navigation an earlier call left behind would refuse the first Nav.goto
        start_scene = (await native("Dialogue.ready", refID=ref)).get("scene") if manager.has_method("Dialogue.ready") else None
        nav_id = None
        goal_pos = None
        idle = IdleTracker()
        stage_cursor = cursor
        last_stage_at = None
        last_pos = None
        path = 0.0
        lost_ticks = 0
        reason = "timeout"
        extra = {}

        async def cancel():
            nonlocal nav_id
            if nav_id is not None:
                with suppress(GameError):
                    await native("Nav.cancel", id=nav_id, retry_on_disconnect=False)
                nav_id = None

        try:
            while time.monotonic() < deadline:
                if manager.session_id != session:
                    reason = "session-changed"
                    break
                snapshot = await manager.call("Events.snapshot")
                menus = [m["name"] for m in snapshot.get("menus", [])
                         if m.get("name") not in ("HUD Menu", "Cursor Menu", "CastingBar", "Fader Menu")]
                if "Dialogue Menu" in menus:
                    state = await native("Dialogue.state")
                    reason = "dialogue"
                    extra["speaker"] = state.get("speaker")
                    if not stop_on_dialogue:
                        await native("Dialogue.close")
                        continue
                    break
                if any(name in menus for name in ("MessageBoxMenu", "Tutorial Menu", "Sleep/Wait Menu")):
                    reason, extra["menus"] = "menu", menus
                    break
                npc_state = await native("Ref.get", refID=ref)
                me = await native("Player.state")
                if me.get("inCombat"):
                    reason = "combat"
                    break
                if manager.has_method("Dialogue.ready"):
                    ready = await native("Dialogue.ready", refID=ref)
                    if ready.get("scene") and ready.get("scene") != start_scene and ready.get("scene") != "00000000":
                        reason, extra["scene"] = "scene-started", ready.get("sceneInfo") or ready.get("scene")
                        break
                pos = npc_state.get("pos")
                same = npc_state.get("sameSpace")
                gap = math.dist(pos, me["pos"]) if pos and me.get("pos") and same else None
                now = time.monotonic()
                if pos and last_pos:
                    step = math.dist(pos, last_pos)
                    path += step if step < 2000 else 0
                fresh, _lost = manager.events_since(stage_cursor)
                stage_cursor = manager.event_total
                stage_events = [e["data"] for e in fresh if e.get("type") == "questStage"]
                if stage_events:
                    last_stage_at = now
                if end_quest and end_stage is not None:
                    done = next((d for d in stage_events if quest_event_is(d, end_quest)
                                 and (d.get("stage") or 0) >= end_stage), None)
                    if done is None:
                        with suppress(GameError):
                            current = (await native("Quest.get", editorID=end_quest)).get("stage")
                            if current is not None and current >= end_stage:
                                done = {"quest": end_quest, "stage": current}
                    if done is not None:
                        reason, extra["questStage"] = "quest-stage", done
                        extra["why"] = f"{end_quest} reached stage {done.get('stage')}: the tour is over"
                        break
                # Still means: within 60 units of the spot where they paused, however long the steps in between.
                idle_for = idle.update(pos, now, stage_changed=bool(stage_events))
                last_pos = pos
                if (idle_for and gap is not None and gap <= distance + 150 and idle_for >= idle_s
                        and until in (None, "stopped")):
                    reason = "npc-stopped"
                    extra["why"] = (f"the NPC stood within 60 units of one spot for {idle_for:.0f} s (idle_s={idle_s:.0f}) "
                                    f"with you {gap:.0f} away and no quest stage change"
                                    + (f" since {now - last_stage_at:.0f} s ago" if last_stage_at else " seen")
                                    + ". If the tour should go on, nudge it (talk_to the NPC) or follow again with a "
                                      "larger idle_s / until=\"scene\".")
                    break
                waiting = bool(idle_for) and idle_for >= 4  # they stand and (probably) wait for us: close in
                near = 120 if waiting else distance
                need_move = gap is None or gap > near + 100
                moved_goal = goal_pos is None or (pos and math.dist(pos, goal_pos) > 200)
                nav = await native("Nav.status", retry_on_disconnect=False)
                active = nav.get("active") and (nav.get("nav") or {}).get("id") == nav_id
                if need_move and (moved_goal or not active):
                    trip = await start_nav(native, goal={"refID": ref, "radius": near}, route="local",
                                           run=gap is None or gap > 800, onCombat="stop", onDialogue="stop",
                                           onMessageBox="stop", onMenu="stop",
                                           timeoutS=max(5, min(120, deadline - time.monotonic())))
                    nav_id, goal_pos = trip.get("id"), pos
                elif not need_move and active:
                    await cancel()
                if not active and not need_move:
                    lost_ticks = 0
                elif not active and (nav.get("last") or {}).get("state") == "failed":
                    lost_ticks += 1
                    if lost_ticks >= 3:
                        reason, extra["navigation"] = "lost", nav.get("last")
                        break
                await asyncio.sleep(0.6)
        except GameError as error:
            reason, extra["error"] = "error", str(error)
            extra["hint"] = "the follow was interrupted by a failed call; the navigation was cancelled. Call follow_npc again."
        finally:
            if manager.session_id == session:
                extra["navCleared"] = await clear_nav(native)
        events, _ = manager.events_since(cursor)
        stages = [e["data"] for e in events if e.get("type") == "questStage"][:10]
        final = me = {}
        with suppress(GameError):
            if manager.session_id == session:
                final = await native("Ref.get", refID=ref)
                me = await native("Player.state")
        gap = (round(math.dist(final["pos"], me["pos"])) if final.get("pos") and me.get("pos")
               and final.get("sameSpace") else None)
        extra.setdefault("why", FOLLOW_WHY.get(reason, reason).format(
            speaker=extra.get("speaker"), scene=extra.get("scene"), seconds=round(time.monotonic() - began)))
        return dumps({"ok": reason in ("npc-stopped", "dialogue", "scene-started", "quest-stage"), "reason": reason, **extra,
                      "npc": {"refID": ref, "name": target.get("name"), "cell": final.get("cell"), "pos": final.get("pos")},
                      "distance": gap, "npcPathLength": round(path), "questStages": stages,
                      "seconds": round(time.monotonic() - began, 1)})

    @mcp.tool()
    async def quest_check(quest: str, set_stage: int | None = None, stage: int | None = None,
                          min_stage: int | None = None, status: str | None = None,
                          objectives: list[dict] | None = None, timeout_s: float = 5) -> str:
        """Optionally set a quest stage, then wait until the quest matches every expectation and report it in one
        call. `quest` is an editor id or a hex form id. set_stage runs `setstage <quest> <n>`. Expectations:
        stage (equal), min_stage (at least), status (running, completed, failed, stopped, not-started) and
        objectives, a list of {index?, text?, state?}: text is a case-insensitive substring, state one of
        dormant, displayed, completed, completedDisplayed, failed, failedDisplayed or `shown` (any state the
        journal shows). Polls for up to timeout_s (0-60) and returns ok, the failures left, the quest's stage,
        status and its non-dormant objectives, and waitedMs. Without expectations it is a quest snapshot."""
        key = {"formID": quest.replace("0x", "")} if HEX_ID.fullmatch(quest) else {"editorID": quest}
        result = {}
        if set_stage is not None:
            lines = await manager.call("Console.execute", command=f"setstage {quest} {int(set_stage)}", target="none")
            result["console"] = lines.get("lines", [])
        began = time.monotonic()
        deadline = began + max(0.0, min(60.0, timeout_s))
        while True:
            state = await native("Quest.get", allObjectives=True, **key)
            failures = quest_failures(state, stage, min_stage, status, objectives)
            if not failures or time.monotonic() >= deadline:
                break
            await asyncio.sleep(0.25)
        shown = [{k: o.get(k) for k in ("index", "text", "state")}
                 for o in state.get("objectives") or [] if o.get("state") != "dormant"]
        result.update(ok=not failures, failures=failures, waitedMs=round((time.monotonic() - began) * 1000),
                      quest={k: state.get(k) for k in ("editorID", "formID", "name", "stage", "status", "finished")},
                      objectives=shown)
        return dumps(result)

    return quest_check
