"""Lifecycle for temporary host overrides backed by a persistent recovery marker."""

import asyncio
from contextlib import asynccontextmanager, suppress
from subprocess import TimeoutExpired

from .manager import GameError

RETRYABLE_REASONS = ("Skyrim or MO2 is running", "Another playtest mode transition is in progress")


class PlaytestOverrides:
    def __init__(self, hook, retry_delay=2, manual_command=r"powershell -File .\playtest-mode.ps1 off"):
        self.hook = hook
        self.retry_delay = retry_delay
        self.manual_command = manual_command
        self.restoration = None
        self.first_attempt = asyncio.Event()
        self.manual_recovery = None

    async def _applied(self):
        try:
            ok, status = await asyncio.to_thread(self.hook, "status")
        except Exception as error:
            raise GameError(f"Could not check playtest overrides: {error}") from error
        if not ok or not status.startswith(("ON;", "OFF;")):
            raise GameError(f"Could not check playtest overrides: {status}")
        return status.startswith("ON;")

    async def recovery_status(self):
        """Report a manual blocker until the hook confirms its marker has cleared."""
        if self.manual_recovery:
            with suppress(GameError):
                if not await self._applied():
                    self.manual_recovery = None
        return self.manual_recovery

    def _manual_error(self):
        recovery = self.manual_recovery
        return (f"Playtest override restoration needs manual review. {recovery['reason']} "
                f"After resolving the reported error, run {recovery['manualCommand']}")

    def _pending_error(self):
        return ("Playtest override restoration is pending. Close Skyrim and MO2 so the host can finish restoring "
                f"the previous session, or run {self.manual_command} once both are closed. Retry game_start after OFF.")

    async def prepare(self, state):
        """Before a new launch, check the marker even when the new session opts out."""
        if self.hook is None:
            return
        try:
            applied = await self._applied()
        except GameError as error:
            raise GameError(f"{error} With Skyrim and MO2 closed, resolve the reported error and run "
                            f"{self.manual_command} before retrying game_start.") from error
        if self.manual_recovery:
            if applied:
                raise GameError(self._manual_error())
            self.manual_recovery = None
        if self.restoration and not self.restoration.done():
            raise GameError(self._pending_error())
        if applied:
            self.restore(state)
            await self.wait_for_attempt()
            if self.manual_recovery:
                raise GameError(self._manual_error())
            if not self.restoration.done():
                raise GameError(f"{self._pending_error()} Last result: {state['playtestMode']}")

    @asynccontextmanager
    async def launch(self, state, enabled):
        """Own the enable worker through cancellation and roll back a failed launch."""
        if not enabled:
            yield
            return
        worker = asyncio.create_task(asyncio.to_thread(self.hook, "on"))
        try:
            ok, output = await asyncio.shield(worker)
            if not ok:
                raise GameError(f"playtest-mode.ps1 on failed: {output}")
            state["playtestMode"] = output
            yield
        except (Exception, asyncio.CancelledError) as error:
            self.restore(state, after=worker)
            # The first off attempt must follow the actual completion of on. Later retries can
            # outlive this call, and further cancellation can't stop the restoration task.
            await self.first_attempt.wait()
            if self.manual_recovery and not isinstance(error, asyncio.CancelledError):
                raise GameError(f"{error} {self._manual_error()}") from error
            raise

    def restore(self, state, after=None):
        if self.manual_recovery or (self.restoration and not self.restoration.done()):
            return
        self.first_attempt.clear()
        state["playtestMode"] = "Playtest override restoration pending"
        self.restoration = asyncio.create_task(self._restore(state, after))

    async def wait_for_attempt(self, timeout=5):
        if self.restoration and not self.first_attempt.is_set():
            with suppress(TimeoutError):
                await asyncio.wait_for(self.first_attempt.wait(), timeout)

    async def settle(self, timeout=45):
        """Wait until a running restoration has finished (or needs manual review), not just its first attempt.
        game_stop calls this after Skyrim and MO2 have exited, so playtest mode is OFF when it returns."""
        if self.restoration and not self.restoration.done():
            with suppress(TimeoutError, asyncio.TimeoutError):
                await asyncio.wait_for(asyncio.shield(self.restoration), timeout)
        return bool(self.restoration is None or self.restoration.done())

    async def _restore(self, state, after):
        if after is not None:
            with suppress(Exception):
                await asyncio.shield(after)
        delay = self.retry_delay
        while True:
            try:
                ok, output = await asyncio.to_thread(self.hook, "off")
                retryable = any(reason in output for reason in RETRYABLE_REASONS)
            except (TimeoutError, TimeoutExpired) as error:
                ok, output, retryable = False, str(error), True
            except Exception as error:
                ok, output, retryable = False, str(error), False
            if ok:
                state["playtestMode"] = output
                self.first_attempt.set()
                return
            if not retryable:
                self.manual_recovery = {"reason": output or "The off hook failed without a reason.",
                                        "manualCommand": self.manual_command}
                state["playtestMode"] = self._manual_error()
                self.first_attempt.set()
                return
            state["playtestMode"] = f"Playtest override restoration pending: {output}"
            self.first_attempt.set()
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30)
