import json
import unittest

import test_use
from skyrim_devtools.use import saves
from test_use import Harness, run


class SaveTests(unittest.TestCase):
    def setUp(self):
        self.methods = list(test_use.METHODS)
        test_use.METHODS.append("Session.listSaves")
        self.scripts = []

        async def fake_run(manager, script):
            self.scripts.append(script)
            return json.dumps({"kept": True})

        self.original = saves._run
        saves._run = fake_run

    def tearDown(self):
        saves._run = self.original
        test_use.METHODS[:] = self.methods

    def test_bad_names_are_refused_before_anything_runs(self):
        async def scenario():
            h = Harness()
            await h.text("game_start")
            for name in ("../x", "a b", "", "Fixture", "x" * 41):
                with self.assertRaises(Exception):
                    await h.text("game_save", name=name)
            self.assertEqual(self.scripts, [])
            await h.text("game_stop")
        run(scenario())

    def test_save_waits_for_the_file_then_keeps_it(self):
        async def scenario():
            h = Harness()
            await h.text("game_start")
            # a list of replies: before the save no file, then the new file
            h.sockets[0].results["Session.listSaves"] = [[], [{"name": "gc4", "bytes": 1, "mtimeMs": 5}]]
            result = json.loads(await h.text("game_save", name="gc4"))
            self.assertTrue(result["kept"])
            self.assertTrue(result["rewritten"])
            self.assertFalse(result["overwrote"])
            self.assertIn(("Console.execute", {"command": "save gc4", "target": "player"}), h.sockets[0].calls)
            self.assertIn("fixtures", self.scripts[0])
            self.assertIn("gc4.ess", self.scripts[0])
            await h.text("game_stop")
        run(scenario())

    def test_an_old_file_that_was_not_rewritten_is_an_error(self):
        async def scenario():
            h = Harness()
            await h.text("game_start")
            h.sockets[0].results["Session.listSaves"] = [[{"name": "gc4", "bytes": 1, "mtimeMs": 5}]]
            original = saves.asyncio.sleep

            async def fast(_):
                await original(0)
            saves.asyncio.sleep = fast
            try:
                with self.assertRaises(Exception) as caught:
                    await h.text("game_save", name="gc4")
            finally:
                saves.asyncio.sleep = original
            self.assertIn("did not rewrite", str(caught.exception))
            await h.text("game_stop")
        run(scenario())

    def test_open_dialogue_is_closed_and_a_message_box_refuses(self):
        async def scenario():
            h = Harness()
            await h.text("game_start")
            socket = h.sockets[0]
            socket.results["Session.listSaves"] = [[], [{"name": "gc4", "bytes": 1, "mtimeMs": 5}]]
            # the first listing is the mid-story check
            socket.results["UI.listMenus"] = [[{"name": "HUD Menu", "open": True}], [{"name": "Dialogue Menu", "open": True}],
                                              [{"name": "HUD Menu", "open": True}]]
            original = saves.asyncio.sleep

            async def fast(_):
                await original(0)
            saves.asyncio.sleep = fast
            try:
                result = json.loads(await h.text("game_save", name="gc4"))
                self.assertEqual(result["closedMenus"], ["Dialogue Menu"])
                socket.results["UI.listMenus"] = [[{"name": "MessageBoxMenu", "open": True}]]
                with self.assertRaises(Exception) as caught:
                    await h.text("game_save", name="gc5")
                self.assertIn("MessageBoxMenu", str(caught.exception))
            finally:
                saves.asyncio.sleep = original
            await h.text("game_stop")
        run(scenario())

    def test_keep_false_removes_the_kept_copy(self):
        async def scenario():
            h = Harness()
            await h.text("game_start")
            await h.text("game_save", name="gc4", keep=False)
            self.assertIn("Remove-Item", self.scripts[0])
            await h.text("game_stop")
        run(scenario())

    def test_scripts_emit_json_through_powershell_not_hand_quoted_text(self):
        for remove in (True, False):
            script = saves.keep_script("gc4", remove)
            self.assertIn("ConvertTo-Json", script)
            self.assertNotIn('\\"', script)


if __name__ == "__main__":
    unittest.main()
