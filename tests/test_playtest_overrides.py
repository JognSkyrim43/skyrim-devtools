import asyncio
import subprocess
import threading
import unittest
from unittest.mock import Mock

from skyrim_devtools.use.manager import GameError
from skyrim_devtools.use.overrides import PlaytestOverrides


class PlaytestOverridesTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancellation_waits_for_the_enable_worker_before_rollback(self):
        on_started = threading.Event()
        finish_on = threading.Event()
        steps = []

        def hook(action):
            steps.append(action)
            if action == "on":
                on_started.set()
                if not finish_on.wait(5):
                    raise TimeoutError("test did not release on")
                steps.append("on-finished")
            return True, action

        overrides = PlaytestOverrides(hook, retry_delay=0)
        state = {}

        async def start():
            async with overrides.launch(state, enabled=True):
                self.fail("a canceled start must never launch")

        task = asyncio.create_task(start())
        try:
            self.assertTrue(await asyncio.to_thread(on_started.wait, 5))
            task.cancel()
            await asyncio.sleep(0)
            self.assertEqual(steps, ["on"])
        finally:
            finish_on.set()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)
        self.assertEqual(steps, ["on", "on-finished", "off"])
        self.assertEqual(state["playtestMode"], "off")

    async def test_shutdown_retries_after_mo2_refusal_and_hook_timeout(self):
        hook = Mock(side_effect=[
            (False, "Skyrim or MO2 is running"),
            subprocess.TimeoutExpired("playtest-mode", 60),
            (True, "Playtest mode OFF."),
        ])
        overrides = PlaytestOverrides(hook, retry_delay=0)
        state = {}
        overrides.restore(state)
        await asyncio.wait_for(overrides.restoration, 5)
        self.assertEqual([call.args for call in hook.call_args_list], [("off",)] * 3)
        self.assertEqual(state["playtestMode"], "Playtest mode OFF.")

    async def test_opted_out_launch_recovers_a_previous_daemons_marker(self):
        hook = Mock(side_effect=[(True, "ON; switches"), (True, "Playtest mode OFF.")])
        overrides = PlaytestOverrides(hook, retry_delay=0)
        state = {}
        await overrides.prepare(state)
        async with overrides.launch(state, enabled=False):
            self.assertEqual(state["playtestMode"], "Playtest mode OFF.")
        self.assertEqual([call.args for call in hook.call_args_list], [("status",), ("off",)])

    async def test_preflight_refuses_to_launch_when_stale_overrides_cannot_be_restored(self):
        def hook(action):
            return (True, "ON; switches") if action == "status" else (False, "Skyrim or MO2 is running")

        overrides = PlaytestOverrides(hook)
        with self.assertRaisesRegex(GameError, "restoration pending.*MO2"):
            await overrides.prepare({})
        self.assertFalse(overrides.restoration.done())
        overrides.restoration.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await overrides.restoration

    async def test_permanent_hook_error_stops_and_reports_manual_recovery(self):
        reason = "The OStimNet bundle override changed. Review it before restoring playtest mode."
        hook = Mock(side_effect=[
            (True, "ON; switches"), (False, reason),
            (True, "ON; switches"), (True, "ON; switches"),
            (True, "OFF; switches"),
        ])
        command = "powershell -File 'C:/playtest mode/playtest-mode.ps1' off"
        overrides = PlaytestOverrides(hook, retry_delay=0, manual_command=command)
        state = {}
        for context in ("first launch", "later launch"):
            with self.subTest(context=context):
                with self.assertRaisesRegex(GameError, "bundle override changed") as caught:
                    await overrides.prepare(state)
                self.assertIn(command, str(caught.exception))
                self.assertNotIn("Close Skyrim", str(caught.exception))
                self.assertTrue(overrides.restoration.done())
        self.assertEqual(await overrides.recovery_status(), {"reason": reason, "manualCommand": command})
        self.assertIsNone(await overrides.recovery_status())
        self.assertEqual([call.args for call in hook.call_args_list].count(("off",)), 1)
