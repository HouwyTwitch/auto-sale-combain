"""Сценарии продаж с поддельными Steam и площадками."""

import asyncio
import json

import aiohttp
import pytest

from combain import runtime
from combain.health import Health
from combain.markets.buff.processor import BuffBot
from combain.markets.csfloat.client import CSFloatClient, CSFloatAPIError
from combain.markets.csfloat.processor import NotificationPoller, TradeProcessor
from combain.markets.csmoney.processor import CsMoneyBot
from combain.runtime import AccountRuntime, Context

from .conftest import BUYER, STEAM_ID, make_account


class FakeSteam:
    """Хранит обмены, как Steam: новый обмен ждёт подтверждения."""

    def __init__(self):
        self.steam_id, self.proxy, self.session_id, self.login_secure = STEAM_ID, "", "sid", "x"
        self.offers, self.sent, self.fail_after_send, self.confirmable = {}, 0, False, True

    async def ensure_fresh(self): pass
    async def require_items(self, ids): pass

    def add(self, offer_id, assets, partner=BUYER, state=9, received=()):
        self.offers[str(offer_id)] = {
            "offer_id": str(offer_id), "state": state, "given_asset_ids": [str(a) for a in assets],
            "received_asset_ids": list(received), "time_created": 1, "time_updated": 1, "other_steam_id64": str(partner)}

    async def send_offer(self, partner, assets, token, message):
        assert token == "tok"
        self.sent += 1
        self.add(1000 + self.sent, [a["assetid"] for a in assets], partner)
        if self.fail_after_send:
            self.fail_after_send = False
            raise aiohttp.ServerDisconnectedError()
        return str(1000 + self.sent)

    async def confirm_offer(self, offer_id):
        if self.confirmable:
            self.offers[str(offer_id)]["state"] = 2
        return self.confirmable

    async def offer_states(self, **_):
        return {"sent": list(self.offers.values()), "received": []}

    async def active_sent_offers(self):
        return list(self.offers.values())


@pytest.fixture
def ctx(db):
    def make(market):
        account = make_account(markets={"csfloat": {"api_key": "k"}})
        return Context(db, account, market, FakeSteam(), Health())
    return make


def status(db, ext_id):
    return next(d["status"] for d in db.deals()[0] if d["ext_id"] == str(ext_id))


# ── CSFloat ───────────────────────────────────────────────────────────────────

class FakeCSFloat:
    def __init__(self):
        self.trades = [
            {"id": str(i), "seller_id": str(STEAM_ID), "buyer_id": str(BUYER), "state": "queued",
             "contract": {"price": 1250, "item": {"asset_id": str(500 + i), "market_hash_name": "AK-47 | Redline"}}}
            for i in (1, 2)]
        self.reported = []

    async def get_sell_trades(self, me): return [dict(t) for t in self.trades]

    async def bulk_accept(self, ids):
        for t in self.trades:
            if t["id"] in ids:
                t["accepted_at"] = "2026-01-01"
        return []

    async def get_trade(self, tid):
        t = next(t for t in self.trades if t["id"] == tid)
        return {**t, "trade_url": "https://steamcommunity.com/tradeoffer/new/?partner=1&token=tok"}

    async def annotate_offer(self, *a, **k): return True

    async def ping_offer_status(self, offer_id, given, buyer, created, state):
        self.reported.append((offer_id, state))
        for t in self.trades:
            if state == 2 and int(t["contract"]["item"]["asset_id"]) in [int(g) for g in given]:
                t["steam_offer"] = {"id": offer_id, "state": 2}
        return True


async def test_csfloat_full_sale(ctx, db, fast_sleep):
    c, cf = ctx("csfloat"), FakeCSFloat()
    p = TradeProcessor(c, cf)
    await p.run_once()
    assert c.steam.sent == 1 and cf.reported == [("1001", 2)]
    assert c.steam.offers["1001"]["given_asset_ids"] == ["501", "502"]
    assert status(db, 1) == status(db, 2) == "confirmed"
    assert db.deals()[0][0]["price"] == 12.5
    await p.run_once()
    assert c.steam.sent == 1


async def test_csfloat_lost_response_does_not_duplicate_offer(ctx, db, fast_sleep):
    c, cf = ctx("csfloat"), FakeCSFloat()
    c.steam.fail_after_send = True
    p = TradeProcessor(c, cf)
    await p.run_once()
    assert status(db, 1) == "error"
    await p.run_once()
    assert c.steam.sent == 1 and c.steam.offers["1001"]["state"] == 2 and status(db, 1) == "confirmed"


async def test_csfloat_no_send_when_offers_unknown(ctx, fast_sleep):
    c, cf = ctx("csfloat"), FakeCSFloat()

    async def broken(): raise aiohttp.ClientConnectionError("x")
    c.steam.active_sent_offers = broken
    with pytest.raises(aiohttp.ClientError):
        await TradeProcessor(c, cf).run_once()
    assert c.steam.sent == 0


async def test_csfloat_notifications_baseline(ctx):
    class N:
        items = [{"id": 1, "type": "sold_contract"}]
        async def get_notifications(self): return self.items
    n = N()
    p = NotificationPoller(ctx("csfloat"), n, None)
    assert await p._check_notifications() is False
    n.items = [{"id": 2, "type": "seller_verified_trade", "body": "trade"}, *n.items]
    assert await p._check_notifications() is False
    n.items = [{"id": 3, "type": "sold_contract"}, *n.items]
    assert await p._check_notifications() is True


async def test_csfloat_bad_key_is_reported():
    from aiohttp import web
    from aiohttp.test_utils import TestServer
    app = web.Application()
    app.router.add_get("/me", lambda r: web.json_response({"code": 1}, status=401))
    health = Health()
    async with TestServer(app) as srv, aiohttp.ClientSession() as http:
        with pytest.raises(CSFloatAPIError, match="API-ключ не принят"):
            await CSFloatClient("k", http, health)._request("GET", str(srv.make_url("/me")))
    assert health.snapshot()[0]["fails"] == 1


# ── CS.Money ──────────────────────────────────────────────────────────────────

class FakeCsMoney:
    def __init__(self):
        self.offers = [{
            "id": 77, "type": "SELL", "status": "CREATING",
            "buyer": {"steamId64": str(BUYER), "token": "https://steamcommunity.com/tradeoffer/new/?partner=1&token=tok"},
            "sellOrders": [{"appId": 730, "asset": {"id": 900, "names": {"short": "AWP"}}}]}]
        self.reported, self.deleted, self.fail_report = [], [], 0

    async def get_active_offers(self): return {"activeOffers": self.offers}
    async def initiate_trade_offer(self, i): pass
    async def delete_trade_offer_draft(self, i): self.deleted.append(i)

    async def report_trade_offer(self, **k):
        if self.fail_report:
            self.fail_report -= 1
            raise RuntimeError("report failed")
        self.reported.append(k["trade_offer_id"])


def csm_bot(c, cm):
    bot = CsMoneyBot(c, cm)

    async def creds(): return {}
    bot._credentials = creds
    return bot


async def test_csmoney_sale_survives_failed_report_and_restart(ctx, db):
    c, cm = ctx("csmoney"), FakeCsMoney()
    cm.fail_report = 1
    await csm_bot(c, cm).process_offers()
    assert c.steam.sent == 1 and not cm.reported and not cm.deleted
    # Новый экземпляр (перезапуск программы) продолжает тот же обмен.
    bot = csm_bot(c, cm)
    await bot.process_offers()
    assert c.steam.sent == 1 and cm.reported == ["1001"] and status(db, 77) == "confirmed"
    await bot.process_offers()
    assert c.steam.sent == 1 and cm.reported == ["1001"]
    cm.offers = []
    await bot.process_offers()
    assert c.load("sent") == {}


async def test_csmoney_lost_steam_response(ctx, db):
    c, cm = ctx("csmoney"), FakeCsMoney()
    c.steam.fail_after_send = True
    bot = csm_bot(c, cm)
    await bot.process_offers()
    assert status(db, 77) == "error"
    await bot.process_offers()
    assert c.steam.sent == 1 and cm.reported == ["1001"] and status(db, 77) == "confirmed"


async def test_csmoney_expired_session_codes():
    """Ответы реального API без сессии: 401 или 400 с кодом 6."""
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    from combain.markets.csmoney.client import CsMoneyClient, CsMoneyError, SessionExpiredError

    async def answer(request):
        status, code = map(int, request.path.strip("/").split("/"))
        return web.json_response({"errors": [{"code": code}]}, status=status)

    app = web.Application()
    app.router.add_get("/{s}/{c}", answer)
    client = CsMoneyClient({}, Health())
    async with TestServer(app) as srv:
        for path, error in (("/400/6", SessionExpiredError), ("/401/0", SessionExpiredError), ("/400/7", CsMoneyError)):
            with pytest.raises(error):
                await client._get(str(srv.make_url(path)), {})
    client.close()


# ── Buff ──────────────────────────────────────────────────────────────────────

class FakeBuff:
    def __init__(self):
        self.orders = [{"id": "O1", "asset_info": {"assetid": "700"}, "has_sent_offer": False, "_title": "M4A4"}]
        self.submitted = []

    async def get_pending_sell_orders(self): return self.orders
    async def submit_send_offer(self, ids, info, steamid): self.submitted.append(list(ids))


@pytest.fixture
def _no_crypto(monkeypatch):
    monkeypatch.setattr("combain.markets.buff.processor.build_seller_info", lambda s: "blob")


async def test_buff_confirms_only_its_own_offer(ctx, db, _no_crypto):
    c, b = ctx("buff"), FakeBuff()
    c.steam.http = None
    bot = BuffBot(c, b)
    assert await bot.deliver() is True
    assert await bot.deliver() is False and b.submitted == [["O1"]]
    c.steam.add(1, ["999"])                      # чужой предмет
    c.steam.add(2, ["700", "999"])               # наш предмет вместе с чужим
    c.steam.add(3, ["700"], received=["5"])      # обмен с получением предметов
    await bot.confirm_pending()
    assert [o["state"] for o in c.steam.offers.values()] == [9, 9, 9] and status(db, "O1") == "sent"
    c.steam.add(4, ["700"])
    await bot.confirm_pending()
    assert c.steam.offers["4"]["state"] == 2 and status(db, "O1") == "confirmed"
    # Buff ещё показывает заказ в списке: повторно не отправляем.
    assert await bot.deliver() is False and len(b.submitted) == 1
    b.orders = []
    await bot.deliver()
    assert c.load("pending") == {}


async def test_buff_order_without_asset_is_not_sent(ctx, db, _no_crypto):
    c, b = ctx("buff"), FakeBuff()
    b.orders = [{"id": "O2"}]
    assert await BuffBot(c, b).deliver() is False
    assert not b.submitted and status(db, "O2") == "error"


def test_buff_seller_info_layout():
    """RSA-4096 (512 байт) + IV (16) + AES-CBC."""
    import base64

    from combain.markets.buff.client import build_seller_info
    from combain.net import make_session
    from combain.steamapi import COMMUNITY, set_cookie

    async def run():
        async with make_session() as s:
            with pytest.raises(RuntimeError):
                build_seller_info(s)
            set_cookie(s, COMMUNITY, "steamLoginSecure", "x")
            return base64.b64decode(build_seller_info(s))
    blob = asyncio.run(run())
    assert len(blob) > 528 and (len(blob) - 528) % 16 == 0


# ── надзор ────────────────────────────────────────────────────────────────────

class OkSteam:
    created = 0

    def __init__(self, *a):
        type(self).created += 1
        self.logged_in, self.error, self.health = True, None, Health()

    async def ready(self): return self
    async def close(self): self.logged_in = False


async def test_supervisor_isolates_failures(db, monkeypatch):
    calls = {"csfloat": 0}

    async def bad(c):
        calls["csfloat"] += 1
        raise RuntimeError("ключ steam-pass-1 не подошёл")

    async def good(c):
        c.ready()
        await asyncio.Event().wait()

    monkeypatch.setattr(runtime, "SteamSession", OkSteam)
    monkeypatch.setattr(runtime, "RUNNERS", {"csfloat": bad, "csmoney": good, "buff": good})
    account = make_account(markets={"csfloat": {"enabled": True, "api_key": "k"}, "csmoney": {"enabled": True}})
    m = runtime.Manager(db)
    m.save(account)
    await asyncio.sleep(0.05)
    snap = m.snapshot(account["id"])["services"]
    assert set(snap) == {"csfloat", "csmoney"}
    assert snap["csfloat"]["status"] == "error" and snap["csfloat"]["retry_at"]
    assert "steam-pass-1" not in json.dumps(snap)
    assert snap["csmoney"]["status"] == "running" and calls["csfloat"] == 1

    # Правка одной площадки не трогает другую и общую сессию Steam.
    since, made = snap["csmoney"]["since"], OkSteam.created
    from combain.schema import apply_patch
    account = apply_patch(account, {"markets": {"csfloat": {"api_key": "k2"}}})
    m.save(account)
    await asyncio.sleep(0.05)
    snap = m.snapshot(account["id"])["services"]
    assert calls["csfloat"] == 2 and snap["csmoney"]["since"] == since and OkSteam.created == made

    m.save(apply_patch(account, {"paused": True}))
    await asyncio.sleep(0.05)
    snap = m.snapshot(account["id"])
    assert snap["services"] == {} and snap["steam"]["status"] == "off"
    await m.shutdown()


async def test_deals_follow_steam_state():
    assert runtime.deal_status(3) == ("accepted", None)
    assert runtime.deal_status(7)[0] == "failed"
    assert runtime.deal_status(None) is None
    assert AccountRuntime
