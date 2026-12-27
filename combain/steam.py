"""
Сессия Steam — одна на аккаунт, общая для всех площадок.

Отвечает за вход, хранение и продление сессии, отправку обменов
и подтверждение через Steam Guard. Подтверждаются только обмены,
номер которых передан явно: чужие и ручные операции не затрагиваются.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Awaitable, Callable
from typing import Any

import aiohttp

from .health import Health
from .logs import scope
from .net import describe_error, make_session
from .steamapi import COMMUNITY, STEAMID64_BASE, SessionExpired, SteamClient, dump_cookies, restore_cookies

log = logging.getLogger(__name__)

_CS2_APPID = 730
_KEEPALIVE_INTERVAL = 20 * 60
_TRADE_HISTORY_MAX = 250  # MAX_TRADE_HISTORY_FETCH в расширении CSFloat
_SYNC_RETRIES = 2
_STATE_COOKIES = "steam_cookies"

# Состояния обмена (ETradeOfferState)
OFFER_ACTIVE = 2
OFFER_ACCEPTED = 3
OFFER_NEEDS_CONFIRMATION = 9
OFFER_IN_ESCROW = 11

# Входы разных аккаунтов идут по очереди, чтобы не упереться в лимит Steam.
_login_gate = asyncio.Semaphore(1)
_LOGIN_SPACING = 3.0


class TradeStatus:
    """Статусы ``IEconService/GetTradeHistory`` (ETradeStatus)."""
    INIT = 0
    PRE_COMMITTED = 1
    COMMITTED = 2
    COMPLETE = 3
    FAILED = 4
    PARTIAL_SUPPORT_ROLLBACK = 5
    FULL_SUPPORT_ROLLBACK = 6
    SUPPORT_ROLLBACK_SELECTIVE = 7
    ROLLBACK_FAILED = 8
    ROLLBACK_ABANDONED = 9
    IN_ESCROW = 10
    ESCROW_ROLLBACK = 11
    TRADE_PROTECTION_ROLLBACK = 12


_REPORTED_TRADE_STATUSES = frozenset({
    TradeStatus.COMMITTED, TradeStatus.COMPLETE, TradeStatus.FAILED, TradeStatus.TRADE_PROTECTION_ROLLBACK,
})
_BLOCKED_RE = re.compile(r'class=".+?ignored.+?".*?id=".+?".*?data-steamid="(7656\d+)"', re.S)


class SteamUnavailable(Exception):
    """Войти в Steam не удалось."""


class SteamSession:
    def __init__(
        self,
        account: dict,
        load_state: Callable[[str], Any],
        save_state: Callable[[str, Any], None],
    ) -> None:
        self.steam_id = int(account["steam_id"])
        self.proxy = account["proxy"] if account["steam_use_proxy"] else ""
        self.health = Health()
        self.logged_in = False
        self.error: str | None = None
        self._load_state = load_state
        self._save_state = save_state
        self._login_lock = asyncio.Lock()
        self._last_login = 0.0
        self._failures = 0
        self._next_attempt = 0.0
        self._keepalive: asyncio.Task | None = None
        self._client = SteamClient(
            steam_id=self.steam_id,
            username=account["login"],
            password=account["password"],
            shared_secret=account["shared_secret"],
            identity_secret=account["identity_secret"],
            session=make_session(self.proxy, raise_for_status=True),
            user_agent=account["user_agent"],
        )

    # ── вход и сессия ─────────────────────────────────────────────────────────

    async def ready(self) -> "SteamSession":
        """Дождаться рабочей сессии. При ошибке входа — SteamUnavailable."""
        if self.logged_in:
            return self
        async with self._login_lock:
            if self.logged_in:
                return self
            if (wait := self._next_attempt - time.monotonic()) > 0:
                await asyncio.sleep(wait)
            try:
                await self._sync_clock()
                if not await self._restore():
                    await self._full_login()
            except Exception as exc:
                self._note_failure(exc)
                raise SteamUnavailable(self.error) from exc
            self._failures = 0
            self.error = None
            self.logged_in = True
            self.health.ok("Вход в Steam")
            if self._keepalive is None:
                self._keepalive = asyncio.create_task(self._keepalive_loop())
            return self

    def _note_failure(self, exc: Exception) -> None:
        """Частые неудачные входы приводят к временной блокировке со стороны Steam."""
        self._failures += 1
        self._next_attempt = time.monotonic() + min(60 * 3 ** (self._failures - 1), 1800)
        self.error = f"Не удалось войти в Steam: {_login_error(exc)}"
        self.health.fail("Вход в Steam", self.error)

    async def close(self) -> None:
        if self._keepalive:
            self._keepalive.cancel()
            await asyncio.gather(self._keepalive, return_exceptions=True)
        if self.logged_in:
            self._persist()
        await self._client.session.close()

    async def _sync_clock(self) -> None:
        """От времени зависят коды входа и подтверждения, а часы на ПК бывают неточными."""
        offset = await self._client.sync_clock()
        if abs(offset) > 30:
            log.warning("Часы компьютера расходятся со Steam на %.0f сек. Учитываю поправку, "
                        "но лучше включить синхронизацию времени в Windows.", offset)

    async def _restore(self) -> bool:
        """Продолжить сохранённую сессию без ввода пароля."""
        cookies = self._load_state(_STATE_COOKIES)
        if not cookies:
            return False
        try:
            restore_cookies(self._client.session, cookies)
            if not self._client.refresh_token_alive():
                return False
            if not self._client.token_alive():
                await self._client.refresh()
            if not self._client.token_alive() or not await self._client.is_alive():
                return False
        except (aiohttp.ClientConnectionError, asyncio.TimeoutError):
            raise  # нет сети — вход по паролю тоже не поможет
        except Exception as exc:
            log.info("Сохранённая сессия Steam не подошла (%s)", describe_error(exc))
            return False
        self._persist()
        log.info("Сессия Steam восстановлена")
        return True

    async def _full_login(self) -> None:
        async with _login_gate:
            log.info("Вхожу в Steam…")
            try:
                await self._client.login()
            finally:
                await asyncio.sleep(_LOGIN_SPACING)
        self._last_login = time.monotonic()
        self._persist()
        log.info("Вход в Steam выполнен")

    def _persist(self) -> None:
        try:
            self._save_state(_STATE_COOKIES, dump_cookies(self._client.session))
        except Exception as exc:
            log.warning("Не удалось сохранить сессию Steam: %s", exc)

    async def relogin(self) -> None:
        async with self._login_lock:
            # Другая площадка этого аккаунта только что обновила сессию.
            if self._last_login and time.monotonic() - self._last_login < 300:
                return
            # Не долбим Steam входами, если пароль сменили или сработал лимит.
            if time.monotonic() < self._next_attempt:
                raise SteamUnavailable(self.error or "Steam недоступен")
            try:
                await self._full_login()
            except Exception as exc:
                self._note_failure(exc)
                raise SteamUnavailable(self.error) from exc
            self._failures, self.error = 0, None
            self.health.ok("Вход в Steam")

    async def ensure_fresh(self) -> None:
        """Продлить токен доступа, если он истёк или вот-вот истечёт."""
        if self._client.token_alive(reserve=120):
            return
        log.info("Продлеваю токен Steam")
        try:
            await self._client.refresh()
            if self._client.token_alive(reserve=120):
                self._persist()
                return
        except Exception as exc:
            log.warning("Не удалось продлить токен Steam: %s", describe_error(exc))
        await retry(self.relogin, label="Вход в Steam", attempts=_SYNC_RETRIES)

    async def _keepalive_loop(self) -> None:
        scope.set(scope.get()._replace(market="Steam"))
        while True:
            await asyncio.sleep(_KEEPALIVE_INTERVAL)
            try:
                if await self._client.is_alive():
                    await self.ensure_fresh()
                else:
                    log.warning("Сессия Steam истекла, вхожу заново")
                    await retry(self.relogin, label="Вход в Steam", attempts=_SYNC_RETRIES)
                self.health.ok("Вход в Steam")
            except Exception as exc:
                self.health.fail("Вход в Steam", describe_error(exc))
                log.error("Проверка сессии Steam: %s", describe_error(exc))

    @property
    def http(self) -> aiohttp.ClientSession:
        return self._client.session

    @property
    def login_secure(self) -> str:
        """Значение cookie ``steamLoginSecure``: ``{steamid}%7C%7C{token}``."""
        return f"{self.steam_id}%7C%7C{self._client.access_token}"

    @property
    def session_id(self) -> str:
        return self._client.session_id

    async def token_steam_id(self) -> str:
        try:
            await self.ensure_fresh()
            return str(self._client.access_token_data.get("sub") or "")
        except Exception as exc:
            log.warning("Нет токена Steam Web API: %s", describe_error(exc))
            return ""

    # ── обмены ────────────────────────────────────────────────────────────────

    async def _inventory(self) -> set[int]:
        items: set[int] = set()
        last: str | None = None
        while True:
            page, last = await retry(
                lambda la=last: self._client.inventory_page(_CS2_APPID, 2, la),
                label="Инвентарь Steam", reauth=self.relogin,
            )
            if last is None or page <= items:  # второе условие — защита от зацикливания
                return items | page
            items |= page

    async def require_items(self, asset_ids: list[int]) -> None:
        """Убедиться, что все предметы CS2 на месте: иначе площадка не засчитает обмен."""
        inventory = await self._inventory()
        if missing := [a for a in asset_ids if a not in inventory]:
            raise RuntimeError(f"Предметов нет в инвентаре: {', '.join(map(str, missing))}")

    async def send_offer(self, partner: int, assets: list[dict], token: str, message: str) -> str:
        """
        Отправить обмен и вернуть его номер. Подтверждение — отдельным шагом.

        При обрыве связи запрос не повторяется: Steam мог успеть создать обмен.
        Следующий цикл увидит его в списке отправленных и не создаст второй.
        """
        await self.ensure_fresh()
        return await retry(
            lambda: self._client.send_offer(partner, assets, token, message),
            label="Отправка обмена", attempts=0, reauth=self.relogin,
        )

    async def confirm_offer(self, offer_id: str | int) -> bool:
        """Подтвердить обмен через Steam Guard. True, только если Steam это подтвердил."""
        offer_id = int(offer_id)
        for attempt in range(4):
            try:
                confs = await retry(
                    lambda: self._client.confirmations(),
                    label="Список подтверждений", attempts=_SYNC_RETRIES, reauth=self.relogin,
                )
                conf = next((c for c in confs if c.creator_id == offer_id), None)
                if conf:
                    await retry(
                        lambda: self._client.allow(conf),
                        label="Подтверждение обмена", attempts=1, reauth=self.relogin,
                    )
                    self.health.ok("Подтверждение обменов")
                    return True
            except Exception as exc:
                self.health.fail("Подтверждение обменов", describe_error(exc))
                log.warning("Обмен %s: подтвердить не удалось: %s", offer_id, describe_error(exc))
            state = await self.offer_state(offer_id)
            if state in (OFFER_ACTIVE, OFFER_ACCEPTED, OFFER_IN_ESCROW):
                return True
            if state not in (None, OFFER_NEEDS_CONFIRMATION):
                return False  # отменён или отклонён
            await asyncio.sleep(2 * (attempt + 1))  # подтверждение появляется не сразу
        return False

    async def active_sent_offers(self) -> list[dict]:
        """
        Активные отправленные обмены. При ошибке бросает исключение: «неизвестно»
        нельзя путать с «обменов нет», иначе уйдёт дубликат.
        """
        return (await self.offer_states(active_only=True))["sent"]

    async def cancel_offer(self, offer_id: str | int) -> bool:
        try:
            await retry(lambda: self._client.cancel_offer(int(offer_id)),
                        label="Отмена обмена", attempts=_SYNC_RETRIES, reauth=self.relogin)
            return True
        except Exception as exc:
            log.error("Обмен %s: отменить не удалось: %s", offer_id, describe_error(exc))
            return False

    async def offer_state(self, offer_id: str | int) -> int | None:
        """Текущее состояние отправленного обмена или None, если узнать не удалось."""
        try:
            offers = await self.offer_states()
        except Exception as exc:
            log.warning("Обмен %s: не удалось узнать состояние: %s", offer_id, describe_error(exc))
            return None
        return next((o["state"] for o in offers["sent"] if str(o["offer_id"]) == str(offer_id)), None)

    # ── данные Steam Web API в формате расширения CSFloat ─────────────────────

    async def _web_api(self, method: str, params: dict, label: str) -> dict:
        await self.ensure_fresh()
        try:
            result = await retry(lambda: self._client.web_api(method, params),
                                 label=label, attempts=_SYNC_RETRIES, reauth=self.relogin)
        except Exception as exc:
            self.health.fail("Steam Web API", describe_error(exc))
            raise
        self.health.ok("Steam Web API")
        return result

    async def trade_history(self, max_trades: int = _TRADE_HISTORY_MAX) -> list[dict]:
        """Как ``getTradeHistoryFromAPI`` в расширении CSFloat."""
        response = await self._web_api(
            "IEconService/GetTradeHistory",
            {"max_trades": max_trades, "include_failed": 1, "get_descriptions": 0}, "История обменов",
        )
        now = time.time()
        entries: list[dict] = []
        for t in response.get("trades") or []:
            if t.get("status") not in _REPORTED_TRADE_STATUSES:
                continue
            escrow_end = t.get("time_escrow_end")
            if escrow_end and int(escrow_end) >= now:
                continue
            received, given = _cs2_assets(t.get("assets_received")), _cs2_assets(t.get("assets_given"))
            if not received and not given:
                continue
            other = t.get("steamid_other")
            entry = {
                "other_party_url": f"https://steamcommunity.com/profiles/{other}",
                "other_party_id": other,
                "received_assets": received,
                "given_assets": given,
                "trade_id": t.get("tradeid"),
                "time_settlement": t.get("time_settlement"),
                "status": t.get("status"),
                "rollback_trade": t.get("rollback_trade"),
                "time_init": t.get("time_init"),
            }
            entries.append({k: v for k, v in entry.items() if v is not None})
        return entries

    async def offer_states(self, *, active_only: bool = False) -> dict[str, list[dict]]:
        """Отправленные и полученные обмены, как ``offerStateMapper`` в расширении."""
        response = await self._web_api(
            "IEconService/GetTradeOffers",
            {"get_sent_offers": 1, "get_received_offers": 1, "get_descriptions": 0,
             **({"active_only": 1} if active_only else {})}, "Состояние обменов",
        )
        return {
            "sent": [_map_offer(o) for o in response.get("trade_offers_sent") or []],
            "received": [_map_offer(o) for o in response.get("trade_offers_received") or []],
        }

    async def blocked_steam_ids(self) -> list[str]:
        url = COMMUNITY / f"profiles/{self.steam_id}/friends/blocked"

        async def fetch() -> str:
            async with self._client.session.get(url, params={"ajax": "1", "l": "english"}) as r:
                return await r.text()

        text = await retry(fetch, label="Чёрный список Steam", attempts=_SYNC_RETRIES)
        if "blocked" not in text.lower():
            raise RuntimeError("Не удалось прочитать чёрный список Steam")
        return _BLOCKED_RE.findall(text)


# ── вспомогательное ───────────────────────────────────────────────────────────

def _login_error(exc: Exception) -> str:
    if isinstance(exc, aiohttp.ClientResponseError) and exc.status == 429:
        return "Steam временно ограничил входы, попробую позже"
    return describe_error(exc)


def _cs2_assets(assets: list[dict] | None) -> list[dict]:
    return [{"asset_id": a.get("assetid"), "new_asset_id": a.get("new_assetid")}
            for a in assets or () if int(a.get("appid", 0)) == _CS2_APPID]


def _map_offer(o: dict) -> dict:
    account_id = o.get("accountid_other")
    return {
        "offer_id": o.get("tradeofferid"),
        "state": o.get("trade_offer_state"),
        "given_asset_ids": [i.get("assetid") for i in o.get("items_to_give") or ()],
        "received_asset_ids": [i.get("assetid") for i in o.get("items_to_receive") or ()],
        "time_created": o.get("time_created"),
        "time_updated": o.get("time_updated"),
        "other_steam_id64": str(STEAMID64_BASE + int(account_id)) if account_id is not None else None,
    }


async def retry(
    fn: Callable[[], Awaitable[Any]], *, label: str, attempts: int = 5, delay: float = 3.0,
    reauth: Callable[[], Awaitable[None]] | None = None,
) -> Any:
    """
    Повторить вызов при сетевых сбоях с нарастающей паузой.

    При отказе в авторизации один раз выполняет *reauth* и повторяет вызов.
    Прочие ошибки пробрасываются сразу.
    """
    reauthed = False
    failures = 0
    while True:
        try:
            return await fn()
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError, SessionExpired) as exc:
            rejected = isinstance(exc, SessionExpired) or (
                isinstance(exc, aiohttp.ClientResponseError) and exc.status == 401)
            if rejected:
                if reauth is None or reauthed:
                    raise
                log.warning("%s: сессия отклонена, вхожу заново", label)
                await reauth()
                reauthed = True
                continue
            failures += 1
            if failures > attempts:
                raise
            log.warning("%s: %s. Повтор через %.0f сек (%d из %d)",
                        label, describe_error(exc), delay, failures, attempts)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60.0)
