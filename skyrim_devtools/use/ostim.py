"""Wait for the OStim VN log's player thread and overlay lifecycle markers."""

import asyncio
import json
from pathlib import Path
import re
import time

from .manager import GameError

META = re.compile(r"scene start \(thread (\d+)\): metadata \[([^]]*)\]")
VERSION = re.compile(r"scene start \(thread (\d+)\): story (\S+) plays its version (\S+)")
START = re.compile(r"scene start \(thread (\d+), ([^)]*)\)(.*)")
SCRIPT = re.compile(r" - script (\S+)")
END = re.compile(r"scene end \(thread (\d+)\)")
RUN = re.compile(r"ModEvent OSV_ScriptRun(Start|End) \((\{.*\}),\s*(-?\d+(?:\.\d+)?)\)")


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


def register(mcp, manager):
    @mcp.tool()
    async def ostim_wait(action: str, story: str | None = None, version: str | None = None,
                         run_id: str | None = None, thread_id: int | None = None,
                         since: dict | None = None, timeout_s: float = 30,
                         wait_for_overlay: bool = True) -> str:
        """OStim VN log synchronization. action=mark returns a cursor to capture BEFORE selecting a trigger.
        action=start waits for the real matching scene and, by default, its VN overlay. action=end waits
        for the matching OStim thread to end and, by default, the overlay to hide. Pass the mark as since
        to ignore older starts, and pass run_id from start to select the exact run on end. story filters
        the requested story, version the selected version. Returns the latest matching state on timeout.
        Requires the local adapter's OStim VN log path or a readable ostimLog config path."""
        if action not in ("mark", "start", "end"):
            raise GameError("action is mark, start or end")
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
                return json.dumps({"ok": bool(ok), "reason": None if ok else "timeout",
                                   "state": hit, "waitedMs": round(elapsed * 1000)})
            await asyncio.sleep(min(0.15, max(0, deadline - time.monotonic())))

    return ostim_wait
