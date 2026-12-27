import asyncio
import base64

import pytest

from combain import logs, schema, steam, store

SECRET = base64.b64encode(b"12345678901234567890").decode()
STEAM_ID = 76561198000000001
BUYER = 76561198000000777


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("COMBAIN_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(store, "_SCRYPT", {"n": 2**12, "r": 8, "p": 1})
    monkeypatch.setattr(steam, "_LOGIN_SPACING", 0)
    monkeypatch.setattr(steam, "_login_gate", asyncio.Semaphore(1))
    logs.redact.set_secrets(set())


@pytest.fixture
def db(tmp_path):
    s = store.Store(tmp_path / "t.db")
    s.initialize(store.derive_key("master-pass", b"s" * 16), b"s" * 16)
    yield s
    s.close()


def make_account(**overrides):
    base = {
        "name": "Основной", "steam_id": str(STEAM_ID), "login": "trader", "password": "steam-pass-1",
        "shared_secret": SECRET, "identity_secret": SECRET, "markets": {},
    }
    return schema.apply_patch(None, {**base, **overrides})


@pytest.fixture
def fast_sleep(monkeypatch):
    """Паузы внутри ботов не ждём по-настоящему."""
    real = asyncio.sleep
    monkeypatch.setattr(asyncio, "sleep", lambda s, *a: real(min(s, 0.01), *a))
    return real
