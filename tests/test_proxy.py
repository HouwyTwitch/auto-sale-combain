import asyncio

import aiohttp
import pytest
from aiohttp import web

from combain.net import describe_error, make_session


async def _pipe(r, w):
    try:
        while data := await r.read(65536):
            w.write(data)
            await w.drain()
    finally:
        w.close()


class Socks:
    """Мини-сервер SOCKS5 с паролем; любое имя ведёт на тестовый сайт."""

    def __init__(self, target_port):
        self.target_port, self.hosts = target_port, []

    async def handle(self, r, w):
        n = (await r.readexactly(2))[1]
        assert 2 in await r.readexactly(n)
        w.write(b"\x05\x02")
        _, ulen = await r.readexactly(2)
        user = await r.readexactly(ulen)
        password = await r.readexactly((await r.readexactly(1))[0])
        ok = (user, password) == (b"user", b"p@ss")
        w.write(b"\x01" + (b"\x00" if ok else b"\x01"))
        if not ok:
            w.close()
            return
        assert await r.readexactly(4) == b"\x05\x01\x00\x03"
        self.hosts.append((await r.readexactly((await r.readexactly(1))[0])).decode())
        await r.readexactly(2)
        tr, tw = await asyncio.open_connection("127.0.0.1", self.target_port)
        w.write(b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00")
        await asyncio.gather(_pipe(r, tw), _pipe(tr, w), return_exceptions=True)


@pytest.fixture
async def site():
    app = web.Application()
    app.router.add_get("/", lambda r: web.Response(text="ok " + r.host))
    runner = web.AppRunner(app)
    await runner.setup()
    s = web.TCPSite(runner, "127.0.0.1", 0)
    await s.start()
    yield runner.addresses[0][1]
    await runner.cleanup()


async def test_socks5_resolves_names_remotely(site):
    socks = Socks(site)
    server = await asyncio.start_server(socks.handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    async with make_session(f"socks5://user:p%40ss@127.0.0.1:{port}") as s:
        for _ in range(2):
            async with s.get("http://no-such-host.invalid/") as r:
                assert await r.text() == "ok no-such-host.invalid"
    assert set(socks.hosts) == {"no-such-host.invalid"}

    async with make_session(f"socks5://user:wrong@127.0.0.1:{port}") as s:
        with pytest.raises(aiohttp.ClientError) as e:
            await s.get("http://no-such-host.invalid/")
        assert "пароль" in describe_error(e.value)
    server.close()


@pytest.mark.parametrize("scheme", ["http", "socks5"])
async def test_dead_proxy_never_falls_back_to_direct(site, scheme):
    async with make_session(f"{scheme}://127.0.0.1:9") as s:
        with pytest.raises(aiohttp.ClientError) as e:
            await s.get(f"http://127.0.0.1:{site}/")
        assert "рокси" in describe_error(e.value)
