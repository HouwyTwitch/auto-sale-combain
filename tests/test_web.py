import asyncio

import pytest
from aiohttp.test_utils import TestClient, TestServer

from combain import web as panel_web
from combain.logs import LogBuffer
from combain.runtime import Manager
from combain.store import Store

from .conftest import SECRET, STEAM_ID

H = {"X-Combain": "1"}
ACCOUNT = {"name": "A", "steam_id": str(STEAM_ID), "login": "trader", "password": "steam-pass-1",
           "shared_secret": SECRET, "identity_secret": SECRET, "paused": True}


@pytest.fixture
async def client(tmp_path):
    store = Store(tmp_path / "w.db")
    manager = Manager(store)
    stop = asyncio.Event()
    panel = panel_web.Panel(store, manager, LogBuffer(), 0, stop.set)
    server = TestServer(panel.build())
    await server.start_server()
    panel._hosts = {f"127.0.0.1:{server.port}"}
    async with TestClient(server) as c:
        c.panel, c.stop, c.url = panel, stop, f"http://127.0.0.1:{server.port}"
        yield c
    await manager.shutdown()
    store.close()


async def setup(client):
    r = await client.post("/api/setup", json={"password": "master-pass"}, headers=H)
    assert r.status == 200


async def test_everything_requires_login(client):
    for method, path in [("GET", "state"), ("GET", "logs"), ("GET", "deals"), ("GET", "schema"), ("GET", "settings"),
                         ("GET", "backup"), ("POST", "accounts"), ("POST", "shutdown"), ("POST", "password"),
                         ("POST", "pause-all"), ("PUT", "settings"), ("DELETE", "accounts/x")]:
        r = await client.request(method, f"/api/{path}", headers=H)
        assert r.status == 401, path
    assert not client.stop.is_set()


async def test_foreign_requests_are_rejected(client):
    await setup(client)
    assert (await client.get("/api/ping", headers={"Host": "evil.example"})).status == 403
    assert (await client.get("/api/state", headers={"Origin": "https://evil.example"})).status == 403
    assert (await client.post("/api/pause-all", json={"paused": True})).status == 403  # нет X-Combain
    assert (await client.get("/api/state")).status == 200


async def test_session_cookie_and_headers(client):
    r = await client.post("/api/setup", json={"password": "master-pass"}, headers=H)
    cookie = r.headers["Set-Cookie"]
    assert "HttpOnly" in cookie and "SameSite=Strict" in cookie
    page = await client.get("/")
    assert "script-src 'self'" in page.headers["Content-Security-Policy"]
    assert (await client.post("/api/setup", json={"password": "other-pass-1"}, headers=H)).status == 409


async def test_bruteforce_is_throttled(client):
    await setup(client)
    await client.post("/api/logout", headers=H)
    codes = [(await client.post("/api/login", json={"password": "bad"}, headers=H)).status for _ in range(6)]
    assert codes == [403] * 5 + [429]
    # Во время паузы не проходит и верный пароль.
    assert (await client.post("/api/login", json={"password": "master-pass"}, headers=H)).status == 429


async def test_account_lifecycle_never_returns_secrets(client):
    await setup(client)
    r = await client.post("/api/accounts", json=ACCOUNT, headers=H)
    assert r.status == 201
    acc = await r.json()
    r = await client.post("/api/accounts", json=ACCOUNT, headers=H)
    assert r.status == 422 and "steam_id" in (await r.json())["fields"]
    r = await client.put(f"/api/accounts/{acc['id']}", json={"name": "B"}, headers=H)
    assert (await r.json())["name"] == "B"
    text = await (await client.get("/api/state")).text()
    assert "steam-pass-1" not in text and SECRET not in text
    assert (await client.delete(f"/api/accounts/{acc['id']}", headers=H)).status == 200
    assert (await (await client.get("/api/state")).json())["accounts"] == []


async def test_password_change_and_stop_token(client):
    await setup(client)
    r = await client.post("/api/password", json={"current": "nope", "new": "new-master-1"}, headers=H)
    assert r.status == 403
    r = await client.post("/api/password", json={"current": "master-pass", "new": "new-master-1"}, headers=H)
    assert r.status == 200
    assert (await client.post("/api/login", json={"password": "new-master-1"}, headers=H)).status == 200
    assert (await client.post("/api/shutdown-token", json={"token": "x"}, headers=H)).status == 403
    assert not client.stop.is_set()
    r = await client.post("/api/shutdown-token", json={"token": client.panel.stop_token}, headers=H)
    assert r.status == 200 and client.stop.is_set()


class _Lan:
    """Панель считает тестовое соединение пришедшим из локальной сети."""
    urls, fingerprint = [], ""

    def __init__(self, allowed): self.allowed = allowed
    def allows(self, local, peer): return self.allowed


@pytest.fixture
def from_lan(client, monkeypatch):
    monkeypatch.setattr(type(client.panel), "_is_local", staticmethod(lambda r: False))
    client.panel._port = client.server.port
    client.panel.lan = _Lan(True)
    return client


async def test_lan_setup_needs_code(from_lan):
    c, body = from_lan, {"password": "master-pass"}
    assert (await (await c.get("/api/ping")).json())["code_required"] is True
    assert (await c.post("/api/setup", json=body, headers=H)).status == 403
    assert (await c.post("/api/setup", json={**body, "code": "0000000000"}, headers=H)).status == 403
    # Токен остановки по сети не принимается.
    r = await c.post("/api/shutdown-token", json={"token": c.panel.stop_token}, headers=H)
    assert r.status == 403 and not c.stop.is_set()
    r = await c.post("/api/setup", json={**body, "code": c.panel.setup_code}, headers=H)
    assert r.status == 200


async def test_lan_rejects_outsiders_and_foreign_hosts(from_lan):
    assert (await from_lan.get("/api/ping", headers={"Host": "evil.example"})).status == 403
    # По сети панель работает только через https.
    assert (await from_lan.get("/api/ping", headers={"Origin": from_lan.url})).status == 403
    from_lan.panel.lan = _Lan(False)
    for path in ("/", "/api/ping"):
        assert (await from_lan.get(path)).status == 403


async def test_settings_validation(client):
    await setup(client)
    assert (await client.put("/api/settings", json={"port": 80}, headers=H)).status == 422
    r = await client.put("/api/settings", json={"port": 9000, "log_level": "DEBUG"}, headers=H)
    assert (await r.json())["port"] == 9000
