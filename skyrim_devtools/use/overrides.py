"""Lifecycle for temporary host overrides backed by a persistent recovery marker."""

import asyncio
from contextlib import asynccontextmanager, suppress

from .manager import GameError


class PlaytestOverrides:
    def __init__(self, hook, retry_delay=2):
        self.hook = hook
        self.retry_delay = retry_delay
        self.restoration = None
        self.first_attempt = asyncio.Event()

    async def prepare(self, state):
        """Before a new launch, check the marker even when the new session opts out."""
        if self.hook is None:
            return
        try:
            ok, status = await asyncio.to_thread(self.hook, "status")
        except Exception as error:
            raise GameError(f"Could not check playtest overrides: {error}") from error
        if not ok or not status.startswith(("ON;", "OFF;")):
            raise GameError(f"Could not check playtest overrides: {status}")
        if self.restoration and not self.restoration.done():
            raise GameError("Playtest override restoration is pending. Close Skyrim and MO2 before trying again.")
        if status.startswith("ON;"):
            self.restore(state)
            await self.wait_for_attempt()
            if not self.restoration.done():
                raise GameError(
                    f"{state['playtestMode']}. Close Skyrim and MO2 to let restoration finish before starting again.")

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
        except (Exception, asyncio.CancelledError):
            self.restore(state, after=worker)
            # The first off attempt must follow the actual completion of on. Later retries can
            # outlive this call, and further cancellation can't stop the restoration task.
            await self.first_attempt.wait()
            raise

    def restore(self, state, after=None):
        if self.restoration and not self.restoration.done():
            return
        self.first_attempt.clear()
        state["playtestMode"] = "Playtest override restoration pending"
        self.restoration = asyncio.create_task(self._restore(state, after))

    async def wait_for_attempt(self, timeout=5):
        if self.restoration and not self.first_attempt.is_set():
            with suppress(TimeoutError):
                await asyncio.wait_for(self.first_attempt.wait(), timeout)

    async def _restore(self, state, after):
        if after is not None:
            with suppress(Exception):
                await asyncio.shield(after)
        delay = self.retry_delay
        while True:
            try:
                ok, output = await asyncio.to_thread(self.hook, "off")
            except Exception as error:
                ok, output = False, str(error)
            if ok:
                state["playtestMode"] = output
                self.first_attempt.set()
                return
            state["playtestMode"] = f"Playtest override restoration pending: {output}"
            self.first_attempt.set()
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30)
