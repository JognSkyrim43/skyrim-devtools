import asyncio
import json
import unittest
from unittest.mock import patch

from test_use import Harness


BUSY = {"code": -32009, "message": "A navigation is running; Nav.cancel it first"}


NPC = {"refID": "0001C19F", "type": "actor", "name": "Faralda", "pos": [0, 0, 0], "sameSpace": True, "loaded": True,
       "cell": {"formID": "00000B24", "name": "Bridge", "editorID": "Bridge", "interior": False}}


class Base(unittest.IsolatedAsyncioTestCase):

    async def asyncSetUp(self):
        self.harness = Harness()
        await self.harness.text("game_start", save="Fixture")
        self.socket = self.harness.sockets[0]
        self.addAsyncCleanup(self.harness.manager.stop)
        sleep = asyncio.sleep

        async def fast(delay, *args, **kwargs):
            return await sleep(min(delay, 0.005), *args, **kwargs)
        # the tools wait in real time; the fakes answer at once (asyncio.sleep is one object for every module)
        patcher = patch("asyncio.sleep", fast)
        patcher.start()
        self.addCleanup(patcher.stop)

    def methods(self, *names):
        self.harness.manager.methods.update({name: {} for name in names})

    def called(self, method):
        return [params for name, params in self.socket.calls if name == method]

    async def tool(self, name, **args):
        return json.loads(await self.harness.text(name, **args))


async def _foreground(manager, focus):
    return {"foreground": True, "headless": False}


async def _noop(*args, **kwargs):
    return {}


async def _closed(*args, **kwargs):
    return {"opened": False, "reason": "out-of-reach"}

_fg = _foreground
