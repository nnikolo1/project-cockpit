import asyncio
import os
import tempfile

from dispatcher import relay


def test_relay_round_trip():
    d = tempfile.mkdtemp(dir="/tmp")
    sock = os.path.join(d, "e.sock")

    async def run():
        async def echo(r, w):
            w.write(b"echo:" + await r.read(5))
            await w.drain()
            w.close()
        us = await asyncio.start_unix_server(echo, sock)
        ready = asyncio.get_running_loop().create_future()
        task = asyncio.create_task(relay.serve(0, sock, ready))
        port = await ready
        r, w = await asyncio.open_connection("127.0.0.1", port)
        w.write(b"hello")
        await w.drain()
        data = await r.read(100)
        w.close()
        task.cancel()
        us.close()
        return data
    assert asyncio.run(run()) == b"echo:hello"


def test_relay_unreachable_socket_closes_client():
    async def run():
        ready = asyncio.get_running_loop().create_future()
        task = asyncio.create_task(relay.serve(0, "/nonexistent/s", ready))
        port = await ready
        r, w = await asyncio.open_connection("127.0.0.1", port)
        data = await r.read(10)
        task.cancel()
        return data
    assert asyncio.run(run()) == b""


def test_a_waiting_handler_is_held_until_its_connection_ends():
    """PC-187: the loop holds tasks only weakly; a handler waiting on a slow upstream after its client left is kept (relay.ACTIVE) until
    the upstream closes, so a garbage collection cannot leave its sockets open."""
    import gc
    d = tempfile.mkdtemp(dir="/tmp")
    sock = os.path.join(d, "s.sock")

    async def run():
        release = asyncio.Event()

        async def slow(r, w):
            await release.wait()
            w.close()
        us = await asyncio.start_unix_server(slow, sock)
        ready = asyncio.get_running_loop().create_future()
        task = asyncio.create_task(relay.serve(0, sock, ready))
        port = await ready
        r, w = await asyncio.open_connection("127.0.0.1", port)
        w.write(b"x")
        await w.drain()
        w.close()                                  # the client leaves; the upstream has not answered
        await asyncio.sleep(0.1)
        gc.collect()
        held = len(relay.ACTIVE)
        release.set()
        await asyncio.sleep(0.1)
        task.cancel()
        us.close()
        return held, len(relay.ACTIVE)
    assert asyncio.run(run()) == (1, 0)
