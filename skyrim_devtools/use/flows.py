"""Tools that fold a common multi-call playtest sequence into one call.

Each tool replaces a chain an agent otherwise drives one round trip at a time: finding an NPC, walking up,
opening the conversation and picking topics (`talk_to`), or setting a stage and polling the quest until its
stage and objectives match (`quest_check`). They return structured state, so no screenshot is needed to see
what happened, and report a mismatch as `ok: false` with the state found instead of raising.
"""

import asyncio
import json
import math
import time

from .manager import GameError, input_ready
from .modtest import HEX_ID

APPROACH_DISTANCE = 400.0
SEARCH_RADIUS = 6000
START_ATTEMPTS = 3
SHOWN_STATES = {"displayed", "completedDisplayed", "failedDisplayed"}


def dumps(value):
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def spoken(lines):
    return [{"speaker": line.get("speaker"), "text": line.get("text")} for line in lines or []]


def topic_texts(state):
    return [topic.get("text") for topic in (state or {}).get("topics") or []]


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


async def wait_for_arrival(manager, destination, editor_id, timeout_s, target_pos=None, tolerance=0):
    """Wait for the actual destination and usable world input after an engine move."""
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


def register(mcp, native, manager):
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
    async def talk_to(npc: str, topics: list[str] | None = None, approach: bool = True, skip: bool = True,
                      close: bool = False, timeout_ms: int | None = None) -> str:
        """Open a conversation with an NPC and pick topics in one call. `npc` is part of a loaded actor's name
        (exact names win, then the nearest partial match within 6000 units) or a hex reference id. approach=true
        moves the player next to an NPC farther than 400 units first. `topics` are topic texts to pick in order
        (case-insensitive; an exact text wins over a partial one). skip=true captures each line and skips its
        audio. Returns ok, the NPC, each step's spoken lines, the final status and the topics on screen. A missing
        topic stops the walk with ok=false and the topics that were offered. A conversation already open with this
        NPC is continued; one with someone else is closed first. close=true leaves the conversation at the end."""
        nearby = await native("World.nearby", radius=SEARCH_RADIUS, types=["actor"], limit=200)
        refs = nearby.get("refs", nearby if isinstance(nearby, list) else [])
        target = pick_actor(refs, npc)
        if not target:
            names = sorted({r.get("name") for r in refs if r.get("name") and not r.get("dead")})[:40]
            return dumps({"ok": False, "error": f"no loaded actor named {npc!r} within {SEARCH_RADIUS} units",
                          "nearbyActors": names})
        ref_id, name = target["refID"], target.get("name")
        result = {"ok": True, "npc": {"refID": ref_id, "name": name, "distance": target.get("distance")}, "steps": []}

        state = await native("Dialogue.state")
        continuing = bool(state.get("open")) and is_speaker(state.get("speaker"), ref_id, name)
        if state.get("open") and not continuing:
            await native("Dialogue.close")
            state = await native("Dialogue.state")
        if not continuing:
            distance = target.get("distance")
            if approach and distance is not None and distance > APPROACH_DISTANCE:
                await native("Player.teleport", refID=ref_id)
                result["approached"] = True
                if not await snapshot_ready(15):
                    return dumps({**result, "ok": False, "error": "the world was not playable after moving to the NPC"})
            # Right after a move the NPC can take the activation without opening the menu; try again shortly.
            for attempt in range(START_ATTEMPTS):
                if attempt:
                    await asyncio.sleep(0.5)
                started = await native("Dialogue.start", refID=ref_id)
                if started.get("opened"):
                    break
            if not started.get("opened"):
                return dumps({**result, "ok": False, "error": "the conversation did not open", "start": started})
            state = await native("Dialogue.waitIdle", timeoutMs=timeout_ms, skip=skip, since=state.get("cursor"))
            result["steps"].append({"topic": None, "status": state.get("status"), "lines": spoken(state.get("lines"))})
        elif not state.get("selectable"):
            state = await native("Dialogue.waitIdle", timeoutMs=timeout_ms, skip=skip, since=state.get("cursor"))

        for topic in topics or []:
            if state.get("status", "topics") not in ("topics", None) or not state.get("topics"):
                result.update(ok=False, error=f"no topics to pick {topic!r} from (status {state.get('status')})")
                break
            try:
                picked = await native("Dialogue.select", text=topic)
            except GameError as error:
                result.update(ok=False, error=f"topic {topic!r} not picked: {error}")
                break
            state = await reply_after_select(native, picked, skip, timeout_ms)
            result["steps"].append({"topic": picked.get("text"), "status": state.get("status"),
                                    "lines": spoken(state.get("lines"))})
        result["status"] = state.get("status") or state.get("phase")
        if state.get("submenu"):
            result["submenu"] = state["submenu"]
        result["topics"] = topic_texts(state)
        if close:
            await native("Dialogue.close")
            result["closed"] = True
        return dumps(result)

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
