"""The MCP server on the public site, asked by a real MCP client. Run: python -m unittest discover -s tests"""
import asyncio
import json
import socket
import sys
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import uvicorn      # noqa: E402
from mcp import Client      # noqa: E402

import test_lookup as site      # noqa: E402  (its made-up boards)


class Mcp(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            cls.port = s.getsockname()[1]
        cls.server = uvicorn.Server(uvicorn.Config(site.public.app, host="127.0.0.1", port=cls.port, log_level="warning"))
        cls.thread = threading.Thread(target=cls.server.run)
        cls.thread.start()
        for _ in range(100):
            if cls.server.started:
                break
            time.sleep(0.05)

    @classmethod
    def tearDownClass(cls):
        cls.server.should_exit = True
        cls.thread.join()

    async def call(self, name, **args):
        async with Client(f"http://127.0.0.1:{self.port}/mcp") as client:
            r = await client.call_tool(name, args)
        text = r.content[0].text
        return (text if r.is_error else json.loads(text)), r.is_error

    async def test_tools_are_read_only(self):
        async with Client(f"http://127.0.0.1:{self.port}/mcp") as client:
            tools = (await client.list_tools()).tools
        self.assertEqual({t.name for t in tools}, {"list_boards", "about_board", "search_board", "get_net", "get_pin",
                                                   "get_part", "list_doubts", "shared_nets", "find_path"})
        self.assertTrue(all(t.annotations.read_only_hint for t in tools))

    async def test_same_answers_as_the_web_addresses(self):
        pin, _ = await self.call("get_pin", board="open", pin="U1.3", turn=90)
        web = (await asyncio.to_thread(site.get, "/api/boards/open/pins/U1.3", turn=90))[1]
        self.assertTrue(pin.pop("see_it").endswith("/?board=open&turn=90#pin=U1.3"))
        web.pop("see_it")
        self.assertEqual(pin, web)
        path, _ = await self.call("find_path", board="open", from_pin="U1.1", to_pin="U2.1")
        self.assertEqual(len(path["steps"]), 3)
        shared, _ = await self.call("shared_nets", board="open", part_a="U1", part_b="U2")
        self.assertEqual(shared["nets_total"], 2)

    async def test_mistakes_are_explained(self):
        text, failed = await self.call("get_net", board="open", net="SIG")
        self.assertTrue(failed)
        self.assertIn("Did you mean: _SIG?", text)

    async def test_who_sees_what(self):
        boards, _ = await self.call("list_boards")
        self.assertEqual({b["board"] for b in boards}, {"open", "closed"})
        none, _ = await self.call("get_net", board="nosuch", net="_SIG")
        for args in ({"board": "hidden"}, {"board": "secret"}, {"board": "secret", "key": "wrong"}):
            self.assertEqual(await self.call("get_net", net="_SIG", **args), (none, True))
        self.assertFalse((await self.call("get_net", board="secret", net="_SIG", key="k" * 20))[1])
        text, failed = await self.call("find_path", board="closed", from_pin="U1.1", to_pin="U2.1")
        self.assertTrue(failed)
        self.assertIn("without its traces", text)


if __name__ == "__main__":
    unittest.main()
