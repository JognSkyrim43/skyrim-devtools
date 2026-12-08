"""One long-lived game session shared by every MCP tool call.

The manager owns the Windows host session, the SSH tunnel, the WebSocket and a background keepalive.
When the link drops it asks the host whether the game is still alive: a live game is reconnected, a
dead one is reported with the host's phase and reason so the caller can decide to start again.
"""

import asyncio
from collections import deque
import contextlib
from pathlib import Path
import re
import shutil
import subprocess
import time

from ..client import MAX_MESSAGE, TIMEOUT, ConnectionLost, RpcError, Session, observe
from ..smoke import ACTIVE, LogonInactive, WindowsHost, require_active_logon
from . import hang
from .health import HealthWatch

KEEPALIVE_SECONDS = 15
HEALTH_SAMPLE_SECONDS = 60
START_RETRIES = 2
# a launch that reaches the main menu late is a hung start (loading spinner that never closes), not a slow one
STALL_RETRIES = 1
MENU_TIMEOUT = 45
VANITY_OFF_SECONDS = 86400.0
EVENT_BUFFER = 5000
# console lines are already returned by the console tool, so subscribing would only add noise
QUIET_EVENTS = {"console"}
# delivered to listeners only: alerts reach the agent through the alerts field, not the event buffer
ALERT_EVENTS = {"alertRaised", "alertCleared"}
NOT_READY = -32004
KEEP_OPEN = {"HUD Menu", "Cursor Menu", "Main Menu", "Fader Menu", "LoadWaitSpinner", "Mist Menu"}
HINTS = {
    -32004: "the game is not ready yet (still starting, or no save is loaded); retry shortly",
    -32005: "the world was reloaded since you last looked; take a fresh snapshot",
    -32006: "the plugin's input hook is not available",
    -32007: "the console is not available yet",
    -32008: "the game did not answer in time (it may be loading or stalled)",
    -32010: "not found (unknown menu name or save name)",
}


def input_ready(snapshot):
    """The post-load result precedes the fade, and busy snapshots carry cached menus."""
    return bool(snapshot.get("playable") and not snapshot.get("uiBusy") and
                all(menu["name"] != "Fader Menu" for menu in snapshot.get("menus", [])))


def curated_methods():
    """Native methods the curated MCP tools call, read from the tool sources so the list cannot go stale."""
    names = set()
    for source in Path(__file__).parent.glob("*.py"):
        names.update(re.findall(r'\bnative\(\s*"([A-Za-z]+\.[A-Za-z]+)"', source.read_text(encoding="utf-8")))
    return sorted(names)


# The plugin API level this client needs (native/build_info.h kApiLevel). Older DLLs lack methods or parameters
# that curated tools now send, so the server says "redeploy" up front instead of failing one tool at a time.
REQUIRED_API_LEVEL = 5
DEFAULT_REDEPLOY = ("stop the game (game_stop), rebuild and deploy the plugin (tools/pc-build --deploy, or on a local "
                    "MO2 host: powershell -ExecutionPolicy Bypass -File tools/deploy-local.ps1 -ModDir <mod folder>), "
                    "then game_start")


def redeploy_hint(config=None):
    return (config or {}).get("pluginRedeploy") or DEFAULT_REDEPLOY


def plugin_report(info, methods, config=None):
    """Identify the plugin build and say plainly when it cannot serve the tools of this client."""
    build = info.get("pluginBuild")
    level = info.get("apiLevel")
    missing = [name for name in curated_methods() if name not in methods]
    old_level = (level or 0) < REQUIRED_API_LEVEL
    report = {"buildId": build, "apiLevel": level, "requiredApiLevel": REQUIRED_API_LEVEL, "missingMethods": missing,
              "stale": bool(missing) or build is None or old_level}
    hint = redeploy_hint(config)
    if build is None:
        report["warning"] = ("the plugin DLL on the host predates build identification: it is older than this client. "
                             f"To fix: {hint}")
    elif missing:
        report["warning"] = (f"the plugin DLL is older than this client: {len(missing)} curated method(s) are missing "
                             f"({', '.join(missing[:8])}{', ...' if len(missing) > 8 else ''}); tools that wrap them fail "
                             f"and tools that exist in both builds may behave differently. To fix: {hint}")
    elif old_level:
        report["warning"] = (f"the plugin DLL is older than this client (API level {level or 'none'} < "
                             f"{REQUIRED_API_LEVEL}): some tools send parameters it rejects. To fix: {hint}")
    if report["stale"]:
        report["fix"] = hint
    return report


# calls after which the journal lags a few seconds behind the game (a stage set, a topic or story pick)
JOURNAL_CHANGING = re.compile(
    r"(Console\.execute\s+(setstage|completequest|setobjective\w*|startquest|resetquest)(?!\w)"
    r"|Dialogue\.select(?!\w)|VN\.overlay\s+(pick|forward)(?!\w))", re.IGNORECASE)


class GameError(RuntimeError):
    """A failure to report to the playtester as-is."""

    rpc_code = None  # the plugin's error code when the failure came from a native call
    rpc_data = None


STUCK_CODE = -32011


class StartStalled(GameError):
    """The game was running but never reached the main menu."""


def describe_rpc_error(error):
    text = f"{error} ({HINTS[error.code]})" if error.code in HINTS else str(error)
    if error.data:
        text += f" data={error.data}"
    return text


async def default_connect(port, token):
    from websockets.asyncio.client import connect

    return await connect(
        f"ws://127.0.0.1:{port}/rpc", additional_headers={"Authorization": f"Bearer {token}"},
        max_size=MAX_MESSAGE, open_timeout=10, ping_interval=None,
    )


def compact_event(event):
    return {"type": event.get("type"), "seq": event.get("seq"), "epoch": event.get("epoch"),
            "data": event.get("data")}


class GameManager:
    def __init__(self, config, host=None, connect=default_connect, keepalive=KEEPALIVE_SECONDS):
        self.config = config
        self.host = host or WindowsHost(config)
        self._connect = connect
        self.keepalive_seconds = keepalive
        self.event_listeners = []
        self.lock = asyncio.Lock()
        self.listeners = []  # callbacks(compact_event) for every native event, kept across game restarts
        self.reset()

    def reset(self):
        self.phase = "idle"
        self.session = None
        self.session_id = None
        self.token = None
        self.port = None
        self.tunnel = None
        self.info = {}
        self.methods = {}
        self.mode = None
        self.crash = None
        self.start_retries = []
        self.keepalive_task = None
        self.events = deque(maxlen=EVENT_BUFFER)
        self.event_total = 0
        self.drain_cursor = 0
        self.subscribed = []
        self.stale_cleared = []
        self.launch = None
        self.health_watch = HealthWatch(self.config)
        self.health_sampled = 0.0
        self.hang_evidence = None  # what preserve_hang_evidence saved for the current session

    @property
    def alive(self):
        return self.session is not None and self.phase == "running"

    def _on_event(self, event):
        compact = compact_event(event)
        for listener in self.event_listeners:
            try:
                listener(compact)
            except Exception:  # a broken listener must not cost the agent its event stream
                pass
        if compact["type"] in ALERT_EVENTS:
            return
        self.events.append(compact)
        self.event_total += 1
        for listener in list(self.listeners):
            try:
                listener(compact)
            except Exception:
                pass

    def note_warning(self, code, message):
        """Put a tool-side warning into the event buffer, where events_drain and the timeline can see it."""
        self._on_event({"type": "warning", "seq": None, "epoch": None, "data": {"code": code, "message": message}})

    def events_since(self, cursor):
        """Buffered events with absolute index >= cursor, plus how many were lost to the ring."""
        first = self.event_total - len(self.events)
        start = max(cursor, first)
        items = list(self.events)[start - first:]
        return items, max(0, first - cursor)

    def drain_events(self, types=None, limit=200):
        items, lost = self.events_since(self.drain_cursor)
        taken = []
        consumed = 0
        for item in items:
            if types and item["type"] not in types:
                consumed += 1
                continue
            if len(taken) >= limit:
                break
            taken.append(item)
            consumed += 1
        self.drain_cursor = max(self.drain_cursor, self.event_total - len(items)) + consumed
        return taken, lost, len(items) - consumed

    def launch_plan(self, playtest_mode=None):
        plan = getattr(self.host, "launch_plan", None)
        if plan is not None:
            return plan(playtest_mode)
        if playtest_mode is True:
            raise GameError("this host does not provide optional playtest overrides")
        return {"profile": None, "playtestMode": False, "pendingOverrides": []}

    async def start(self, headless=True, save=None, playtest_mode=None):
        """Launch the game. The engine occasionally dies within a second of launch (a null call on its audio
        thread, before any plugin code runs); such a start is repeated up to START_RETRIES times and reported
        under `startRetries`. A running game is reused; with `save`, that save is loaded in the same process."""
        async with self.lock:
            reused = self.alive
            if reused:
                result = await self._status_locked(note="game already running; reusing the session")
        if reused:
            if save:
                # outside the lock: a link recovery during the load takes it
                result["loadedSave"] = await self.load_save("Session.loadSave", name=save)
                result["note"] = "game already running; reused the session and loaded the save"
            return result
        async with self.lock:
            if self.alive:
                return await self._status_locked(note="game already running; reusing the session")
            if self.session_id and self.phase in {"crashed", "failed"}:
                # the next launch overwrites the plugin logs of the game that just died or hung
                await self.preserve_hang_evidence("relaunch", copy_always=True)
            plan = self.launch_plan(playtest_mode)
            retries = []
            stalls = early_deaths = 0
            while True:
                await self._teardown()
                self.reset()
                self.start_retries = retries
                self.phase = "starting"
                self.mode = "headless" if headless else "windowed"
                self.launch = plan
                try:
                    loaded = await self._launch(save)
                    break
                except BaseException as error:
                    if isinstance(error, StartStalled) and stalls < STALL_RETRIES:
                        stalls += 1
                        retries.append({"stalled": str(error)})
                        await self._release_game()
                        continue
                    early = await self._died_early(error)
                    if early:
                        retries.append(early)
                        if early_deaths < START_RETRIES:
                            early_deaths += 1
                            await self._close_link()
                            continue
                    await self._abort(error)
                    if isinstance(error, (GameError, asyncio.CancelledError)):
                        raise
                    raise GameError(f"game_start failed: {type(error).__name__}: {error}") from error
            result = await self._status_locked(note="game started")
            if loaded is not None:
                result["loadedSave"] = loaded
            return result

    async def _died_early(self, error):
        """The crash summary when the game died during startup (so a fresh launch is worth trying), else None."""
        if isinstance(error, (asyncio.CancelledError, KeyboardInterrupt)) or not self.session_id:
            return None
        status = await self._host_status()
        if isinstance(error, (ConnectionLost, OSError)):
            # the socket drops a moment before the host notices the process is gone
            for _ in range(10):
                if status.get("phase") != "running":
                    break
                await asyncio.sleep(0.5)
                status = await self._host_status()
        if status.get("phase") != "crashed":
            return None
        self.crash = {"hostPhase": "crashed", "reason": status.get("reason"), "exitCode": status.get("exitCode")}
        await self._attach_crash_log(status)
        crash, self.crash = self.crash, None
        log = crash.get("log")
        if log and not log.get("archivedAs"):
            await self._archive_local_crash(log)
        return crash

    async def _archive_local_crash(self, log):
        """Preserve the local adapter's full crash log in this attempt's existing run directory."""
        config = getattr(self.host, "cfg", {})
        source_dir, runs_dir = config.get("crashDir"), config.get("runsDir")
        filename = log.get("file")
        if not (source_dir and runs_dir and filename and re.fullmatch(r"crash-[A-Za-z0-9_.-]+\.log", filename)):
            return
        run = Path(runs_dir) / self.session_id
        if not run.is_dir():
            return
        evidence = run / "evidence"
        try:
            evidence.mkdir(exist_ok=True)
            await asyncio.to_thread(shutil.copyfile, Path(source_dir) / filename, evidence / filename)
        except OSError as error:
            log["archiveError"] = str(error)
        else:
            log["archivedAs"] = f"evidence/{filename}"

    async def _release_game(self):
        """Stop the hung game and wait until its process and files are released, so the relaunch is clean."""
        await self._close_link()
        await self.preserve_hang_evidence("stalled-start", copy_always=True)
        if self.session_id:
            with contextlib.suppress(Exception):
                await self.host.stop(self.session_id, grace=5)
        with contextlib.suppress(Exception):
            await self.host.wait_idle()

    async def _launch(self, save):
        wait_idle = getattr(self.host, "wait_idle", None)
        if wait_idle is not None:
            # Each attempt rechecks the external process and lease state before launch.
            await wait_idle()
        try:
            await require_active_logon(self.host)
        except LogonInactive as error:
            raise GameError(str(error)) from None
        start_options = {"playtest_mode": self.launch["playtestMode"]} if hasattr(self.host, "launch_plan") else {}
        bootstrap = await self.host.command("start", mode=self.mode, **start_options)
        self.session_id, self.token, self.port = bootstrap["sessionId"], bootstrap["token"], bootstrap["port"]
        self.stale_cleared = list(bootstrap.get("staleCleared") or [])
        if not re.fullmatch("[a-f0-9]{32}", self.session_id) or not re.fullmatch("[a-f0-9]{64}", self.token):
            raise GameError("Invalid session bootstrap from the host")
        await self.host.wait_ready(self.session_id)
        # a link that drops while the plugin is still coming up is reopened; a dead game is left to start()
        for attempt in range(4):
            try:
                await self._attach(startup=True)
                self.info = await observe(self._get_info, lambda s: s["dataLoaded"], "Game data", 120)
                await self._subscribe()
                break
            except (ConnectionLost, OSError):
                if attempt == 3 or (await self._host_status()).get("phase") != "running":
                    raise
                await self._close_link()
                await asyncio.sleep(1)
        try:
            await observe(self._snapshot_raw, lambda s: any(m["name"] == "Main Menu" for m in s["menus"]), "Main menu",
                          self.config.get("menuTimeout", MENU_TIMEOUT))
        except (TimeoutError, asyncio.TimeoutError) as error:
            raise StartStalled("the game never reached the main menu (loading spinner did not close)") from error
        await self._quiet_vanity_camera()
        self.phase = "running"
        self.keepalive_task = asyncio.create_task(self._keepalive())
        if save:
            return await self.load_save("Session.loadSave", name=save, _call=self.session.call)

    async def _quiet_vanity_camera(self):
        """The idle orbit camera starts after a couple of minutes without input, which is most of an agent's
        thinking time, and turns screenshots and recordings into a slow spin. Config vanityCamera=true keeps it."""
        if self.config.get("vanityCamera") or "Setting.set" not in self.methods:
            return
        with contextlib.suppress(RpcError, TimeoutError, asyncio.TimeoutError):
            await self.session.call("Setting.set", name="fAutoVanityModeDelay:Camera", value=VANITY_OFF_SECONDS)

    async def _get_info(self):
        info = await self.session.call("Session.getInfo")
        self.methods = {item["name"]: item for item in info.get("methods", [])}
        return info

    async def _snapshot_raw(self):
        # while the UI thread is still starting, a deadline miss means "not yet", not failure
        try:
            return await self.session.call("Events.snapshot")
        except RpcError as error:
            if error.code == TIMEOUT:
                raise RpcError(NOT_READY, "UI not answering yet") from error
            raise

    async def _attach(self, *, startup=False):
        self.tunnel = await self.host.tunnel(self.port)
        # On a large modlist the process can exist for a while before the plugin listens.
        budget = getattr(self.host, "plugin_listen_timeout", 24) if startup else 6
        deadline = time.monotonic() + budget
        next_status = time.monotonic() + 1
        while True:
            try:
                socket = await self._connect(self.host.local_port, self.token)
                break
            except OSError as error:
                now = time.monotonic()
                if now >= deadline:
                    if startup:
                        raise GameError(f"Skyrim started but the plugin did not listen within {budget:g} s") from error
                    raise
                if startup and now >= next_status:
                    if (await self._host_status()).get("phase") != "running":
                        raise
                    next_status = now + 1
                await asyncio.sleep(min(0.3, deadline - now))
        self.session = Session(socket, self.session_id, event_limit=1)
        self.session.on_event(self._on_event)

    async def _subscribe(self):
        listed = await self.session.call("Events.list")
        names = [item["type"] for item in listed]
        self.subscribed = [name for name in names if name not in QUIET_EVENTS] or ["menuOpenClose", "loadGame", "cellChange"]
        await self.session.call("Events.subscribe", types=self.subscribed)

    async def load_save(self, method, wait=True, *, _call=None, **params):
        """Load once, optionally dismiss a host-specific load prompt, and wait out the fade."""
        call = _call or self.call
        if not wait:
            return await call(method, timeout=120, wait=False, **params)

        checkpoint = getattr(self.host, "save_load_checkpoint", None)
        mark = checkpoint() if checkpoint else None
        began = time.monotonic()
        result = await call(method, timeout=120, wait=True, **params)
        started = time.monotonic()

        async def state():
            if _call:
                return await self._snapshot_raw()
            try:
                return await self.call("Events.snapshot")
            except GameError as error:
                if getattr(error, "rpc_code", None) in (NOT_READY, TIMEOUT):
                    raise RpcError(NOT_READY, "UI not answering yet") from error
                raise

        prompt = await self.host.finish_save_load(call, mark) if mark is not None else None
        epoch = result.get("loadEpoch")
        await observe(state, lambda s: input_ready(s) and (epoch is None or s.get("loadEpoch") == epoch),
                      "Post-load fade", 90)
        result["playable"] = True
        result["loadMs"] = round((started - began) * 1000)
        result["postLoadMs"] = round((time.monotonic() - started) * 1000)
        if prompt:
            result["loadPrompt"] = prompt
        return result

    async def _keepalive(self):
        while True:
            await asyncio.sleep(self.keepalive_seconds)
            if self.session is None:
                return
            if time.monotonic() - self.health_sampled >= HEALTH_SAMPLE_SECONDS:
                # sampled in the background so the growth rate is known even if nobody asks for the status
                await self.sample_health()
            try:
                await self.session.call("Session.ping", timeout=20)
            except (ConnectionLost, OSError, TimeoutError, RpcError, asyncio.TimeoutError):
                async with self.lock:
                    if self.phase == "running":
                        await self._recover()
                return

    async def sample_health(self):
        """Read the game process health from the host; never raises (a failed read is reported, not fatal)."""
        self.health_sampled = time.monotonic()
        try:
            async with asyncio.timeout(20):
                raw = await self.host.command("health")
        except Exception as error:
            return {"error": f"health read failed: {type(error).__name__}"}
        health = self.health_watch.record(raw)
        return health if health is not None else {"running": False}

    async def _host_status(self):
        try:
            return await self.host.command("status", self.session_id)
        except Exception as error:
            return {"phase": "unknown", "reason": f"host status failed: {error}"}

    async def _recover(self):
        """Link lost: reconnect if the game is still alive, otherwise record how it ended."""
        status = await self._host_status()
        if status.get("phase") in ACTIVE:
            try:
                await self._close_link()
                await self._attach()
                await self._get_info()
                await self._subscribe()
                self.keepalive_task = asyncio.create_task(self._keepalive())
                return True
            except Exception as error:
                status = {**status, "reason": f"reconnect failed: {error}"}
        self.crash = {"hostPhase": status.get("phase"), "reason": status.get("reason"),
                      "exitCode": status.get("exitCode")}
        await self._attach_crash_log(status)
        self.phase = "crashed"
        await self._close_link()
        return False

    async def _attach_crash_log(self, status):
        """Add the crash logger's verdict (exception and top frames, by module and Address Library id) to self.crash."""
        if not self.session_id or not self.crash:
            return
        log = None
        try:
            evidence = {}
            if status.get("evidence"):
                evidence = await self.host.command("evidence", self.session_id)
            logs = evidence.get("crashLogs") or []
            if not logs and status.get("phase") in {"crashed", "exited", "forced"}:
                logs = (await self.host.command("crashes"))[:1]
            log = logs[0] if logs else None
        except Exception:
            return
        if log:
            self.crash["sessionId"] = self.session_id
            exception = (log.get("exception") or "").split("\t")[0]
            self.crash["log"] = {"file": log.get("name"), "exception": exception, "topFrames": log.get("topFrames", [])}
            if log.get("archivedAs"):
                self.crash["log"]["archivedAs"] = log["archivedAs"]

    async def _close_link(self):
        session, self.session = self.session, None
        if session is not None:
            session._reader.cancel()
            with contextlib.suppress(Exception):
                await session.socket.close()
        tunnel, self.tunnel = self.tunnel, None
        if tunnel is not None and tunnel.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                tunnel.terminate()
            with contextlib.suppress(Exception):
                await tunnel.wait()

    async def _abort(self, error):
        self.phase = "failed"
        self.crash = {"hostPhase": "start-failed", "reason": str(error), "exitCode": None}
        task = self.keepalive_task
        self.keepalive_task = None
        if task and task is not asyncio.current_task():
            task.cancel()
        await self._close_link()
        if self.session_id:
            with contextlib.suppress(Exception):
                await self.host.stop(self.session_id)

    async def _teardown(self):
        task, self.keepalive_task = self.keepalive_task, None
        if task is not None:
            task.cancel()
        await self._close_link()

    async def _close_game_menus(self):
        """Shutting the game down with a gameplay menu open crashed it, so close those first (best effort)."""
        if self.session is None or self.session._closed is not None:
            return
        try:
            state = await self.session.call("Events.snapshot", timeout=8)
            for menu in state["menus"]:
                if menu["name"] not in KEEP_OPEN:
                    await self.session.call("UI.closeMenu", timeout=8, name=menu["name"], wait=True)
        except Exception:
            pass

    async def stop(self, grace=12):
        """Quit the game; the host asks it to close and kills it when it has not exited after `grace` seconds.
        The result's `path` says which way it ended: graceful, killed-after-Ns, closing-crashed or crashed."""
        async with self.lock:
            if self.session_id is None or self.phase in {"idle", "stopped"}:
                return {"phase": self.phase, "note": "no game is running"}
            task, self.keepalive_task = self.keepalive_task, None
            if task is not None:
                task.cancel()
            # before anything is closed or killed: a hung game gets its thread dump and log copy while it still exists
            evidence = await self.preserve_hang_evidence("stop")
            await self._close_game_menus()
            # stop through the host first: dropping the socket beforehand makes the game exit on its own,
            # which the host then records as an unrequested exit instead of a clean stop
            try:
                result = await self.host.stop(self.session_id, grace=grace)
            except Exception as error:
                result = {"phase": "unknown", "reason": str(error)}
            await self._close_link()
            self.phase = "stopped"
            clean = result.get("phase") == "stopped" and result.get("exitCode") == 0
            path = result.get("stopPath") or ("graceful" if clean else result.get("phase") or "unknown")
            outcome = {"phase": "stopped", "cleanExit": clean, "path": path,
                       "host": {k: result.get(k) for k in ("phase", "exitCode", "reason")}}
            if "playtestMode" in result:
                outcome["playtestMode"] = result["playtestMode"]
            if result.get("phase") in {"forced", "crashed"}:
                evidence = await self.preserve_hang_evidence("after-kill", copy_always=True) or evidence
            if evidence:
                outcome["hangEvidence"] = evidence
            if result.get("phase") == "crashed":
                self.crash = {"hostPhase": result.get("phase"), "reason": result.get("reason"),
                              "exitCode": result.get("exitCode")}
                await self._attach_crash_log(result)
                outcome["crash"] = self.crash
            return outcome

    def _evidence_dirs(self):
        """(SKSE log folder, this run's evidence folder) for a host on this PC, else None.
        A remote host.ps1 run saves its own evidence in the run folder on the game PC."""
        config = getattr(self.host, "cfg", None) or {}
        crash_dir, runs_dir = config.get("crashDir"), config.get("runsDir")
        if not (self.session_id and crash_dir and runs_dir) or hasattr(self.host, "ssh"):
            return None
        return Path(crash_dir), Path(runs_dir) / self.session_id / "evidence"

    async def _not_responding(self):
        try:
            async with asyncio.timeout(20):
                health = await self.host.command("health")
        except Exception:
            return False
        return health.get("running") is not False and health.get("responding") is False

    async def preserve_hang_evidence(self, label, *, copy_always=False, force=False, dump=None):
        """Save what explains a hang before the next launch overwrites it: CrashLogger's thread dump (only when the
        game window is not responding) and a copy of the SKSE log folder into the run's evidence folder.
        `copy_always` copies the logs even when the game answers (a crash, a kill, a relaunch); one capture is made
        per session unless `force`; `dump` overrides the not-responding test for the thread dump.
        Never raises. Returns the outcome, or None when there is nothing to do."""
        dirs = self._evidence_dirs()
        if dirs is None:
            return None
        if self.hang_evidence and self.hang_evidence.get("sessionId") == self.session_id and not force:
            return None
        hung = await self._not_responding()
        if not (hung or copy_always):
            return None
        crash_dir, evidence_dir = dirs
        try:
            outcome = await hang.preserve(crash_dir, evidence_dir, label, dump=hung if dump is None else dump)
        except Exception as error:
            outcome = {"label": label, "error": f"{type(error).__name__}: {error}"}
        outcome.update(sessionId=self.session_id, notResponding=hung)
        self.hang_evidence = outcome
        self.note_warning("hangEvidence", f"saved {outcome.get('path', 'nothing')} (not responding: {hung})")
        return outcome

    async def stop_stray(self):
        """Stop a game this manager does not track, such as one started by a script that has since died."""
        with contextlib.suppress(Exception):
            await self.host.stop_active()

    async def call(self, method, timeout=None, *, retry_on_disconnect=True, **params):
        """Call a native method; transparently recovers a dropped link once."""
        if self.phase == "crashed":
            raise GameError(self._crash_text())
        if not self.alive:
            raise GameError(f"no game is running (phase: {self.phase}); call game_start first")
        if JOURNAL_CHANGING.match(f"{method} {params.get('command') or ''} {params.get('action') or ''}"):
            self.journal_dirty_at = time.monotonic()  # journal_read then settles by itself (batch 9)
        for attempt in range(2):
            try:
                return await self.session.call(method, timeout=timeout, **params)
            except RpcError as error:
                failure = GameError(describe_rpc_error(error))
                failure.rpc_code = error.code
                failure.rpc_data = error.data
                raise failure from error
            except (ConnectionLost, OSError) as error:
                async with self.lock:
                    if self.phase == "running" and (self.session is None or self.session._closed is not None):
                        recovered = await self._recover()
                    else:
                        recovered = self.alive
                if not recovered:
                    raise GameError(self._crash_text()) from error
                if not retry_on_disconnect:
                    raise GameError(f"connection lost during {method}; it may already have run") from error
                if attempt:
                    raise GameError(f"connection lost during {method}") from error
        raise GameError(f"connection lost during {method}")

    def _crash_text(self):
        crash = self.crash or {}
        return (f"the game is gone (host phase {crash.get('hostPhase')}, reason {crash.get('reason')}, "
                f"exit code {crash.get('exitCode')}); call game_start to launch it again")

    def has_method(self, name):
        return name in self.methods

    async def _status_locked(self, note=None):
        result = {"phase": self.phase}
        if note:
            result["note"] = note
        if self.session_id:
            result.update(sessionId=self.session_id, mode=self.mode)
        if self.launch is not None:
            result["launch"] = self.launch
        if self.crash:
            result["crash"] = self.crash
        if self.start_retries:
            result["startRetries"] = self.start_retries
        if self.alive:
            result["info"] = {key: self.info.get(key) for key in
                              ("protocol", "dataLoaded", "loadEpoch", "headless", "capabilities") if key in self.info}
            result["methodCount"] = len(self.methods)
            result["plugin"] = plugin_report(self.info, self.methods, self.config)
            if result["plugin"].get("warning"):
                result["warning"] = result["plugin"]["warning"]
            result["bufferedEvents"] = self.event_total - self.drain_cursor
        if self.stale_cleared:
            result["staleCleared"] = self.stale_cleared
        return result

    async def status(self):
        """Phase plus, for a live game, a fresh probe so a silent crash is noticed now."""
        if self.alive:
            try:
                self.info = await self._get_info()
            except (ConnectionLost, OSError, RpcError, TimeoutError):
                async with self.lock:
                    if self.phase == "running":
                        await self._recover()
        result = await self._status_locked()
        recovery_status = getattr(self.host, "override_recovery_status", None)
        if recovery_status is not None and (recovery := await recovery_status()):
            result["playtestRecovery"] = recovery
        if self.phase == "running":
            # read even when the link is dead: a hung game still shows its thread count and "not responding"
            result["health"] = await self.sample_health()
            warnings = self.health_watch.warnings
            if warnings:
                # integration point for the alerts layer: raise each warning under its `code`
                result["healthWarnings"] = warnings
                text = "; ".join(w["message"] for w in warnings if w["severity"] != "info")
                if text:
                    result["warning"] = f"{result['warning']}; {text}" if result.get("warning") else text
        return result
