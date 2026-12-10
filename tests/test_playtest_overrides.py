import asyncio
import subprocess
import threading
import unittest
from unittest.mock import Mock

from skyrim_devtools.use.manager import GameError
from skyrim_devtools.use.overrides import PlaytestOverrides


class PlaytestOverridesTests(unittest.IsolatedAsyncioTestCase):

    async def test_existing_marker_with_busy_mo2_reports_the_off_command_before_launch(self):
        steps = []
        busy = True
        marker = True

        def hook(action):
            nonlocal marker
            steps.append(action)
            if action == "status":
                return True, "ON; switches" if marker else "OFF; switches"
            if busy:
                return False, "Skyrim or MO2 is running"
            marker = False
            return True, "Playtest mode OFF."

        command = "powershell -File 'C:/playtest mode/playtest-mode.ps1' off"
        overrides = PlaytestOverrides(hook, retry_delay=0.05, manual_command=command)
        state = {}
        with self.assertRaisesRegex(GameError, "Skyrim or MO2 is running") as caught:
            await overrides.prepare(state)
        self.assertIn(command, str(caught.exception))
        self.assertEqual(steps, ["status", "off"])
        busy = False
        self.assertTrue(await overrides.settle(timeout=5))
        await overrides.prepare(state)
        self.assertFalse(marker)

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


if __name__ == "__main__":
    unittest.main()
