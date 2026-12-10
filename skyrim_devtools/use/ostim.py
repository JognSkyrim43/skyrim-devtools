"""Wait for the OStim VN log's player thread and overlay lifecycle markers."""

import asyncio
from contextlib import suppress
from functools import partial
import json
import os
from pathlib import Path
import re
import time
from urllib.request import ProxyHandler, build_opener
from uuid import uuid4

from . import flows, playtest, story_driver, story_pending as pending
from .manager import GameError, input_ready
from .player_mode import overlay_forward

META = re.compile(r"scene start \(thread (\d+)\): metadata \[([^]]*)\]")
VERSION = re.compile(r"scene start \(thread (\d+)\): story (\S+) plays its version (\S+)")
START = re.compile(r"scene start \(thread (\d+), ([^)]*)\)(.*)")
SCRIPT = re.compile(r" - script (\S+)")
END = re.compile(r"scene end \(thread (\d+)\)")
RUN = re.compile(r"ModEvent OSV_ScriptRun(Start|End) \((\{.*\}),\s*(-?\d+(?:\.\d+)?)\)")
BEAT = re.compile(r"ModEvent OSV_(?:Beat|Back) \(([^,]+),\s*0(?:\.0+)?\)")


TERMINAL_CHOICE = re.compile(r"^\W*(replay|play again|finish|finished|close|done|end|the end|leave)\W*$", re.IGNORECASE)
FINISH_CHOICE = re.compile(r"^\W*(finish|finished|close|done|end|the end|leave)\W*$", re.IGNORECASE)
MAX_WAIT_S = 60  # no vn/story wait or poll runs longer than this (batch 9): it returns a reason instead
COMMAND_ID = re.compile(r"[A-Za-z0-9_.:-]{1,128}")


def call_pattern(operation, key):
    key = re.escape(key or "")
    forms = {
        "flag": rf"flag {key} = (?P<value>-?\d+)",
        "check": rf'(?P<function>CheckScript(?:Nearby)?)\({key}\) = "(?P<value>.*)"',
        "start": rf"(?P<function>StartScript(?:Nearby|With)?)\({key}\) = (?P<value>-?\d+)",
        "choice": rf"last choice in {key}: '(?P<value>.*)'",
        "version": rf'GetScriptVersion\({key}\) = "(?P<value>.*)"',
        "playing": r"playing: '(?P<value>[^']*)'(?: \(story '(?P<story>[^']*)'\))?",
    }
    return re.compile(r"OSVCall: " + forms[operation] + r"$")


def call_result(operation, key, match):
    value = int(match["value"]) if operation in {"flag", "start"} else match["value"]
    result = {"ok": True, "operation": operation, "key": key, "value": value}
    if operation == "playing":
        result["story"] = match["story"]
    elif operation == "check":
        result["eligible"] = value == ""
    elif operation == "start":
        result["started"] = value >= 0
    return result


def cast_requirements(scripts, story):
    versions = []
    for script_id, script in scripts.items():
        if script_id != story and script.get("versionOf") != story:
            continue
        roles = [{"role": role, "characterId": spec.get("id") or ("player" if role == "player" else None),
                  "optional": spec.get("optional") is True}
                 for role, spec in (script.get("cast") or {}).items()]
        pairing = script.get("pairing")
        beats = script.get("beats") or {}
        entry = beats.get(script.get("start")) or {}
        scene = entry.get("scene") or next((beat["scene"] for beat in beats.values() if beat.get("scene")), None)
        versions.append({"version": script_id, "roles": roles, "pairing": pairing,
                         "actorCount": len(pairing) if isinstance(pairing, (str, list)) and pairing else None,
                         "startScene": scene})
    return versions


def web_read(port, path):
    opener = build_opener(ProxyHandler({}))
    with opener.open(f"http://127.0.0.1:{port}/api/{path}", timeout=4) as response:
        return json.load(response)


class SceneLog:
    def __init__(self):
        self.metadata = {}
        self.scenes = []
        self.current = None
        self.overlay = False

    def feed(self, line, offset):
        if match := META.search(line):
            thread, fields = match.groups()
            tags = dict(field.split("=", 1) for field in fields.split(",") if "=" in field)
            self.metadata[int(thread)] = {"story": tags.get("osv:script"), "runId": tags.get("osv:run")}
        elif match := VERSION.search(line):
            thread, story, _ = match.groups()
            self.metadata.setdefault(int(thread), {})["story"] = story
        elif match := START.search(line):
            thread, scene, details = match.groups()
            if self.current:
                self.current["superseded"] = True
            tags = self.metadata.pop(int(thread), {})
            script = SCRIPT.search(details)
            if not script:
                self.current = None
                return
            version = script[1]
            self.current = {"thread": int(thread), "scene": scene, "version": version,
                            "story": tags.get("story") or version, "runId": tags.get("runId"),
                            "overlayShown": self.overlay, "startOffset": offset}
            self.scenes.append(self.current)
        elif "show (scene start)" in line:
            self.overlay = True
            if self.current:
                self.current["overlayShown"] = True
        elif match := END.search(line):
            # A reused thread number is assigned to the most recent start.
            scene = next((scene for scene in reversed(self.scenes) if scene["thread"] == int(match[1])), None)
            if scene:
                scene["threadEnded"] = True
        elif "hide (" in line:
            self.overlay = False
            if self.current:
                self.current["overlayHidden"] = True
        elif self.current and (match := BEAT.search(line)):
            prefix = self.current["version"] + ":"
            if match[1].startswith(prefix):
                self.current["beat"] = match[1][len(prefix):]
                return self.current
        elif match := RUN.search(line):
            try:
                identity = json.loads(match[2])
            except json.JSONDecodeError:
                return
            if match[1] == "Start" and self.current and not self.current["runId"]:
                if identity.get("script") in (self.current["story"], self.current["version"]):
                    self.current["runId"] = identity.get("run")
            elif match[1] == "End" and identity.get("run"):
                for scene in reversed(self.scenes):
                    if scene["runId"] == identity["run"]:
                        scene["runResult"] = float(match[3])
                        break

    def matches(self, story, version, run_id, thread_id, start_offset):
        return (scene for scene in reversed(self.scenes)
                if scene["startOffset"] >= start_offset
                and (story is None or story in (scene["story"], scene["version"]))
                and (version is None or version == scene["version"])
                and (run_id is None or run_id == scene["runId"])
                and (thread_id is None or thread_id == scene["thread"]))


def register(mcp, manager, native, console_lock, wait_clock, relocate_actor, dismiss_tutorial):
    calls = asyncio.Lock()
    story_actions = asyncio.Lock()

    async def execute_retry(wait_s=12, **params):
        """Console.execute that waits out "console not available yet" / "could not set the console selection"
        (the first seconds after a load or a scene start) instead of failing the call."""
        end = time.monotonic() + wait_s
        while True:
            try:
                return await native("Console.execute", retry_on_disconnect=False, **params)
            except GameError as error:
                if error.rpc_code != -32007:
                    raise
                if time.monotonic() >= end:
                    raise GameError(f"{error} (retried for {wait_s:.0f} s). The console is busy or a menu has it: "
                                    "close menus (snapshot shows which), wait_for playable, then call again; "
                                    "OStim VN checks do not need the console selection when cast=nearby.") from error
            await asyncio.sleep(0.5)

    def dev_commands_off():
        """One line when OStimVN.ini has [Dev] Commands = 0 (the host reports the file; None when unknown or on)."""
        report = getattr(manager.host, "osv_status", None)
        try:
            status = report() if report else None
        except (OSError, ValueError):
            return None
        if status and status.get("devCommands") is False:
            return (f"OStim VN dev commands are off: set Commands = 1 under [Dev] in {status.get('devIni')} "
                    "and restart the game (this tool does not edit your ini)")

    def no_answer(operation):
        off = dev_commands_off()
        return {"ok": False, "reason": "dev-commands-disabled" if off else "osv-call-result-timeout",
                "operation": operation, **({"hint": off} if off else {})}

    async def console_result(command, operation, parse, timeout_s, selection=None, selection_out=None,
                             check_popup=None, retry_grace=None, load_epoch=None):
        log = getattr(manager.host, "ostim_log_path", None) or manager.config.get("ostimLog")
        async with calls:
            path = Path(log) if log else None
            before = path.stat() if path and path.is_file() else None
            offset = before.st_size if before else 0
            async with console_lock:
                params = {"command": command, "target": "none", "loadEpoch": load_epoch}
                if selection is not None:
                    if manager.has_method("Console.selection"):
                        params["selection"] = selection
                    else:
                        if selection != "00000014":
                            actor = await native("Ref.get", refID=selection)
                            if actor.get("type") != "actor":
                                raise GameError("actor must be a placed NPC reference ID")
                        pick = "14" if selection == "00000014" else selection
                        await execute_retry(command=f"prid {pick}", target="none", loadEpoch=load_epoch)
                if selection_out is not None:
                    selection_out["selectedRef"] = selection
                    if selection is None and manager.has_method("Console.selection"):
                        selection_out["selectedRef"] = (await native("Console.selection"))["refID"]
                result = await execute_retry(**params)
            for line in result.get("lines", []):
                if (parsed := parse(line.strip())) is not None:
                    return parsed
            if path is None:
                return {"ok": False, "reason": "ostim-log-not-configured", "operation": operation}
            began = time.monotonic()
            deadline = began + timeout_s
            next_popup_check = began
            while True:
                try:
                    with path.open("rb") as handle:
                        current = path.stat()
                        if ((before and (current.st_dev, current.st_ino) != (before.st_dev, before.st_ino)) or
                                current.st_size < offset):
                            return {"ok": False, "reason": "log-replaced", "operation": operation}
                        handle.seek(offset)
                        for line in handle:
                            if not line.endswith(b"\n"):
                                break
                            offset += len(line)
                            if (parsed := parse(line.decode("utf-8", errors="replace").rstrip())) is not None:
                                return parsed
                except FileNotFoundError:
                    pass
                now = time.monotonic()
                transition = getattr(parse, "transition", None)
                if retry_grace is not None and not transition and now - began >= retry_grace:
                    return no_answer(operation)
                remaining = deadline - now
                if remaining <= 0:
                    if transition:
                        return {**transition, "kind": "transition-timeout"}
                    return no_answer(operation)
                if check_popup and now >= next_popup_check:
                    await check_popup()
                    next_popup_check = time.monotonic() + 0.75
                await asyncio.sleep(min(0.1, remaining))

    async def call_osv(operation, key=None, value=None, timeout_s=5, cast=None, actor=None, *, load_epoch=None):
        if operation not in {"flag", "check", "start", "choice", "playing", "version"}:
            raise GameError("operation must be flag, check, start, choice, playing or version")
        if (operation == "playing" and key is not None or
                operation != "playing" and (key is None or not COMMAND_ID.fullmatch(key))):
            raise GameError("key must be a story or flag ID; playing takes no key")
        if value is not None and (operation != "flag" or not -(2**31) <= value < 2**31):
            raise GameError("value is a signed 32-bit integer for the flag operation")
        casting = operation in {"check", "start"}
        if cast is not None and (not casting or cast not in {"nearby", "selected"}):
            raise GameError("cast is nearby or selected, and applies to check/start")
        if actor is not None and (not casting or cast is not None or
                                  playtest.ref_id(actor) in {None, "00000000", "00000014"}):
            raise GameError("actor is a hex NPC reference ID for check/start; supply actor or cast")
        selection = None
        selection_out = {}
        if casting and cast != "selected":
            selection = playtest.ref_id(actor) if actor is not None else "00000014"
        pattern = call_pattern(operation, key)

        def parse(line):
            if match := pattern.search(line):
                result = call_result(operation, key, match)
                if casting:
                    nearby = match["function"].endswith("Nearby")
                    selected = selection_out.get("selectedRef")
                    result["cast"] = "nearby" if nearby else "explicit" if actor else "selected"
                    result["explicitActorRefs"] = [] if nearby else [selected] if selected else None
                return result

        command = " ".join(str(part) for part in ("OSVCall", operation, key, value) if part is not None)
        result = await console_result(command, operation, parse, min(timeout_s, 30), selection,
                                      selection_out if casting else None, load_epoch=load_epoch)
        return {**result, **selection_out}

    @mcp.tool()
    async def osv_call(operation: str, key: str | None = None, value: int | None = None,
                       timeout_s: float = 5, cast: str | None = None, actor: str | None = None) -> str:
        """Structured OSVCall result. operation is flag, check, start, choice, playing or version.
        key is a story or flag ID; value sets a signed flag. check/start select the player to discover
        nearby cast by default. actor selects a placed NPC by hex ref ID; cast=selected reuses the selection.
        The reply reports the console selection and any explicit partner passed to OStim VN."""
        return json.dumps(await call_osv(operation, key, value, timeout_s, cast, actor))

    async def read_flags(flags):
        if len(flags) > 32 or any(not COMMAND_ID.fullmatch(key) for key in flags):
            raise GameError("flags takes up to 32 valid OStim VN flag IDs")
        result = {}
        for key in dict.fromkeys(flags):
            flag = await call_osv("flag", key)
            result[key] = flag["value"] if flag["ok"] else {"error": flag["reason"]}
        return result

    async def pending_hint(result, waited):
        """No panel after the wait: say whether a story ended or never started and what the booked one waits for."""
        info = await pending.story_pending(native, manager)
        state = (info.get("logState") or {}).get("state")
        result["storyState"] = {"running": "running", "ended": "story-ended", "none": "no-story-started"}.get(state, "unknown")
        result["storyPending"] = {key: info[key] for key in ("pending", "gameHour", "objectives", "summary")}
        result["hint"] = (f"no OStim VN scene or panel after {waited:.0f} s ({result['storyState']}): "
                          f"{info['summary']}. ostim_wait action=start waits for a scene (max {MAX_WAIT_S} s); "
                          "never wait for a panel unless a story start was logged")

    async def vn_command(operation, timeout_s, arg=None, wait_s=10):
        """One OSVCall page command. "overlay-unavailable" (no scene or panel yet: the first seconds of a story)
        is retried every 0.7 s for wait_s seconds (never more than MAX_WAIT_S); the reply then says how long it
        waited, whether the last story ended or none started, and what the booked story waits for."""
        wait_s = max(0.0, min(float(wait_s), MAX_WAIT_S))
        timeout_s = max(0.5, min(float(timeout_s), MAX_WAIT_S))
        began = time.monotonic()
        while True:
            ticket = uuid4().hex
            prefix = f"OSVCall: test {ticket} "

            def parse(line, prefix=prefix):
                _, found, payload = line.partition(prefix)
                if not found:
                    return None
                try:
                    result = json.loads(payload)
                except ValueError:
                    return None
                if isinstance(result, dict) and type(result.get("ok")) is bool:
                    return result

            command = " ".join(str(part) for part in ("OSVCall", operation, arg, ticket) if part is not None)
            result = await console_result(command, operation, parse, timeout_s)
            waited = time.monotonic() - began
            if result.get("reason") != "overlay-unavailable" or waited >= wait_s:
                if result.get("reason") == "overlay-unavailable":
                    with suppress(Exception):
                        await pending_hint(result, waited)
                    result.setdefault("hint", f"no OStim VN scene or panel after {waited:.0f} s")
                if waited >= 1:
                    result["waitedS"] = round(waited, 1)
                return json.dumps(result)
            await asyncio.sleep(0.7)

    @mcp.tool()
    async def vn_state(timeout_s: float = 5, wait_s: float = 10, wait: bool = False) -> str:
        """Inspect the live OStim VN overlay's story, beat, line, speaker, text, actor emotions and shown choices.
        Waits up to wait_s seconds (hard cap 60) for the overlay to appear (the first seconds of a story
        answer overlay-unavailable) before giving up; with no panel the reply carries storyState (story-ended /
        no-story-started) and storyPending (the booked story's place and hour window from the journal's [VN]
        objective), so a tester never waits for a panel that is not coming. Requires OStim VN dev commands and access to its info-level log.
        wait=true: one call waits (at least 45 s, or wait_s if larger, cap 60) until the story's first node is up (the
        panel is open and the state names a beat or shows a line), instead of looping vn_state; a refusal other
        than "no panel yet" returns at once."""
        if not wait:
            return await vn_command("vn-state", timeout_s, wait_s=wait_s)
        budget = max(0.0, min(max(float(wait_s), 45.0), MAX_WAIT_S))
        began = time.monotonic()
        while True:
            left = budget - (time.monotonic() - began)
            reply = json.loads(await vn_command("vn-state", timeout_s, wait_s=max(left, 0)))
            state = reply.get("state") if isinstance(reply.get("state"), dict) else {}
            if reply.get("ok") and (state.get("beatId") or state.get("line") or state.get("text")):
                reply["nodeUp"] = True
                return json.dumps(reply)
            left = budget - (time.monotonic() - began)
            if left <= 0 or (not reply.get("ok") and reply.get("reason") != "overlay-unavailable"):
                reply["nodeUp"] = False
                return json.dumps(reply)
            await asyncio.sleep(0.7)

    @mcp.tool()
    async def vn_next(timeout_s: float = 5, wait_s: float = 8, finish: bool = False) -> str:
        """Advance one displayed OStim VN story line and return state. Uses vn_advance's mechanism (the plugin's
        panel Next button, VN.overlay forward, which also pages and waits while Next is disabled while a scene
        moves) instead of the console command that could repeat 26 times in one beat without advancing; the
        console command is only the fallback for a plugin without VN.overlay. To read a whole stretch use
        vn_advance (one call, collects lines); vn_next is for single steps. Reply: ok, `advanced`
        (the line changed), the overlay (speaker, line, choices with 1-based index) and the vn_state.
        finish=true: when the line shown is the story's last (end:true, only a Replay / Finish choice, or the end
        line waiting for one more Next) it goes past it, so the story really completes and its quest stage and flags
        apply: `finished` true, `cleanEnd` (panelClosed, threadEnded, ...) and `endChoiceNote`. A last line left
        at Replay applies nothing, which looks like a story that did not update the quest."""
        from .player_mode import overlay_call
        timeout_s = max(0.5, min(float(timeout_s), MAX_WAIT_S))
        wait_s = max(0.0, min(float(wait_s), MAX_WAIT_S))
        if not manager.has_method("VN.overlay"):
            return await vn_command("vn-next", timeout_s)
        before = await overlay_call(native, wait_s, action="read")
        if not before.get("open"):
            return json.dumps({"ok": False, "reason": before.get("reason") or "panel-not-open", "hint": before.get("hint")})
        was = (before.get("speaker") or "", before.get("line") or "")
        options = [c.get("text") if isinstance(c, dict) else c for c in before.get("choices") or []]
        if finish and options and all(TERMINAL_CHOICE.match(o or "") for o in options):
            shown = [{"index": i + 1, "text": o} for i, o in enumerate(options)]
            note, cleaned = await close_story_end(shown)
            return json.dumps({"ok": True, "advanced": True, "finished": bool(cleaned.get("panelClosed")), "end": True,
                               "endChoiceNote": note, "cleanEnd": cleaned, "panelOpen": not cleaned.get("panelClosed"),
                               "speaker": before.get("speaker"), "line": before.get("line")})
        began = time.monotonic()
        pressed = await overlay_forward(native)
        while not pressed.get("ok") and time.monotonic() - began < max(timeout_s, 1):
            if pressed.get("reason") == "game-menu-open":
                break
            await asyncio.sleep(0.4)  # Next is disabled while the scene moves or a beat loads
            pressed = await overlay_forward(native)
        await asyncio.sleep(0.25)
        after = await overlay_call(native, 1.5, action="read")
        now = (after.get("speaker") or "", after.get("line") or "")
        out = {"ok": bool(pressed.get("ok")), "advanced": now != was or not after.get("open"),
               "panelOpen": bool(after.get("open")), "speaker": after.get("speaker"), "line": after.get("line"),
               "choices": [{"index": i + 1, "text": c} for i, c in enumerate(
                   c.get("text") if isinstance(c, dict) else c for c in after.get("choices") or [])],
               "end": bool(after.get("end"))}
        if finish and out["panelOpen"] and out["choices"] and all(TERMINAL_CHOICE.match(c["text"] or "") for c in out["choices"]):
            note, cleaned = await close_story_end(out["choices"])
            out.update(finished=bool(cleaned.get("panelClosed")), endChoiceNote=note, cleanEnd=cleaned,
                       panelOpen=not cleaned.get("panelClosed"), end=True)
            return json.dumps(out)
        if finish and out["panelOpen"] and out["end"] and not out["choices"]:
            note, cleaned = await close_story_end([])
            out.update(finished=bool(cleaned.get("panelClosed")), endChoiceNote=note, cleanEnd=cleaned,
                       panelOpen=not cleaned.get("panelClosed"))
            return json.dumps(out)
        if not pressed.get("ok"):
            out["reason"] = pressed.get("reason")
            out["hint"] = "Next stayed unavailable (a choice is showing, a scene is moving, or a menu covers the panel): vn_advance handles all of these"
        if out["choices"]:
            out["hint"] = "choices are showing: vn_pick index=N; vn_advance continues after"
        with suppress(Exception):
            state = json.loads(await vn_command("vn-state", 3, wait_s=0))
            if state.get("ok"):
                out["state"] = state.get("state")
        return json.dumps(out)

    @mcp.tool()
    async def vn_choose(index: int, timeout_s: float = 5) -> str:
        """Select a currently shown OStim VN choice by its 0-based index from vn_state and return state.
        A successful response with busy=true means the destination is still loading. Query vn_state to follow it."""
        if type(index) is not int or not 0 <= index < 2**31:
            raise GameError("index must be a non-negative 32-bit choice index")
        return await vn_command("vn-choose", timeout_s, index)

    @mcp.tool()
    async def story_pending() -> str:
        """What the booked OStim VN story waits for, without waiting: the journal's active [VN] objectives (text,
        marker place, hour window and whether game time is inside it), the game hour, and whether the OStim VN log's
        last story is running or ended. Use it instead of polling vn_state when no story is active: a story starts on
        entering its place (or its hour window), never because a tester waits for the panel."""
        return json.dumps(await pending.story_pending(native, manager))

    @mcp.tool()
    async def osv_refusal(fixture: str, timeout_s: float = 5) -> str:
        """Queue the OStim VN refusal fixture short or long through its native message-box queue.
        A successful result confirms queuing. Use popup_inspect to verify delivery during idle gameplay."""
        if fixture not in {"short", "long"}:
            raise GameError("fixture must be short or long")
        return await vn_command("refusal", timeout_s, fixture)

    def web_port():
        if not manager.alive:
            raise GameError("a live game is required for OStim VN's cast catalog")
        default_port = 8790 if getattr(manager.host, "ostim_log_path", None) else None
        port = manager.config.get("ostimWebPort", default_port)
        if port is None:
            raise GameError("configure ostimWebPort for the local or forwarded OStim VN web server")
        if type(port) is not int or not 1 <= port <= 65535:
            raise GameError("ostimWebPort must be between 1 and 65535")
        return port

    async def actor_refs(versions):
        # Keep old catalogs available when the connected DLL cannot resolve placed references.
        ids = list(dict.fromkeys(role["characterId"] for version in versions for role in version["roles"]
                                 if role["characterId"] and "|" in role["characterId"]))
        return await native("World.actorRefs", characterIDs=ids) if ids else {}

    @mcp.tool()
    async def osv_cast_preflight(story: str, radius: float = 2000,
                                 explicit_character_ids: list[str] | None = None) -> str:
        """Show OStim VN's declared roles, pairing, nearby cast and missing roles. A recent DevTools DLL
        also reports placed references by character ID in castRefs. Requires OStim VN's local web server."""
        port = web_port()
        radius = max(100, min(radius, 20000))
        try:
            scripts, actors = await asyncio.gather(asyncio.to_thread(web_read, port, "scripts"),
                asyncio.to_thread(web_read, port, f"nearby?radius={radius:g}"))
        except (OSError, ValueError) as error:
            raise GameError(f"OStim VN web catalog unavailable: {error}") from error
        versions = cast_requirements(scripts, story)
        nearby = {str(actor.get("id", "")).casefold() for actor in actors}
        explicit = {"player", *(actor.casefold() for actor in explicit_character_ids or [])}
        scene_counts = {}
        if any(version["actorCount"] is None and version["startScene"] for version in versions):
            try:
                scenes = await asyncio.to_thread(web_read, port, "scenes")
                scene_counts = {scene["id"].casefold(): len(scene.get("actors") or []) for scene in scenes}
            except (OSError, ValueError):
                pass  # The declared cast and nearby catalog are still available.
        for version in versions:
            if version["actorCount"] is None and version["startScene"]:
                version["actorCount"] = scene_counts.get(version["startScene"].casefold())
            required = [role for role in version["roles"] if not role["optional"] and role["characterId"]]
            version["missingNearby"] = [role for role in required if role["characterId"].casefold() not in nearby]
            if explicit_character_ids is not None:
                explicit_count = 1 + sum(actor.casefold() != "player" for actor in explicit_character_ids)
                count = version["actorCount"]
                version["explicitCountMatches"] = count == explicit_count if count is not None else None
                version["missingFromExplicitCast"] = [role for role in required
                                                      if role["characterId"].casefold() not in explicit]
        result = {"ok": bool(versions), "story": story, "versions": versions, "discoveredCast": actors, "radius": radius}
        if manager.has_method("World.actorRefs"):
            result["castRefs"] = await actor_refs(versions)
        return json.dumps(result)

    async def wait_scene(action, story=None, version=None, run_id=None, thread_id=None,
                         since=None, timeout_s=30, wait_for_overlay=True, _tick=None):
        if action not in ("mark", "start", "end"):
            raise GameError("action is mark, start or end")
        if story == flows.ANY_STORY:
            story = None  # wait_for_story=true: any story
        if action == "end" and since is None and run_id is None:
            raise GameError("end needs a run_id or a cursor from before the scene started")
        log = getattr(manager.host, "ostim_log_path", None) or manager.config.get("ostimLog")
        if not log:
            raise GameError("this host has no readable OStim VN log configured")
        path = Path(log)
        try:
            info = path.stat()
        except FileNotFoundError as error:
            raise GameError("OStimVN.log does not exist yet") from error
        file_id = [info.st_dev, info.st_ino]
        if action == "mark":
            return json.dumps({"cursor": {"file": file_id, "offset": info.st_size, "session": manager.session_id}})
        start_offset = 0
        offset = 0
        if since is not None:
            start_offset = since.get("offset")
            if (since.get("file") != file_id or since.get("session") != manager.session_id or
                    type(start_offset) is not int or not 0 <= start_offset <= info.st_size):
                raise GameError("the OStim log cursor is invalid or belongs to an earlier launch")
        began = time.monotonic()
        deadline = began + max(0, min(180, timeout_s))
        tracker = SceneLog()
        next_tick = began
        while True:
            info = path.stat()
            if [info.st_dev, info.st_ino] != file_id or info.st_size < offset:
                return json.dumps({"ok": False, "reason": "log-replaced", "state": None})
            with path.open("rb") as handle:
                handle.seek(offset)
                for raw in handle:
                    if not raw.endswith(b"\n"):
                        break
                    tracker.feed(raw.decode("utf-8", errors="replace"), offset)
                    offset += len(raw)
            hit = next(tracker.matches(story, version, run_id, thread_id, start_offset), None)
            ok = False
            if hit and action == "start":
                ok = not (hit.get("threadEnded") or hit.get("superseded") or hit.get("overlayHidden")) and (
                    not wait_for_overlay or hit.get("overlayShown"))
            elif hit and action == "end":
                ok = bool(hit.get("threadEnded") and (
                    not wait_for_overlay or (hit.get("overlayHidden") and (run_id is not None or not tracker.overlay))))
            elapsed = time.monotonic() - began
            if ok or time.monotonic() >= deadline:
                reply = {"ok": bool(ok), "reason": None if ok else "timeout", "state": hit,
                         "waitedMs": round(elapsed * 1000)}
                if not ok:
                    reply["timedOut"] = True
                    reply["waitedFor"] = {"action": action, "story": story, "version": version, "runId": run_id,
                                          "threadId": thread_id, "sinceCursor": since is not None}
                    reply["state"] = hit
                    if hit is None:
                        reply["message"] = f"timeout after {elapsed:.0f} s: no scene matching the request has appeared in the log since the cursor"
                    else:
                        shown = ("ended" if hit.get("threadEnded") else "superseded" if hit.get("superseded")
                                 else "running" if hit.get("overlayShown") else "running, VN overlay not shown")
                        reply["message"] = (f"timeout after {elapsed:.0f} s: waiting for action={action}, the newest matching "
                                            f"scene is thread {hit.get('thread')} ({hit.get('scene')}), {shown}")
                        if action == "start" and since is None:
                            reply["message"] += "; no `since` cursor given, so this may be an earlier run (ostim_wait action=mark first)"
                            reply["mayBeEarlierRun"] = True
                return json.dumps(reply)
            if _tick and time.monotonic() >= next_tick:
                await _tick()
                next_tick = time.monotonic() + 0.75
            await asyncio.sleep(min(0.15, max(0, deadline - time.monotonic())))

    @mcp.tool()
    async def ostim_wait(action: str, story: str | None = None, version: str | None = None,
                         run_id: str | None = None, thread_id: int | None = None,
                         since: dict | None = None, timeout_s: float = 30,
                         wait_for_overlay: bool = True) -> str:
        """OStim VN log synchronization. action=mark returns a cursor to capture before selecting a trigger.
        action=start waits for the matching scene and its VN overlay. action=end waits for the thread to end
        and the overlay to hide. Pass since to ignore older starts and run_id to follow an exact run.
        Requires a readable OStim VN log."""
        timeout_s = min(timeout_s, 120)  # hard cap (the wait always returns reason=timeout with what it saw)
        return await wait_scene(action, story, version, run_id, thread_id, since, timeout_s, wait_for_overlay)

    async def ostim_menu_names():
        menus = await native("UI.listMenus")
        return [m["name"] for m in menus if m.get("open") and re.search(r"ostim|osv", m["name"], re.IGNORECASE)]

    async def clean_end_checks(wait_s=15.0, release_held=True):
        """After a story's end beat: wait until the OStim VN panel is closed, no OStim menu is open and
        OSVCall playing is empty (thread ended), then release actors the tools still hold."""
        began = time.monotonic()
        checks = {}
        pressed = False
        final_next = False
        while True:
            panel = await native("VN.overlay", action="read", retry_on_disconnect=False)
            if panel.get("open") and panel.get("end") and panel.get("canForward") and not pressed:
                pressed = True  # the end beat's last line waits for one more Next to close the story
                await overlay_forward(native)
                final_next = True
                await asyncio.sleep(0.5)
                continue
            menus = await ostim_menu_names()
            try:
                playing = await call_osv("playing", timeout_s=3)
            except (GameError, TimeoutError):
                playing = {"ok": False}
            checks = {"pressedFinalNext": final_next, "panelClosed": not panel.get("open"), "menusClosed": not menus,
                      "threadEnded": (not playing.get("value")) if playing.get("ok") else None}
            if not checks["menusClosed"]:
                checks["openMenus"] = menus
            if playing.get("ok") and playing.get("value"):
                checks["playing"] = playing.get("value")
            if checks["threadEnded"] is None:
                checks["note"] = "OSVCall playing gave no answer (no OStim VN log?): thread end not verified"
            if all(checks[k] is not False for k in ("panelClosed", "menusClosed", "threadEnded")) or time.monotonic() - began >= wait_s:
                break
            await asyncio.sleep(0.5)
        released = []
        if manager.has_method("Actor.releaseHolds"):
            with suppress(GameError):
                if release_held:
                    released = (await native("Actor.releaseHolds", retry_on_disconnect=False)).get("released") or []
        checks["actorsReleased"] = True
        if released:
            checks["releasedNow"] = released
            checks["releasedNote"] = "these actors were still held by actor_relocate/osv_setup hold and were released now"
        checks["clean"] = all(checks[k] is not False for k in ("panelClosed", "menusClosed", "threadEnded"))
        checks["waitedS"] = round(time.monotonic() - began, 1)
        return checks

    async def close_story_end(options, release_held=True):
        """The last line of a story shows only Replay / Finish; the story's end (quest stage, flags) applies after one
        more Next. Pick Finish/Close when there is one, else press Next, then run the clean-end checks.
        Returns (note, cleanEnd)."""
        closer = next((o for o in options if FINISH_CHOICE.match(o["text"] or "")), None)
        note = None
        if closer is not None:
            picked = await native("VN.overlay", action="pick", text=closer["text"], retry_on_disconnect=False)
            note = f"picked {closer['text']!r} as a player would" if picked.get("ok") else None
        if note is None:
            await overlay_forward(native)
            note = f"end choices {[o['text'] for o in options]} left alone; Next pressed to close the panel"
        await asyncio.sleep(0.5)
        return note, await clean_end_checks(release_held=release_held)

    @mcp.tool()
    async def vn_advance(until: str = "choice", read: bool = True, max_steps: int = 400, timeout_s: float = 120,
                         wait_s: float = 6, beats: bool = True, release_held: bool = True) -> str:
        """Advance the OStim VN panel line by line (Next, every page) in one call, collecting what is read.
        until=choice (default) stops when choices are on screen and returns them with their 1-based index
        (pick with vn_pick index=N); until=end advances to the story's end beat (it still stops at a choice,
        since only a pick can go on: stopped=choice); until=beat:<id> stops once that beat is showing.
        read=true returns `lines` [{beat, speaker, text}] for every distinct line shown. `beatSamples`
        lists beat visits in order, including short automatic beats from the current run in OStimVN.log.
        Without a readable log only visible beat IDs can be sampled (overlay or OSVCall vn-state).
        beats=false skips lookup unless stopping at a specific beat.
        A lone Replay at the story's end stops with end:true, the Replay choice in `choices` and the panel still
        open (vn_pick index=1 replays; vn_next finish=true closes it). Otherwise at the end it returns `endBeat` and `cleanEnd`: panelClosed, menusClosed, threadEnded (OSVCall playing
        empty), actorsReleased (holds left by actor_relocate hold / osv_setup are released now, listed in
        releasedNow; release_held=false leaves them). Other stops: panel-closed (ended, checked the same way),
        timeout, max-steps, stalled (Next stays unavailable ~16 s), menu-open (a game menu covers the panel),
        panel-not-open (no story). A scene that is moving (Next disabled) is waited for, not an error."""
        from .player_mode import overlay_call
        wait_s = max(0.0, min(float(wait_s), MAX_WAIT_S))
        target = None
        if until.startswith("beat:") and until[5:]:
            target = until[5:]
        elif until not in ("choice", "end"):
            raise GameError("until is choice, end or beat:<id>")
        if not 1 <= max_steps <= 2000 or not 5 <= timeout_s <= 900:
            raise GameError("max_steps is 1-2000, timeout_s 5-900")
        use_beats = beats or target is not None
        began = time.monotonic()
        deadline = began + timeout_s
        lines, count, steps, idle = [], 0, 0, 0
        last_key = story = beat = None
        beat_failure = None
        log = getattr(manager.host, "ostim_log_path", None) or manager.config.get("ostimLog")
        tracker, offset, file_id = SceneLog(), 0, None
        samples = []
        opened = False
        out = {"ok": True, "until": until}

        def entry_choices(shown):
            options = [c.get("text") if isinstance(c, dict) else c for c in shown.get("choices") or []]
            return [{"index": i + 1, "text": text} for i, text in enumerate(options)]

        def finish(stopped, **extra):
            if use_beats:
                logged_beat()
                out["beatSamples"] = samples
            out.update(stopped=stopped, steps=steps, lineCount=count, beat=beat, story=story,
                       elapsedS=round(time.monotonic() - began, 1), **extra)
            if read:
                out["lines"] = lines
            return out

        def sample(story_id, version_id, beat_id, source, *, visit=False):
            if not beat_id:
                return
            previous = samples[-1] if samples else {}
            same = previous.get("beat") == beat_id and previous.get("version") in (None, version_id)
            if not same or (visit and previous.get("source") == "log"):
                samples.append({"story": story_id, "version": version_id, "beat": beat_id,
                                "step": steps, "source": source})
            elif visit:
                previous.update(story=story_id, version=version_id, source=source)

        def logged_beat():
            nonlocal tracker, offset, file_id
            if log:
                try:
                    with Path(log).open("rb") as handle:
                        info = os.fstat(handle.fileno())
                        identity = (info.st_dev, info.st_ino)
                        seed = identity != file_id or info.st_size < offset
                        if seed:
                            tracker, offset, file_id = SceneLog(), 0, identity
                        handle.seek(offset)
                        for raw in handle:
                            if not raw.endswith(b"\n"):
                                break
                            visit = tracker.feed(raw.decode("utf-8", errors="replace"), offset)
                            if visit and not seed and not visit.get("threadEnded"):
                                sample(visit["story"], visit["version"], visit["beat"], "log", visit=True)
                            offset += len(raw)
                except OSError:
                    return None
                current = tracker.current
                if current and tracker.overlay and not current.get("threadEnded") and current.get("beat"):
                    return current
            return None

        if use_beats and (initial := logged_beat()):
            sample(initial["story"], initial["version"], initial["beat"], "log")

        while True:
            shown = await overlay_call(native, wait_s if not opened else 1.5, action="read")
            if shown.get("reason") == "game-menu-open":
                return json.dumps(finish("menu-open", ok=False, hint=shown.get("hint")))
            if not shown.get("open"):
                if not opened:
                    return json.dumps(finish("panel-not-open", ok=False, hint=shown.get("hint")))
                cleaned = await clean_end_checks(release_held=release_held)
                return json.dumps(finish("panel-closed", endBeat=beat, cleanEnd=cleaned))
            opened = True
            moving = shown.get("busy") or shown.get("reason") == "director-busy"
            current = logged_beat() if use_beats else None
            if use_beats and not moving:
                if shown.get("beatId"):
                    story, beat = shown.get("storyId"), shown["beatId"]
                    if not current or current["beat"] == beat or not samples:
                        sample(story, current["version"] if current else None, beat, "overlay")
                elif current:
                    story, beat = current["story"], current["beat"]
                    sample(story, current["version"], beat, "log")
                elif not beat_failure:
                    try:
                        state = json.loads(await vn_command("vn-state", 3, wait_s=0))
                    except (GameError, TimeoutError) as error:
                        state = {"reason": str(error)}
                    details = state.get("state") or {}
                    if state.get("ok") and details.get("beatId"):
                        story, beat = details.get("storyId"), details["beatId"]
                        sample(story, None, beat, "vn-state")
                    else:
                        story = beat = None
                        beat_failure = state.get("reason") or "no-beat-id"
                else:
                    story = beat = None
                if target is not None and beat is None:
                    return json.dumps(finish("beat-unavailable", ok=False, reason=beat_failure))
            key = (shown.get("speaker") or "", shown.get("line") or "", beat)
            if not moving and key != last_key:
                last_key = key
                idle = 0
                count += 1
                if read and (key[0] or key[1]):
                    lines.append({"beat": beat, "speaker": key[0], "text": key[1]})
            if not moving and target is not None and beat == target:
                return json.dumps(finish("beat", reached=target))
            options = entry_choices(shown)
            if options and all(TERMINAL_CHOICE.match(o["text"] or "") for o in options):
                # the lone Replay/Finish button OStim VN shows at every story end
                closer = next((o for o in options if FINISH_CHOICE.match(o["text"] or "")), None)
                if closer is None:
                    # only Replay: stop here with the panel open, so a tester can still pick Replay (vn_pick) or close
                    # the panel (vn_next finish=true); closing it for them made Replay unreachable
                    return json.dumps(finish("end", end=True, endBeat=beat, choices=options, panelOpen=True,
                                             endChoiceNote="only Replay is offered; the panel is left open",
                                             hint="vn_pick index=1 replays; vn_next finish=true closes the panel and applies the story's end"))
                picked = await native("VN.overlay", action="pick", text=closer["text"], retry_on_disconnect=False)
                note = f"picked {closer['text']!r} as a player would" if picked.get("ok") else None
                if note is None:
                    await overlay_forward(native)
                    note = f"end choices {[o['text'] for o in options]} left alone; Next pressed to close the panel"
                await asyncio.sleep(0.5)
                cleaned = await clean_end_checks(release_held=release_held)
                return json.dumps(finish("end", endBeat=beat, cleanEnd=cleaned, endChoiceNote=note))
            if options:
                return json.dumps(finish("choice", choices=options,
                                         hint="vn_pick index=N (1-based) picks one; vn_advance continues after"))
            if shown.get("end"):
                cleaned = await clean_end_checks(release_held=release_held)
                return json.dumps(finish("end", endBeat=beat, cleanEnd=cleaned))
            if time.monotonic() >= deadline:
                return json.dumps(finish("timeout", ok=False))
            if steps >= max_steps:
                return json.dumps(finish("max-steps", ok=False))
            pressed = {"reason": "director-busy"} if moving else await overlay_forward(native)
            if pressed.get("ok"):
                steps += 1
                await asyncio.sleep(0.25 if use_beats else 0.1)
            elif pressed.get("reason") == "game-menu-open":
                return json.dumps(finish("menu-open", ok=False, hint="a game menu or message box covers the panel"))
            else:
                idle += 1  # Next is disabled while the scene moves or a beat loads
                if idle > 40:
                    return json.dumps(finish("stalled", ok=False, lastReason=pressed.get("reason"),
                                             hint="Next stayed unavailable: vn_read, screenshot, or ostim_end_thread"))
                await asyncio.sleep(0.4)

    @mcp.tool()
    async def ostim_end_thread(timeout_s: float = 12, key: int = 83, force: bool = False) -> str:
        """End the player's running OStim scene and close the OStim VN panel: for a scene that stays up when its
        story failed or ended early (clothed actors lying on the floor, a panel with no choices, vn_forward
        answering next-not-visible). It presses OStim's End-scene key (DirectInput `key`, default 83 = numpad
        period, OStim's default; pass your MCM key if you changed it), waits for the fade, then closes any OStim
        / OStim VN menu still open. Without a sign of a scene (no OStim menu open, no VN panel) it does nothing
        unless force=true, because the key with no scene running is not safe to press. Needs the window in the
        foreground (game_focus). Reply: ok, what was open before and after, and the next step if it failed."""
        from .spellcast import ensure_foreground

        async def ostim_menus():
            menus = await native("UI.listMenus")
            return [m["name"] for m in menus if m.get("open") and re.search(r"ostim|osv", m["name"], re.IGNORECASE)]

        async def panel():
            if not manager.has_method("VN.overlay"):
                return None
            try:
                reply = await native("VN.overlay", action="read", retry_on_disconnect=False)
            except GameError:
                return None
            return bool(reply.get("open"))

        before = {"menus": await ostim_menus(), "vnPanel": await panel()}
        result = {"before": before, "pressed": False, "closed": []}
        if not (before["menus"] or before["vnPanel"] or force):
            result.update(ok=True, note="no OStim scene or VN panel is showing; nothing to end (force=true presses the key anyway)")
            return json.dumps(result)
        window = await ensure_foreground(manager, focus=True)
        if not window["foreground"] and not window["headless"]:
            raise GameError("Skyrim is not in the foreground, so the End key would do nothing. Call game_focus and retry.")
        await native("Input.key", key=key, phase="tap", retry_on_disconnect=False)
        result["pressed"] = True
        deadline = time.monotonic() + max(2, min(60, timeout_s))
        await asyncio.sleep(2.0)  # OStim fades out before it stops the thread
        while time.monotonic() < deadline:
            if not await ostim_menus() and not await panel():
                break
            await asyncio.sleep(0.5)
        for name in await ostim_menus():
            with suppress(GameError):
                await native("UI.closeMenu", name=name, wait=True)
                result["closed"].append(name)
        after = {"menus": await ostim_menus(), "vnPanel": await panel()}
        result["after"] = after
        result["ok"] = not after["menus"] and not after["vnPanel"]
        if after["vnPanel"]:
            result["vnPanelStillOpen"] = True
            result["vnPanelNote"] = ("the OStim scene ended but the VN panel is still open: the story's last line waits for "
                                     "one more Next, and its quest stage / flags apply only then. vn_next finish=true "
                                     "(or vn_advance until=end) finishes it; ostim_end_thread alone never does")
        if not result["ok"]:
            result["hint"] = ("the scene or panel is still up: check the End key in OStim's MCM (pass key=<code>), "
                              "press Escape (press_key), or reload the save (reload)")
        return json.dumps(result)

    @mcp.tool()
    async def osv_setup(story: str | None = None, version: str | None = None, sex: str | None = None,
                        hour: float | None = None, flags: dict[str, int] | None = None,
                        cast_refs: dict[str, str] | None = None, npcs: list[str] | None = None,
                        stages: dict[str, int] | None = None, hold: bool = True) -> str:
        """Set up a test case without starting a story. stages maps quest editor IDs or form IDs to stages.
        Sets optional player sex, forward-only hour and OStim VN flags. Moves story cast and/or npcs
        (names or placed hex IDs) to the player and verifies their actual distance. hold=true keeps the
        actors there until story end, a new setup, a save load or actor_release_holds. version picks an
        alternate script and cast_refs disambiguates its character IDs. Requires the updated DLL."""
        if sex not in {None, "female", "male"}:
            raise GameError("sex must be female or male")
        if hour is not None and not 0 <= hour < 24:
            raise GameError("hour must be at least 0 and less than 24")
        flags = flags or {}
        stages = stages or {}
        npcs = npcs or []
        if len(npcs) > 32 or len(stages) > 32 or any(
                not re.fullmatch(r"[A-Za-z0-9_]{1,128}", quest) or not 0 <= stage <= 65535
                for quest, stage in stages.items()):
            raise GameError("provide up to 32 NPCs and quest stages (editor or form IDs with stages 0 to 65535)")
        if not story and (version or cast_refs):
            raise GameError("version and cast_refs require a story")
        if len(flags) > 32 or any(not COMMAND_ID.fullmatch(key) or not -(2**31) <= value < 2**31
                                  for key, value in flags.items()):
            raise GameError("flags maps up to 32 valid flag IDs to signed 32-bit integers")
        if not all(manager.has_method(name) for name in ("Console.selection", "Actor.moveTo", "Actor.releaseHolds")):
            raise GameError("osv_setup requires the updated DevTools DLL")
        overrides = {key.casefold(): playtest.ref_id(value) for key, value in (cast_refs or {}).items()}
        if any(value in {None, "00000000", "00000014"} for value in overrides.values()):
            raise GameError("cast_refs values must be hex placed NPC reference IDs")

        async with story_actions:
            state = await native("Events.snapshot")
            if not input_ready(state):
                raise GameError("osv_setup needs a playable world")
            epoch = state.get("loadEpoch")
            selected, missing = {}, []
            if story:
                try:
                    scripts = await asyncio.to_thread(web_read, web_port(), "scripts")
                except (OSError, ValueError) as error:
                    raise GameError(f"OStim VN script catalog unavailable: {error}") from error
                versions = cast_requirements(scripts, story)
                entry = next((item for item in versions if item["version"] == (version or story)), None)
                if not entry:
                    return json.dumps({"ok": False, "reason": "story-version-not-found", "story": story,
                                       "versions": [item["version"] for item in versions]})
                version = entry["version"]
                refs = await actor_refs([entry])
                if overrides.keys() - {key.casefold() for key in refs}:
                    raise GameError("cast_refs keys must be character IDs in the selected version")
                selected, missing = playtest.choose_cast(entry["roles"], refs, overrides)
            result = {"ok": True, "story": story, "version": version, "castRefs": selected,
                      "missingCast": missing, "moved": {}, "flags": {}, "stages": {}, "npcRefs": {}}
            if missing:
                return json.dumps({**result, "ok": False})
            for npc in dict.fromkeys(npcs):
                target, failure = await flows.resolve_actor(native, manager, npc)
                if not target or not target.get("cell") or target.get("dead") or target.get("disabled"):
                    missing.append({"npc": npc, "reason": "npc-unavailable", **failure})
                else:
                    result["npcRefs"][npc] = target["refID"]
            if missing:
                return json.dumps({**result, "ok": False})
            quest_refs = {}
            for quest in stages:
                key = {"formID": playtest.ref_id(quest)} if re.fullmatch(r"(?:0[xX])?[0-9A-Fa-f]{8}", quest) else {
                    "editorID": quest}
                try:
                    quest_refs[quest] = (await native("Quest.get", **key))["formID"]
                except GameError as error:
                    if error.rpc_code == -32010:
                        return json.dumps({**result, "ok": False, "reason": "quest-not-found", "quest": quest})
                    raise

            options = {"loadEpoch": epoch, "retry_on_disconnect": False}
            await native("Actor.releaseHolds", **options)
            if hour is not None:
                clock = await wait_clock(until_hour=hour)
                result["clock"] = clock
                if not clock["ok"]:
                    return json.dumps({**result, "ok": False, "reason": "time-setup-failed"})
            async with console_lock:
                if sex is not None:
                    live = await native("Player.state")
                    if "sex" not in live:
                        raise GameError("sex needs the updated DevTools DLL")
                    if live["sex"] != sex:
                        await native("Console.execute", command="player.sexchange", target="none", **options)
                    result["sex"] = (await native("Player.state"))["sex"]
                    if result["sex"] != sex:
                        return json.dumps({**result, "ok": False, "reason": "sexchange-not-observed"})
                for quest, stage in stages.items():
                    form = quest_refs[quest]
                    await native("Console.execute", command=f"setstage {form} {stage}", target="none", **options)
                    observed = await native("Quest.get", formID=form)
                    result["stages"][quest] = {"formID": form, "requested": stage, "stage": observed["stage"]}
                    if observed["stage"] != stage:
                        return json.dumps({**result, "ok": False, "reason": "quest-stage-not-observed"})
                await native("Console.execute", command="prid 14", target="none", **options)
                result["selectedRef"] = (await native("Console.selection"))["refID"]
            if result["selectedRef"] != "00000014":
                return json.dumps({**result, "ok": False, "reason": "player-not-selected"})
            for key, value in flags.items():
                flag = await call_osv("flag", key, value, load_epoch=epoch)
                result["flags"][key] = flag.get("value") if flag["ok"] else {"error": flag["reason"]}
                result["ok"] &= flag["ok"]
            if not result["ok"]:
                return json.dumps({**result, "reason": "flag-setup-failed"})
            moved_by_ref = {}
            completed = False
            try:
                for character, ref in {**selected, **result["npcRefs"]}.items():
                    if ref not in moved_by_ref:
                        try:
                            moved_by_ref[ref] = await relocate_actor(ref, "00000014", 5, 128, 200, hold=hold,
                                                                     load_epoch=epoch)
                        except GameError as error:
                            if error.rpc_code not in {-32602, -32010}:
                                raise
                            moved_by_ref[ref] = {"refID": ref, "ready": False, "arrived": False, "error": str(error)}
                    result["moved"][character] = moved_by_ref[ref]
                completed = all(move.get("ready") and (not hold or move.get("held")) for move in moved_by_ref.values())
                return json.dumps({**result, "ok": completed,
                                   **({} if completed else {"reason": "cast-not-ready"})})
            finally:
                if hold and not completed:
                    try:
                        await native("Actor.releaseHolds", **options)
                    except GameError:
                        pass

    @mcp.tool()
    async def ostim_start_scene(actors: list[str], sceneId: str) -> str:
        """Start an exact OStim Standalone scene with loaded placed actor refs in scene order.
        Use 'player' or hex ref IDs. Returns the thread ID and verifies the scene OStim actually
        started. Requires OStim Standalone and the updated DLL. Use ostim_stop_scene to end it."""
        if not 1 <= len(actors) <= 10 or not 1 <= len(sceneId) <= 128 or not sceneId.strip() or "\0" in sceneId:
            raise GameError("Give 1 to 10 actor refs and an exact OStim scene ID")
        refs = ["14" if ref.casefold() == "player" else ref for ref in actors]
        if any(not re.fullmatch(r"(?:0[xX])?[0-9A-Fa-f]{1,8}", ref) for ref in refs):
            raise GameError("actors takes player or placed hex reference IDs")
        async with story_actions:
            epoch = (await native("Events.snapshot")).get("loadEpoch")
            result = {"ok": False, "sceneId": sceneId, "actors": actors}
            count = (await native("OStim.sceneActorCount", sceneId=sceneId, loadEpoch=epoch,
                                  retry_on_disconnect=False)).get("value")
            if count == 0:
                return json.dumps({**result, "reason": "scene-not-found"})
            if type(count) is not int:
                raise GameError("OStim metadata did not return the scene's actor count")
            if count != len(refs):
                return json.dumps({**result, "reason": "wrong-actor-count", "expectedActors": count})
            started = await native("OStim.startScene", actors=refs, sceneId=sceneId, loadEpoch=epoch,
                                   retry_on_disconnect=False)
            thread = started.get("value")
            if type(thread) is not int or thread < 0:
                return json.dumps({**result, "reason": "scene-start-refused"})
            result["threadId"] = thread
            deadline = time.monotonic() + 10
            while True:
                current = (await native("OStim.thread", action="scene", threadId=thread, loadEpoch=epoch,
                                        retry_on_disconnect=False)).get("value")
                if current:
                    result["actualSceneId"] = current
                    if current.casefold() == sceneId.casefold():
                        return json.dumps({**result, "ok": True})
                if time.monotonic() >= deadline:
                    return json.dumps({**result, "reason": "scene-start-not-confirmed"})
                await asyncio.sleep(0.25)

    @mcp.tool()
    async def ostim_stop_scene(thread_id: int) -> str:
        """Request a faded stop for a thread from ostim_start_scene, including NPC-only threads."""
        if not 0 <= thread_id < 2**31:
            raise GameError("thread_id must be a nonnegative OStim thread ID")
        async with story_actions:
            epoch = (await native("Events.snapshot")).get("loadEpoch")
            await native("OStim.thread", action="stop", threadId=thread_id, loadEpoch=epoch,
                         retry_on_disconnect=False)
            return json.dumps({"stopRequested": True, "threadId": thread_id})

    @mcp.tool()
    async def osv_story(story: str | None = None, actor: str | None = None, steps: list[str] | None = None,
                        until_beat: str | None = None, max_steps: int = 40, timeout_s: float | None = None,
                        choices: list[int | str] | None = None, start_prompt: str | None = None,
                        finish: bool = False, version: str | None = None, variant: str | None = None,
                        pause_on_fx: bool = False) -> str:
        """Start an OStim VN story or drive an active one. actor is an optional placed hex NPC ref.
        version is the exact script ID to start. variant is a suffix, e.g. story=example variant=f starts
        example-f. With story alone OStim VN can select a compatible version automatically.
        steps are explicit "next" or "choose <index>" operations. With choices, drive to the end
        (or until_beat) using the supplied zero-based indexes in order. Without choices, until_beat
        repeats Next and stops at choices. pause_on_fx drives to the next fx_ beat so you can take a
        screenshot before advancing again. It also stops at a choice if no choices route was supplied.
        steps=[] without a drive target reports whether a choice is showing.
        With no story argument it drives the story that is running; when none is, it returns at once with
        reason no-story-running. To wait for a dialogue-triggered story to become active, pass timeout_s
        (at most that long; default 60 when start_prompt is given) or start_prompt; when none starts
        the reply has storyState and storyPending (what the booked story waits for: place, hour window). start_prompt
        optionally selects Here or Follow me on the matching story-location prompt as it appears.
        Dismisses tutorials during startup and steps. timeout_s bounds each wait and max_steps
        bounds automatic driving. Returns wait timings, popup actions and the step trail.
        finish=true: when the drive reached the story's last line (ended, or the panel shows only Replay / Finish)
        it goes past it (Finish pick, else one more Next, then the clean-end checks) so the quest stage and flags
        really apply; reply `finished`, `endChoiceNote`, `cleanEnd`."""
        if version is not None and variant is not None:
            raise GameError("supply version or variant")
        if variant is not None:
            if not story or not re.fullmatch(r"-?[A-Za-z0-9_]+", variant):
                raise GameError("variant needs a story and a suffix such as f or -f")
            version = f"{story}-{variant.lstrip('-')}"
        if version is not None and not COMMAND_ID.fullmatch(version):
            raise GameError("version is an exact story script ID")
        start_key = version if version is not None else story
        if choices is not None:
            if steps:
                raise GameError("choices and explicit steps are separate modes")
            if len(choices) > 200 or any(not re.fullmatch(r"[0-9]{1,10}", str(index)) or
                                         int(index) >= 2**31 for index in choices):
                raise GameError("choices takes up to 200 nonnegative indexes (numbers or strings)")
            choices = [int(index) for index in choices]
        check_choice = steps == [] and choices is None and not until_beat and not pause_on_fx and not finish
        steps = [step.strip() for step in steps or []]
        if len(steps) > 200 or any(not story_driver.STEP.fullmatch(step) or
                                   step.startswith("choose ") and int(step.split()[1]) >= 2**31 for step in steps):
            raise GameError('steps takes up to 200 entries of "next" or "choose <index>"')
        wait_for_start = start_key is None and (timeout_s is not None or start_prompt is not None)
        if timeout_s is None:
            timeout_s = 60
        if not 1 <= max_steps <= 200 or not 0 < timeout_s <= 120:
            raise GameError("max_steps must be 1 to 200 and timeout_s in (0, 120]")
        if actor is not None and start_key is None:
            raise GameError("actor requires story")
        if start_prompt not in {None, "Here", "Follow me"} or (start_prompt and start_key is not None):
            raise GameError("start_prompt is Here or Follow me and applies to dialogue-triggered stories")

        async with story_actions:
            state = {"ok": True, "trail": [], "waits": [], "popups": []}
            session = manager.session_id
            epoch = (await native("Events.snapshot")).get("loadEpoch")

            async def tutorial():
                if manager.session_id != session:
                    raise GameError("the game session changed during osv_story")
                if not manager.has_method("UI.isMenuOpen") and not manager.has_method("UI.listMenus"):
                    return
                closed = await dismiss_tutorial()
                if closed.get("menu"):
                    state["popups"].append(closed)

            if start_key is not None:
                cursor = json.loads(await ostim_wait("mark"))["cursor"]
                started = await call_osv("start", start_key, timeout_s=timeout_s, actor=actor, load_epoch=epoch)
                if not started.get("started"):
                    state.update(ok=False, start=started)
                    if started["ok"]:
                        state["check"] = await call_osv("check", start_key, actor=actor, load_epoch=epoch)
                    return json.dumps(state)
                # StartScript returns the new thread ID. The log may only name the resolved version,
                # so correlate by that ID and the pre-command cursor.
                scene = json.loads(await wait_scene("start", version=version, thread_id=started["value"],
                                                    since=cursor, timeout_s=timeout_s, _tick=tutorial))
                state["waits"].append({"for": "story-overlay", "ms": scene.get("waitedMs")})
                state.update(start=started, scene=scene["state"], ok=scene["ok"])
                if not state["ok"]:
                    return json.dumps({**state, "reason": scene["reason"]})
                state.update(story=story or scene["state"]["story"], version=scene["state"]["version"])
                if scene["state"].get("beat"):
                    state["beat"] = scene["state"]["beat"]
                elif until_beat and not steps:
                    try:
                        scripts = await asyncio.to_thread(web_read, web_port(), "scripts")
                        state["beat"] = scripts.get(state["version"], {}).get("start")
                    except (GameError, OSError, ValueError):
                        pass
            else:
                began = time.monotonic()
                deadline = began + (timeout_s if wait_for_start else 0)
                selected_prompt = False
                while True:
                    await tutorial()
                    playing = await call_osv("playing", timeout_s=max(1 if not wait_for_start else 0, min(3, deadline - time.monotonic())),
                                             load_epoch=epoch)
                    if playing.get("value") or not playing["ok"] or time.monotonic() >= deadline:
                        break
                    if start_prompt and not selected_prompt:
                        box = await native("UI.messageBox")
                        button = next((item["text"] for item in (box.get("buttons") or [])
                                       if item["text"].strip().casefold() == start_prompt.casefold()), None)
                        if (box.get("open") and button and
                                box["text"].strip().rstrip("?").casefold() == "where should the story begin"):
                            await native("UI.messageBoxSelect", text=button, messageText=box["text"],
                                         retry_on_disconnect=False)
                            state["popups"].append({"menu": "MessageBoxMenu", "text": box["text"], "button": button})
                            selected_prompt = True
                    await asyncio.sleep(min(0.4, max(0, deadline - time.monotonic())))
                state["waits"].append({"for": "active-story", "ms": round((time.monotonic() - began) * 1000)})
                if not playing.get("value"):
                    failed = {**state, "ok": False, "reason": playing.get("reason", "no-active-story"),
                              "waitedS": round(time.monotonic() - began, 1)}
                    if not wait_for_start and playing["ok"]:
                        failed.update(reason="no-story-running",
                                      hint="no story is running; pass timeout_s to wait for a dialogue-triggered one, "
                                           "or start one with story=")
                    with suppress(Exception):
                        await pending_hint(failed, time.monotonic() - began)
                    return json.dumps(failed)
                state.update(story=playing.get("story") or playing["value"], version=playing["value"])
            if check_choice:
                panel = {}
                if manager.has_method("VN.overlay"):
                    with suppress(GameError):
                        panel = await native("VN.overlay", action="read", retry_on_disconnect=False)
                if shown := panel.get("choices"):
                    return json.dumps({**state, "stoppedAt": "choice", "shownChoices": shown})
                return json.dumps({**state, "ok": False,
                                   "reason": "no-choice-showing" if panel.get("open") else "choice-state-unavailable",
                                   "hint": "Use steps=['next'] for one beat, until_beat for a named beat, "
                                           "or pause_on_fx for the next fx_ beat."})
            result = await story_driver.drive_story(partial(console_result, load_epoch=epoch), state, steps,
                                                    until_beat, max_steps, timeout_s, choices, tutorial,
                                                    pause_on_fx=pause_on_fx)
            if finish and result.get("stoppedAt") != "fx" and manager.has_method("VN.overlay"):
                with suppress(GameError):
                    panel = await native("VN.overlay", action="read", retry_on_disconnect=False)
                    shown = [{"index": i + 1, "text": c.get("text") if isinstance(c, dict) else c}
                             for i, c in enumerate(panel.get("choices") or [])]
                    at_end = panel.get("open") and (panel.get("end") or (shown and all(
                        TERMINAL_CHOICE.match(o["text"] or "") for o in shown)))
                    if at_end and (not shown or all(TERMINAL_CHOICE.match(o["text"] or "") for o in shown)):
                        note, cleaned = await close_story_end(shown)
                        result.update(finished=bool(cleaned.get("panelClosed")), endChoiceNote=note, cleanEnd=cleaned)
                    elif panel.get("open"):
                        result["finished"] = False
                        result["finishNote"] = "the story is not at its last line (choices or more lines are showing): nothing to finish yet"
            if result.get("ended") and manager.has_method("Actor.releaseHolds"):
                result["released"] = await native("Actor.releaseHolds", loadEpoch=epoch, retry_on_disconnect=False)
            return json.dumps(result)

    return ostim_wait, read_flags
