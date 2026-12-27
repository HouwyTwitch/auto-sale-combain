"""
CSFloat: полный цикл продажи.

  1. Новая продажа обнаруживается по уведомлениям, для подстраховки — по ``/me``.
  2. Сделки принимаются на CSFloat.
  3. Покупателю отправляется обмен Steam и подтверждается через Steam Guard.
  4. CSFloat получает номер и состояние обмена, как от браузерного расширения.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlparse

from ...aio import run_together
from ...net import describe_error, make_session
from ...steam import OFFER_ACCEPTED, OFFER_ACTIVE, OFFER_NEEDS_CONFIRMATION, SteamSession
from .client import (
    TRADE_STATE_ACTIVE,
    TRADE_STATE_NEEDS_CONFIRMATION,
    CSFloatClient,
    offer_already_sent,
)
from .trade_state import TradeStateReporter, select_stale_unconfirmed_offer_ids

if TYPE_CHECKING:
    from ...runtime import Context

log = logging.getLogger(__name__)


async def run(ctx: "Context") -> None:
    s = ctx.settings
    async with make_session(ctx.proxy) as http:
        client = CSFloatClient(s["api_key"], http, ctx.health)
        me = await client.get_me()  # сразу проверяем ключ
        cf_user = me.get("user") or me
        cf_steam_id = str(cf_user.get("steam_id") or "")
        if cf_steam_id and cf_steam_id != str(ctx.steam.steam_id):
            raise RuntimeError(f"API-ключ принадлежит другому аккаунту Steam ({cf_steam_id})")
        ctx.ready()
        log.info("Подключено к CSFloat")

        interval = float(s["trade_state_interval"])
        processor = TradeProcessor(ctx, client, defer_stale_unconfirmed=interval > 0)
        reporter = TradeStateReporter(client, ctx.steam, ctx.steam.steam_id, interval, s["report_extension_status"])
        await run_together(NotificationPoller(ctx, client, processor).run(), reporter.run())


@dataclass
class OfferPlan:
    """Сделки одного покупателя, которые уйдут одним обменом."""
    buyer_id: int
    trade_url: str | None
    trade_token: str | None
    asset_ids: list[int] = field(default_factory=list)
    trade_ids: list[int] = field(default_factory=list)


class TradeProcessor:
    def __init__(self, ctx: "Context", client: CSFloatClient, defer_stale_unconfirmed: bool = False) -> None:
        self._ctx = ctx
        self._cf = client
        self._st: SteamSession = ctx.steam
        self._my_id = ctx.steam.steam_id
        self._defer_stale = defer_stale_unconfirmed

    async def run_once(self) -> None:
        trades = await self._cf.get_sell_trades(self._my_id)
        if not trades:
            return

        unaccepted = [t for t in trades if not t.get("accepted_at")]
        if unaccepted:
            for t in unaccepted:
                title, price = _describe(t)
                self._ctx.deal(t["id"], "new", title=title, price=price)
                log.info("Продажа: %s", title or t["id"])
            by_id = {str(t["id"]): t for t in trades}
            for t in await self._accept(unaccepted):
                if str(t.get("id")) in by_id and t.get("accepted_at"):
                    by_id[str(t["id"])] = t
            trades = list(by_id.values())
            if any(not t.get("accepted_at") for t in trades):
                await asyncio.sleep(4)  # CSFloat сохраняет принятие не мгновенно
                try:
                    trades = await self._cf.get_sell_trades(self._my_id)
                except Exception as exc:
                    log.warning("Не удалось обновить список сделок: %s", describe_error(exc))

        accepted = [
            t for t in trades
            if t.get("accepted_at") and not t.get("verify_sale_at") and not offer_already_sent(t)
        ]
        if not accepted:
            return

        stale = set(select_stale_unconfirmed_offer_ids(accepted)) if self._defer_stale else set()
        accepted = await self._with_details(accepted)
        plans = build_plans(accepted)
        if not plans:
            return
        for t in accepted:
            title, price = _describe(t)
            self._ctx.deal(t["id"], "new", title=title, price=price)

        # Без списка обменов нельзя понять, отправлен ли обмен раньше: ошибка
        # прерывает цикл, чтобы не создать дубликат.
        existing = await self._st.active_sent_offers()
        for plan in plans:
            try:
                await self._execute(plan, existing, stale)
            except Exception as exc:
                error = describe_error(exc)
                log.error("Сделки %s: %s", plan.trade_ids, error)
                self._record(plan, "error", error=error)

    async def _accept(self, trades: list[dict]) -> list[dict]:
        ids = [str(t["id"]) for t in trades]
        log.info("Принимаю сделки: %s", ", ".join(ids))
        for attempt in range(1, 4):
            accepted = await self._cf.bulk_accept(ids)
            if accepted is not None:
                return accepted
            await asyncio.sleep(4 * attempt)
            fresh = await self._cf.get_sell_trades(self._my_id)
            ids = [str(t["id"]) for t in fresh if not t.get("accepted_at")]
            if not ids:
                return fresh
        log.error("Не удалось принять сделки, повторю в следующем цикле")
        return []

    async def _with_details(self, trades: list[dict]) -> list[dict]:
        """В кратком списке нет ссылки на обмен — дочитываем такие сделки по одной."""
        full: list[dict] = []
        for t in trades:
            if not (t.get("trade_url") or t.get("trade_token")):
                try:
                    t = await self._cf.get_trade(t["id"])
                except Exception as exc:
                    log.error("Сделка %s: не удалось получить данные: %s", t["id"], describe_error(exc))
                    continue
            if isinstance(t, dict):
                full.append(t)
        return full

    def _record(self, plan: OfferPlan, status: str, **fields: Any) -> None:
        for trade_id in plan.trade_ids:
            self._ctx.deal(trade_id, status, **fields)

    async def _execute(self, plan: OfferPlan, existing: list[dict], stale: set[str]) -> None:
        if offer := find_existing(plan, existing):
            await self._reuse(plan, offer, stale)
            return

        message = f"CSFloat Market Trade Offer #{plan.trade_ids[0]}"
        if len(plan.asset_ids) > 1:
            message += f" and {len(plan.asset_ids) - 1} other item(s)"
        token = plan.trade_token or (parse_qs(urlparse(plan.trade_url or "").query).get("token") or [""])[0]
        if not token:
            raise RuntimeError("CSFloat не передал ссылку на обмен покупателя")
        await self._st.require_items(plan.asset_ids)
        offer_id = await self._st.send_offer(
            plan.buyer_id,
            [{"appid": 730, "contextid": "2", "amount": 1, "assetid": str(a)} for a in plan.asset_ids],
            token, f"{message}. Thanks for using CSFloat!",
        )
        log.info("Обмен %s отправлен, предметов: %d", offer_id, len(plan.asset_ids))
        self._record(plan, "sent", offer_id=offer_id)

        confirmed = await self._st.confirm_offer(offer_id)
        if confirmed:
            log.info("Обмен %s подтверждён", offer_id)
            self._record(plan, "confirmed", offer_id=offer_id)
        else:
            log.warning("Обмен %s пока не подтверждён, повторю в следующем цикле", offer_id)
        # CSFloat должен узнать об обмене в любом случае.
        await self._report(offer_id, plan,
                           state=TRADE_STATE_ACTIVE if confirmed else TRADE_STATE_NEEDS_CONFIRMATION)

    async def _reuse(self, plan: OfferPlan, offer: dict, stale: set[str]) -> None:
        """Обмен уже есть в Steam: подтвердить и сообщить о нём CSFloat."""
        offer_id = str(offer["offer_id"])
        if offer["state"] == OFFER_NEEDS_CONFIRMATION:
            if offer_id in stale:
                return  # больше часа без подтверждения: отменит синхронизация
            if not await self._st.confirm_offer(offer_id):
                log.warning("Обмен %s всё ещё не подтверждён", offer_id)
                return
        if offer["state"] in (OFFER_NEEDS_CONFIRMATION, OFFER_ACTIVE):
            self._record(plan, "confirmed", offer_id=offer_id)
            await self._report(offer_id, plan, offer=offer)
        else:
            self._record(plan, "accepted", offer_id=offer_id)

    async def _report(self, offer_id: str, plan: OfferPlan, *, offer: dict | None = None,
                      state: int = TRADE_STATE_ACTIVE) -> None:
        given = (offer and offer["given_asset_ids"]) or plan.asset_ids
        created = offer["time_created"] if offer else None
        linked = await self._cf.annotate_offer(offer_id, given, plan.buyer_id)
        reported = await self._cf.ping_offer_status(
            offer_id, given, plan.buyer_id, created, state)
        if not (linked and reported):
            log.warning("CSFloat не принял отчёт об обмене %s, повторит синхронизация", offer_id)


class NotificationPoller:
    """
    Быстрый опрос уведомлений плюс редкая контрольная проверка ``/me``.

    Уведомления, которые уже были при запуске, служат точкой отсчёта:
    накопившиеся сделки обрабатывает стартовый цикл.
    """

    SALE_TYPES = ("sold_contract", "new_sale", "trade_accepted", "trade_queued",
                  "new_trade", "offer_received", "sale_accepted")
    INFO_TYPES = frozenset({"verifying_trade_soon", "seller_verified_trade", "offer_added", "stripe_withdrawal"})

    def __init__(self, ctx: "Context", client: CSFloatClient, processor: TradeProcessor) -> None:
        self._ctx = ctx
        self._cf = client
        self._proc = processor
        self._seen: OrderedDict[Any, None] = OrderedDict()
        self._baseline = False
        self._last_heartbeat = 0.0
        self._failing = False

    async def run(self) -> None:
        s = self._ctx.settings
        await self._check_notifications()
        await self._cycle()
        while True:
            await asyncio.sleep(float(s["notif_interval"]))
            triggered = await self._check_notifications()
            now = time.monotonic()
            if not triggered and now - self._last_heartbeat >= float(s["heartbeat_interval"]):
                self._last_heartbeat = now
                try:
                    triggered = (await self._cf.get_me()).get("actionable_trades", 0) > 0
                except Exception as exc:
                    log.warning("Контрольная проверка не удалась: %s", describe_error(exc))
            if triggered:
                await self._cycle()
                await asyncio.sleep(float(s["post_run_delay"]))
                await self._cycle()

    async def _cycle(self) -> None:
        async with self._ctx.busy:
            try:
                await self._proc.run_once()
                self._ctx.health.ok("Обработка продаж")
            except Exception as exc:
                self._ctx.health.fail("Обработка продаж", describe_error(exc))
                log.error("Обработка продаж: %s", describe_error(exc), exc_info=exc)

    async def _check_notifications(self) -> bool:
        """True, если появилось новое уведомление о продаже."""
        try:
            items = await self._cf.get_notifications()
        except Exception as exc:
            if not self._failing:
                log.warning("Уведомления недоступны (%s), продажи ищет контрольная проверка", describe_error(exc))
            self._failing = True
            return False
        self._failing = False

        fresh = []
        for n in items:
            key = notif_key(n)
            if key not in self._seen:
                self._seen[key] = None
                fresh.append(n)
        while len(self._seen) > 2000:
            self._seen.popitem(last=False)
        if not self._baseline:
            self._baseline = True
            return False
        return any(self.is_sale(n) for n in fresh)

    def is_sale(self, notif: dict) -> bool:
        kind = str(notif.get("type", "")).lower()
        if kind in self.INFO_TYPES:
            return False
        if any(k in kind for k in self.SALE_TYPES):
            return True
        body = str(notif.get("body") or notif.get("text") or notif.get("message") or "").lower()
        return any(w in body for w in ("trade", "sale", "sold"))


def notif_key(notif: dict) -> Any:
    nid = notif.get("id") or notif.get("notification_id")
    return str(nid) if nid else (notif.get("type"), notif.get("created_at"), notif.get("title"))


def _describe(trade: dict) -> tuple[str | None, float | None]:
    contract = trade.get("contract") or {}
    price = contract.get("price")  # в центах
    return ((contract.get("item") or {}).get("market_hash_name"),
            price / 100 if isinstance(price, (int, float)) else None)


def build_plans(trades: list[dict]) -> list[OfferPlan]:
    """Сгруппировать сделки по покупателю: все его предметы — в одном обмене."""
    plans: dict[int, OfferPlan] = {}
    for t in trades:
        asset_id = ((t.get("contract") or {}).get("item") or {}).get("asset_id")
        if not asset_id:
            log.warning("Сделка %s: нет номера предмета, пропускаю", t.get("id"))
            continue
        buyer = int(t["buyer_id"])
        plan = plans.setdefault(buyer, OfferPlan(buyer, t.get("trade_url"), t.get("trade_token")))
        plan.asset_ids.append(int(asset_id))
        plan.trade_ids.append(int(t["id"]))
    return list(plans.values())


def find_existing(plan: OfferPlan, offers: list[dict]) -> dict | None:
    """Живой обмен этому покупателю, в котором уже есть все нужные предметы."""
    wanted = {str(a) for a in plan.asset_ids}
    for offer in offers:
        if (offer["state"] in (OFFER_ACTIVE, OFFER_NEEDS_CONFIRMATION, OFFER_ACCEPTED)
                and offer["other_steam_id64"] == str(plan.buyer_id)
                and wanted <= {str(a) for a in offer["given_asset_ids"]}):
            return offer
    return None
