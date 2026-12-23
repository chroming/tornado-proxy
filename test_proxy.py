import asyncio
import runpy
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import patch

from tornado_proxy import proxy


class StartupTests(unittest.TestCase):
    def test_script_starts_inside_running_loop(self):
        class StopProbe(Exception):
            pass

        def check_loop(server, *args, **kwargs):
            self.assertTrue(asyncio.get_running_loop().is_running())
            raise StopProbe

        script = proxy.__file__
        with patch.object(sys, "argv", [script, "127.0.0.1", "0"]), \
                patch.object(proxy.tornado.httpserver.HTTPServer, "bind", check_loop), \
                ThreadPoolExecutor(max_workers=1) as worker:
            for _ in range(2):
                with self.assertRaises(StopProbe):
                    worker.submit(runpy.run_path, script, run_name="__main__").result()

    def test_without_current_loop(self):
        asyncio.set_event_loop(None)
        server = proxy.run_proxy("127.0.0.1", 0, start_ioloop=False)
        loop = proxy.tornado.ioloop.IOLoop.current()
        try:
            loop.run_sync(lambda: proxy.shutdown_proxy(server))
        finally:
            loop.close()
            asyncio.set_event_loop(None)


class Stream:
    def __init__(self):
        self.data = asyncio.Queue()
        self.writes = []
        self.is_closed = False

    def closed(self):
        return self.is_closed

    def close(self):
        self.is_closed = True

    async def read_bytes(self, size, partial):
        return await self.data.get()

    async def write(self, data):
        self.writes.append(data)


class TunnelTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancellation_joins_both_relays(self):
        started = asyncio.Event()
        relays = []

        async def blocked_relay(*args):
            relays.append(asyncio.current_task())
            if len(relays) == 2:
                started.set()
            await asyncio.Future()

        handler = SimpleNamespace(request=SimpleNamespace(uri="local:443"))
        client, upstream = Stream(), Stream()
        with patch.object(proxy, 'relay_stream', blocked_relay):
            tunnel = asyncio.create_task(
                proxy.ProxyHandler._start_tunnel(handler, client, upstream)
            )
            await asyncio.wait_for(started.wait(), 1)
            tunnel.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await tunnel
        self.assertTrue(all(task.cancelled() for task in relays))
        self.assertTrue(client.closed() and upstream.closed())

    @patch.object(proxy, 'TUNNEL_IDLE_TIMEOUT', 0.2)
    async def test_one_way_traffic_then_idle(self):
        handler = SimpleNamespace(request=SimpleNamespace(uri="local:443"))
        client, upstream = Stream(), Stream()
        tunnel = asyncio.create_task(
            proxy.ProxyHandler._start_tunnel(handler, client, upstream)
        )
        for _ in range(8):
            upstream.data.put_nowait(b'x')
            await asyncio.sleep(0.05)
        await asyncio.wait_for(tunnel, 1)
        self.assertEqual(client.writes[1:], [b'x'] * 8)
        self.assertTrue(client.closed() and upstream.closed())


class ForwardingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        async def respond(reader, writer):
            try:
                await reader.readuntil(b'\r\n\r\n')
                writer.write(b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok')
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        origin = await asyncio.start_server(respond, "127.0.0.1", 0)
        self.addCleanup(origin.close)
        self.target = "127.0.0.1:%d" % origin.sockets[0].getsockname()[1]
        server = proxy.run_proxy("127.0.0.1", 0, start_ioloop=False)
        self.addAsyncCleanup(proxy.shutdown_proxy, server)
        self.port = next(iter(server._sockets.values())).getsockname()[1]

    async def exchange(self, tunnel):
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        try:
            path = "http://%s/" % self.target
            if tunnel:
                writer.write(f"CONNECT {self.target} HTTP/1.1\r\nHost: {self.target}\r\n\r\n".encode())
                self.assertIn(b" 200 ", await reader.readuntil(b"\r\n\r\n"))
                path = "/"
            writer.write(f"GET {path} HTTP/1.1\r\nHost: {self.target}\r\nConnection: close\r\n\r\n".encode())
            self.assertIn(b" 200 ", await reader.readuntil(b"\r\n\r\n"))
            self.assertEqual(await reader.readexactly(2), b"ok")
        finally:
            writer.close()
            await writer.wait_closed()

    @patch.object(proxy, 'get_proxy', return_value=None)
    async def test_forwarding(self, _):
        for tunnel in (False, True):
            with self.subTest(tunnel=tunnel):
                await asyncio.wait_for(self.exchange(tunnel), 3)
