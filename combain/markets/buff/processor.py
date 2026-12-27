"""
Buff.market: выдача проданных предметов.

Обмен от имени продавца отправляет сам Buff.market: бот передаёт ему
зашифрованную сессию Steam. Затем обмен нужно подтвердить через Steam Guard.

Подтверждается только обмен, который отдаёт предметы из заказов Buff
и ничего кроме них. Остальные ожидающие подтверждения бот не трогает.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING, Any

from ...aio import run_together
from ...net import describe_error, make_session
from ...steam import OFFER_ACCEPTED, OFFER_ACTIVE, OFFER_NEEDS_CONFIRMATION
from .client import AuthExpired, BuffClient, build_seller_info

if TYPE_CHECKING:
    from ...runtime import Context

log = logging.getLogger(__name__)

_CONFIRM_INTERVAL = 10
_GIVE_UP = 1800        # не дождались обмена от Buff за это время — ошибка
_RESUBMIT_AFTER = 600  # Buff принял заказ, но обмен так и не появился
_MAX_SUBMITS = 3


async def run(ctx: "Context") -> None:
    async with make_session(ctx.proxy) as http:
        client = BuffClient(ctx.settings["game"], http, ctx.health,
                            session_cookie=ctx.load("session", ""), user_agent=ctx.user_agent)
        if not await client.check_session():
            log.info("Вхожу в Buff.market через Steam…")
            await ctx.steam.ensure_fresh()
            await client.login_with_steam(ctx.steam.http)
            ctx.save("session", client.session_cookie)
        info = await client.get_account_info()
        ctx.ready()
        log.info("Подключено к Buff.market: %s", info.get("nickname") or info.get("name") or "профиль без имени")

        bot = BuffBot(ctx, client)
        try:
            await run_together(bot.orders_loop(), bot.confirmations_loop())
        except AuthExpired:
            ctx.save("session", None)
            raise


class BuffBot:
    def __init__(self, ctx: "Context", client: BuffClient) -> None:
        self._ctx = ctx
        self._buff = client
        self._st = ctx.steam
        self._last_heartbeat = 0.0
        # {id заказа: {asset, ts, submits, confirmed}} — заказы, переданные Buff.
        # Подтверждённый остаётся здесь, пока Buff не уберёт его из списка:
        # иначе тот же заказ ушёл бы на отправку повторно.
        self._pending: dict[str, dict[str, Any]] = ctx.load("pending", {})

    def _save(self) -> None:
        self._ctx.save("pending", self._pending)

    async def orders_loop(self) -> None:
        s = self._ctx.settings
        await self._cycle()
        while True:
            await asyncio.sleep(float(s["notif_interval"]))
            triggered = False
            try:
                triggered = await self._buff.get_to_deliver_count() > 0
            except AuthExpired:
                raise
            except Exception as exc:
                log.warning("Уведомления Buff.market недоступны: %s", describe_error(exc))
            now = time.monotonic()
            # Счётчик уведомлений может отставать: изредка читаем сам список.
            if triggered or now - self._last_heartbeat >= float(s["heartbeat_interval"]):
                self._last_heartbeat = now
                if await self._cycle():
                    await asyncio.sleep(float(s["post_run_delay"]))
                    await self._cycle()

    async def _cycle(self) -> bool:
        async with self._ctx.busy:
            try:
                sent = await self.deliver()
                self._ctx.health.ok("Обработка заказов")
                return sent
            except AuthExpired:
                raise
            except Exception as exc:
                self._ctx.health.fail("Обработка заказов", describe_error(exc))
                log.error("Обработка заказов: %s", describe_error(exc), exc_info=exc)
                return False

    async def deliver(self) -> bool:
        """Передать Buff новые заказы. True, если что-то отправлено."""
        now = time.time()
        batch: dict[str, dict[str, Any]] = {}
        orders = await self._buff.get_pending_sell_orders()
        listed = {str(o.get("id") or "") for o in orders}
        if gone := [k for k, e in self._pending.items() if e["confirmed"] and k not in listed]:
            for order_id in gone:
                del self._pending[order_id]
            self._save()

        for order in orders:
            order_id = str(order.get("id") or "")
            known = self._pending.get(order_id)
            if not order_id or (known and (
                known["confirmed"] or known["submits"] >= _MAX_SUBMITS or now - known["ts"] < _RESUBMIT_AFTER
            )):
                continue
            asset = str((order.get("asset_info") or {}).get("assetid") or "")
            title = order.get("_title") or f"Заказ {order_id}"
            self._ctx.deal(order_id, "new", title=title)
            if not asset:
                # Без номера предмета нельзя проверить, что именно подтверждается.
                log.error("Заказ %s: Buff не указал номер предмета, выдайте его вручную", order_id)
                self._ctx.deal(order_id, "error", error="Buff не указал номер предмета")
                continue
            batch[order_id] = {
                "asset": asset, "ts": now, "confirmed": False, "submits": known["submits"] if known else 0,
            }
            if order.get("has_sent_offer"):
                # Обмен уже создан (например, до перезапуска): осталось подтвердить.
                self._pending[order_id] = batch.pop(order_id)
                self._save()
            else:
                log.info("Продажа: %s", title)
        if not batch:
            return False

        await self._st.ensure_fresh()
        # Запоминаем до запроса: если ответ потеряется, обмен всё равно будет подтверждён.
        self._pending.update(batch)
        self._save()
        try:
            await self._buff.submit_send_offer(
                list(batch), build_seller_info(self._st.http), str(self._st.steam_id))
        except AuthExpired:
            for entry in batch.values():
                entry["ts"] = 0  # повторим сразу после входа
            self._save()
            raise
        except Exception as exc:
            for order_id in batch:
                self._ctx.deal(order_id, "error", error=describe_error(exc))
                # Повторим через минуту, а не при каждом опросе.
                self._pending[order_id]["ts"] = now - _RESUBMIT_AFTER + 60
            self._save()
            raise
        for order_id, entry in batch.items():
            entry["submits"] += 1
            self._ctx.deal(order_id, "sent")
        self._save()
        log.info("Заказов передано в Buff.market: %d. Жду обмены для подтверждения", len(batch))
        return True

    async def confirmations_loop(self) -> None:
        while True:
            await asyncio.sleep(_CONFIRM_INTERVAL)
            if all(e["confirmed"] for e in self._pending.values()):
                continue
            async with self._ctx.busy:
                try:
                    await self.confirm_pending()
                    self._ctx.health.ok("Подтверждение заказов")
                except Exception as exc:
                    self._ctx.health.fail("Подтверждение заказов", describe_error(exc))
                    log.warning("Подтверждение заказов: %s", describe_error(exc))

    async def confirm_pending(self) -> None:
        offers = (await self._st.offer_states())["sent"]
        by_asset = {e["asset"]: oid for oid, e in self._pending.items() if not e["confirmed"]}
        confirmed: set[str] = set()
        for offer in offers:
            given = {str(a) for a in offer["given_asset_ids"]}
            if not given or not given <= by_asset.keys() or offer["received_asset_ids"]:
                continue
            orders = [by_asset[a] for a in given]
            offer_id = str(offer["offer_id"])
            if offer["state"] == OFFER_NEEDS_CONFIRMATION:
                if not await self._st.confirm_offer(offer_id):
                    log.warning("Обмен %s пока не подтверждён", offer_id)
                    continue
                log.info("Обмен %s подтверждён", offer_id)
                status = "confirmed"
            elif offer["state"] == OFFER_ACTIVE:
                status = "confirmed"
            elif offer["state"] == OFFER_ACCEPTED:
                status = "accepted"
            else:
                continue
            for order_id in orders:
                self._ctx.deal(order_id, status, offer_id=offer_id)
            confirmed.update(orders)

        expired = [
            oid for oid, e in self._pending.items()
            if not e["confirmed"] and oid not in confirmed and time.time() - e["ts"] > _GIVE_UP
        ]
        for order_id in expired:
            log.error("Заказ %s: обмен от Buff.market так и не появился, проверьте его вручную", order_id)
            self._ctx.deal(order_id, "error", error="Обмен от Buff.market не появился")
            del self._pending[order_id]
        for order_id in confirmed:
            self._pending[order_id]["confirmed"] = True
        if confirmed or expired:
            self._save()
