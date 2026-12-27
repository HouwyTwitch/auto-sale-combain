"""
CS.Money: создание обменов по купленным предметам.

Воспроизводит логику расширения CS.Money:
  1. ``active-offers`` показывает сделки в статусе CREATING без обмена Steam;
  2. бот сообщает CS.Money о начале, отправляет обмен покупателю;
  3. передаёт CS.Money номер обмена и зашифрованную сессию Steam;
  4. подтверждает обмен через Steam Guard.

Номер отправленного обмена сразу сохраняется на диск. Если связь оборвётся на
любом шаге, бот продолжит с того же места и не создаст второй обмен.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlparse

from ...aio import run_together
from ...net import describe_error
from ...steam import OFFER_ACTIVE, OFFER_NEEDS_CONFIRMATION
from .client import CsMoneyClient, RateLimitedError, SessionExpiredError
from .crypto import encrypt_message
from .openid import openid_login

if TYPE_CHECKING:
    from ...runtime import Context

log = logging.getLogger(__name__)

_RELOGIN_COOLDOWN = 120
_CONFIRM_INTERVAL = 15
_CONFIRM_GIVE_UP = 3600


async def run(ctx: "Context") -> None:
    client = CsMoneyClient(ctx.load("cookies", {}), ctx.health, ctx.proxy)
    try:
        bot = CsMoneyBot(ctx, client)
        await bot.connect()
        ctx.ready()
        log.info("Подключено к CS.Money")
        await run_together(bot.offers_loop(), bot.notifications_loop(), bot.confirmations_loop())
    finally:
        client.close()


class CsMoneyBot:
    def __init__(self, ctx: "Context", client: CsMoneyClient) -> None:
        self._ctx = ctx
        self._cm = client
        self._st = ctx.steam
        self._last_login = 0.0
        self._login_lock = asyncio.Lock()
        # {id сделки CS.Money: {offer, reported, confirmed, ts}}
        self._sent: dict[str, dict[str, Any]] = ctx.load("sent", {})

    def _save(self) -> None:
        self._ctx.save("sent", self._sent)

    # ── сессия ────────────────────────────────────────────────────────────────

    async def connect(self) -> None:
        if self._ctx.load("cookies"):
            try:
                await self._cm.get_user_store()
                return
            except SessionExpiredError:
                log.info("Сохранённая сессия CS.Money истекла")
        await self._login()
        await self._cm.get_user_store()

    async def _login(self) -> None:
        async with self._login_lock:
            if self._last_login:
                if (ago := time.monotonic() - self._last_login) < 10:
                    return  # соседний цикл только что вошёл
                if ago < _RELOGIN_COOLDOWN:
                    raise RuntimeError("CS.Money отклоняет сессию сразу после входа. Проверьте прокси и доступ к сайту")
            log.info("Вхожу в CS.Money через Steam…")
            await self._st.ensure_fresh()
            cookies = await asyncio.to_thread(
                openid_login, self._st.login_secure, self._st.session_id,
                steam_proxy=self._st.proxy, market_proxy=self._ctx.proxy,
            )
            self._cm.update_cookies(cookies)
            self._ctx.save("cookies", cookies)
            self._last_login = time.monotonic()

    async def _credentials(self) -> dict[str, str]:
        """Сессия Steam, зашифрованная открытым ключом CS.Money."""
        await self._st.ensure_fresh()
        key = await self._cm.get_security_key()
        return {
            "session_id": encrypt_message(key["publicKey"], self._st.session_id),
            "session_data": encrypt_message(key["publicKey"], self._st.login_secure),
            "correlation_id": key["correlationId"],
        }

    # ── циклы ─────────────────────────────────────────────────────────────────

    async def offers_loop(self) -> None:
        while True:
            await self._guard("Активные сделки", self.process_offers)
            await asyncio.sleep(float(self._ctx.settings["offers_interval"]))

    async def notifications_loop(self) -> None:
        since = int(time.time() * 1000)

        async def poll() -> None:
            nonlocal since
            items = (await self._cm.get_notifications(since)).get("notifications") or []
            bought = [n for n in items if n.get("type") == "OFFER_BOUGHT"]
            since = max([since, *(n.get("date", 0) + 1 for n in items)])
            if bought:
                await self.process_offers()
                await self._cm.mark_notifications_viewed([n["id"] for n in bought if n.get("id")])

        while True:
            await asyncio.sleep(float(self._ctx.settings["poll_interval"]))
            await self._guard("Уведомления", poll)

    async def confirmations_loop(self) -> None:
        while True:
            await asyncio.sleep(_CONFIRM_INTERVAL)
            pending = [k for k, e in self._sent.items() if not e["confirmed"]]
            if pending:
                async with self._ctx.busy:
                    for offer_id in pending:
                        await self._confirm(offer_id)

    async def _guard(self, name: str, fn) -> None:
        """Один шаг цикла: ошибки не роняют бота, истёкшая сессия обновляется."""
        try:
            await fn()
            self._ctx.health.ok(name)
        except SessionExpiredError:
            await self._login()  # не вышло — бота перезапустит супервизор с паузой
        except RateLimitedError as exc:
            log.warning("%s Повторю позже", f"{exc}.")
        except Exception as exc:
            self._ctx.health.fail(name, describe_error(exc))
            log.error("%s: %s", name, describe_error(exc), exc_info=exc)

    # ── сделки ────────────────────────────────────────────────────────────────

    async def process_offers(self) -> None:
        async with self._ctx.busy:
            data = await self._cm.get_active_offers()
            offers = data.get("activeOffers") or []

            if data.get("historyOutdate"):
                log.info("CS.Money запросил синхронизацию истории обменов")
                try:
                    await self._cm.send_session(**await self._credentials())
                except SessionExpiredError:
                    raise
                except Exception as exc:
                    log.error("Синхронизация истории не удалась: %s", describe_error(exc))

            active = {str(o.get("id")) for o in offers}
            done = [k for k, e in self._sent.items() if k not in active and e["confirmed"]]
            for k in done:
                del self._sent[k]
            if done:
                self._save()

            for offer in offers:
                if offer.get("type") == "SELL" and offer.get("status") == "CREATING" and not offer.get("steamOfferId"):
                    await self._deliver(offer)

    async def _deliver(self, offer: dict) -> None:
        offer_id = str(offer["id"])
        title = ", ".join(_item_name(o) for o in offer.get("sellOrders") or [])
        entry = self._sent.get(offer_id)
        if entry and entry["reported"]:
            return  # CS.Money ещё не обновил статус; подтверждение ведёт отдельный цикл
        try:
            if not entry:
                self._ctx.deal(offer_id, "new", title=title)
                log.info("Продажа: %s", title or offer_id)
                entry = {"offer": await self._send(offer), "reported": False, "confirmed": False, "ts": time.time()}
                self._sent[offer_id] = entry
                self._save()
                self._ctx.deal(offer_id, "sent", offer_id=entry["offer"])
                log.info("Обмен %s отправлен", entry["offer"])
            await self._cm.report_trade_offer(
                offer_id=offer["id"], trade_offer_id=entry["offer"], **await self._credentials())
            entry["reported"] = True
            self._save()
        except (SessionExpiredError, RateLimitedError):
            raise
        except Exception as exc:
            error = describe_error(exc)
            log.error("Сделка %s: %s", offer_id, error)
            self._ctx.deal(offer_id, "error", error=error)
            if not entry:
                try:
                    await self._cm.delete_trade_offer_draft(offer["id"])
                except SessionExpiredError:
                    raise
                except Exception as del_exc:
                    log.warning("Сделка %s: черновик не удалён: %s", offer_id, describe_error(del_exc))
            return
        await self._confirm(offer_id)

    async def _send(self, offer: dict) -> str:
        """Отправить обмен покупателю или найти уже отправленный; вернуть номер."""
        buyer = offer.get("buyer") or {}
        partner = str(buyer.get("steamId64") or "")
        # buyer.token — полная ссылка на обмен с параметром token
        token = (parse_qs(urlparse(buyer.get("token") or "").query).get("token") or [""])[0]
        assets = [
            {"appid": o.get("appId", 730), "contextid": "2", "amount": 1,
             "assetid": str((o.get("asset") or {}).get("id") or "")}
            for o in offer.get("sellOrders") or []
        ]
        if not partner or not token or not assets or not all(a["assetid"] for a in assets):
            raise RuntimeError("В сделке CS.Money нет данных покупателя или предмета")

        # Запрос мог дойти до Steam раньше, чем оборвалась связь.
        wanted = {a["assetid"] for a in assets}
        for o in (await self._st.offer_states())["sent"]:
            if (o["state"] in (OFFER_ACTIVE, OFFER_NEEDS_CONFIRMATION) and o["other_steam_id64"] == partner
                    and set(map(str, o["given_asset_ids"])) == wanted and not o["received_asset_ids"]):
                return str(o["offer_id"])

        await self._cm.initiate_trade_offer(offer["id"])
        return await self._st.send_offer(
            int(partner), assets, token,
            offer.get("message") or f"Automatically generated from CS.MONEY Market. OfferID: {offer['id']}",
        )

    async def _confirm(self, offer_id: str) -> None:
        entry = self._sent.get(offer_id)
        if not entry or entry["confirmed"]:
            return
        if await self._st.confirm_offer(entry["offer"]):
            log.info("Обмен %s подтверждён", entry["offer"])
            self._ctx.deal(offer_id, "confirmed", offer_id=entry["offer"])
        elif time.time() - entry["ts"] > _CONFIRM_GIVE_UP:
            log.error("Обмен %s не удалось подтвердить за час, проверьте его в Steam", entry["offer"])
            self._ctx.deal(offer_id, "error", error="Обмен не подтверждён за час")
        else:
            return
        entry["confirmed"] = True
        self._save()


def _item_name(order: dict) -> str:
    asset = order.get("asset") or {}
    names = asset.get("names") or {}
    return names.get("full") or names.get("short") or asset.get("name") or "предмет"
