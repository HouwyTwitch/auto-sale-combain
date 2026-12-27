"""
Запуск и надзор за ботами.

Каждая площадка каждого аккаунта — отдельная задача: сбой одной не влияет на
остальные. После ошибки задача перезапускается с нарастающей паузой.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

from .health import Health
from .logs import Scope, redact, scope
from .markets.buff.processor import run as run_buff
from .markets.csfloat.processor import run as run_csfloat
from .markets.csmoney.processor import run as run_csmoney
from .net import describe_error
from .schema import MARKETS, secrets_of
from .steam import OFFER_ACCEPTED, OFFER_ACTIVE, OFFER_NEEDS_CONFIRMATION, SteamSession, SteamUnavailable
from .store import Store

log = logging.getLogger(__name__)

_BACKOFF = (15, 30, 60, 180, 600, 1800)
_STABLE_AFTER = 600     # столько секунд без сбоев обнуляют паузу
_STOP_TIMEOUT = 20      # ждём завершения текущей выдачи перед остановкой
_DEALS_INTERVAL = 180


class Context:
    """Всё, что нужно боту площадки: настройки, Steam, учёт сделок и состояния."""

    def __init__(self, store: Store, account: dict, market: str, steam: SteamSession, health: Health) -> None:
        self._store = store
        self._market = market
        self.account_id = account["id"]
        self.steam = steam
        self.health = health
        self.settings: dict[str, Any] = account["markets"][market]
        self.user_agent: str = account["user_agent"]
        self.proxy: str = self.settings["proxy"] or account["proxy"]
        self.ready: Callable[[], None] = lambda: None  # бот сообщает, что вошёл на площадку
        # Удерживается во время выдачи предметов, чтобы не прервать её на середине.
        self.busy = asyncio.Lock()

    def deal(self, ext_id: object, status: str, **fields: Any) -> None:
        if fields.get("error"):
            fields["error"] = redact(fields["error"])
        self._store.record_deal(self.account_id, self._market, str(ext_id), status, **fields)

    def load(self, key: str, default: Any = None) -> Any:
        return self._store.load_state(self.account_id, f"{self._market}:{key}", default)

    def save(self, key: str, value: Any) -> None:
        self._store.save_state(self.account_id, f"{self._market}:{key}", value)


RUNNERS: dict[str, Callable[[Context], Awaitable[None]]] = {
    "csfloat": run_csfloat,
    "csmoney": run_csmoney,
    "buff": run_buff,
}


class Service:
    """Одна площадка одного аккаунта."""

    def __init__(self, store: Store, account: dict, market: str, steam: SteamSession) -> None:
        self.status = "starting"  # starting | running | error | stopping
        self.error: str | None = None
        self.since = time.time()
        self.retry_at: float | None = None
        self.restarts = 0
        self.health = Health()
        self._ctx = Context(store, account, market, steam, self.health)
        self._ctx.ready = lambda: self._set("running")
        self._market = market
        self._scope = Scope(account["id"], account["name"], MARKETS[market]["title"])
        self._task = asyncio.create_task(self._supervise())

    def _set(self, status: str, error: str | None = None) -> None:
        self.status, self.error, self.since = status, error, time.time()

    async def _supervise(self) -> None:
        scope.set(self._scope)
        failures = 0
        while True:
            started = None
            try:
                self.retry_at = None
                self._set("starting")
                await self._ctx.steam.ready()
                started = time.monotonic()
                await RUNNERS[self._market](self._ctx)
                raise RuntimeError("Бот неожиданно завершил работу")
            except Exception as exc:
                error = redact(describe_error(exc))
                if started and time.monotonic() - started > _STABLE_AFTER:
                    failures = 0
                pause = _BACKOFF[min(failures, len(_BACKOFF) - 1)]
                failures += 1
                self.restarts += 1
                self.retry_at = time.time() + pause
                self._set("error", error)
                log.error("%s. Перезапуск через %d сек", error.rstrip("."), pause,
                          exc_info=None if isinstance(exc, SteamUnavailable) else exc)
                await asyncio.sleep(pause)

    async def stop(self) -> None:
        self._set("stopping")
        try:
            await asyncio.wait_for(self._ctx.busy.acquire(), _STOP_TIMEOUT)
        except asyncio.TimeoutError:
            pass
        self._task.cancel()
        await asyncio.gather(self._task, return_exceptions=True)

    def snapshot(self) -> dict:
        status = "degraded" if self.status == "running" and self.health.failing else self.status
        return {"status": status, "error": self.error, "since": self.since, "retry_at": self.retry_at,
                "restarts": self.restarts, "checks": self.health.snapshot()}


class AccountRuntime:
    def __init__(self, store: Store, account: dict) -> None:
        self._store = store
        self.account = account
        self._lock = asyncio.Lock()
        self._steam: SteamSession | None = None
        self._services: dict[str, Service] = {}
        self._deals_task: asyncio.Task | None = None

    async def reconcile(self, *, restart: set[str] = frozenset(), reset_steam: bool = False, closing: bool = False) -> None:
        """Привести запущенные боты в соответствие с настройками аккаунта."""
        async with self._lock:
            account = self.account
            wanted = set() if closing or account["paused"] else {
                m for m, cfg in account["markets"].items() if cfg["enabled"]}
            if reset_steam:
                restart = set(MARKETS)
            stopping = [m for m in self._services if m not in wanted or m in restart]
            await asyncio.gather(*(self._services[m].stop() for m in stopping))
            for m in stopping:
                del self._services[m]
            if self._steam and (reset_steam or not wanted):
                if self._deals_task:
                    self._deals_task.cancel()
                    await asyncio.gather(self._deals_task, return_exceptions=True)
                    self._deals_task = None
                await self._steam.close()
                self._steam = None
            if not wanted:
                return
            token = scope.set(Scope(account["id"], account["name"], "Steam"))
            try:
                if self._steam is None:
                    aid = account["id"]
                    self._steam = SteamSession(
                        account,
                        lambda key: self._store.load_state(aid, key),
                        lambda key, value: self._store.save_state(aid, key, value),
                    )
                    self._deals_task = asyncio.create_task(self._track_deals(self._steam))
            finally:
                scope.reset(token)
            for m in MARKETS:
                if m in wanted and m not in self._services:
                    self._services[m] = Service(self._store, account, m, self._steam)

    async def _track_deals(self, steam: SteamSession) -> None:
        """Отслеживать, чем закончились отправленные обмены."""
        while True:
            await asyncio.sleep(_DEALS_INTERVAL)
            try:
                deals = self._store.open_deals(self.account["id"])
                if not deals or not steam.logged_in:
                    continue
                states = {str(o["offer_id"]): o["state"] for o in (await steam.offer_states())["sent"]}
                for d in deals:
                    if update := deal_status(states.get(d["offer_id"])):
                        status, error = update
                        self._store.record_deal(d["account_id"], d["market"], d["ext_id"], status, error=error)
            except Exception as exc:
                log.warning("Не удалось обновить состояние сделок: %s", describe_error(exc))

    def snapshot(self) -> dict:
        steam = self._steam
        return {
            "steam": {
                "status": "off" if not steam else "running" if steam.logged_in else "error" if steam.error else "starting",
                "error": steam.error if steam else None,
                "checks": steam.health.snapshot() if steam else [],
            },
            "services": {m: s.snapshot() for m, s in self._services.items()},
        }


_FAILED_STATES = {
    4: "Покупатель сделал встречное предложение", 5: "Срок обмена истёк", 6: "Обмен отменён",
    7: "Покупатель отклонил обмен", 8: "Предмет больше недоступен", 10: "Обмен отменён в мобильном приложении",
}


def deal_status(state: int | None) -> tuple[str, str | None] | None:
    """Состояние обмена Steam → статус сделки в панели."""
    if state == OFFER_ACCEPTED:
        return "accepted", None
    if state == OFFER_ACTIVE:
        return "confirmed", None
    if state == OFFER_NEEDS_CONFIRMATION:
        return "sent", None
    if state in _FAILED_STATES:
        return "failed", _FAILED_STATES[state]
    return None


class Manager:
    """Все аккаунты приложения."""

    def __init__(self, store: Store) -> None:
        self._store = store
        self._accounts: dict[str, AccountRuntime] = {}
        self._tasks: set[asyncio.Task] = set()
        self._started = False

    def _spawn(self, coro: Awaitable[None]) -> None:
        async def guarded() -> None:
            try:
                await coro
            except Exception:
                log.exception("Не удалось применить изменения")

        task = asyncio.create_task(guarded())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def start(self) -> None:
        if self._started:
            return
        self._started = True
        for account in self._store.accounts():
            self._accounts[account["id"]] = AccountRuntime(self._store, account)
        self._update_redaction()
        for rt in self._accounts.values():
            self._spawn(rt.reconcile())
        log.info("Приложение запущено, аккаунтов: %d", len(self._accounts))

    async def shutdown(self) -> None:
        await asyncio.gather(*(rt.reconcile(closing=True) for rt in self._accounts.values()), return_exceptions=True)
        for t in list(self._tasks):
            t.cancel()

    def _update_redaction(self) -> None:
        redact.set_secrets(set().union(*(secrets_of(rt.account) for rt in self._accounts.values())))

    def accounts(self) -> list[dict]:
        return [rt.account for rt in self._accounts.values()]

    def get(self, account_id: str) -> dict | None:
        rt = self._accounts.get(account_id)
        return rt.account if rt else None

    def save(self, account: dict) -> None:
        """Сохранить аккаунт и перезапустить только то, что затронуто изменениями."""
        self._store.save_account(account)
        rt = self._accounts.get(account["id"])
        if rt is None:
            rt = self._accounts[account["id"]] = AccountRuntime(self._store, account)
            self._update_redaction()
            self._spawn(rt.reconcile())
            return
        old, rt.account = rt.account, account
        self._update_redaction()

        def changed(*keys: str) -> bool:
            return any(old[k] != account[k] for k in keys)

        if changed("steam_id", "login"):
            self._store.save_state(account["id"], "steam_cookies", None)
            self._store.save_state(account["id"], "csmoney:cookies", None)
        steam_changed = changed("steam_id", "login", "password", "shared_secret", "identity_secret",
                                "proxy", "steam_use_proxy", "user_agent", "name")
        restart = {m for m in MARKETS if old["markets"][m] != account["markets"][m]}
        self._spawn(rt.reconcile(restart=restart, reset_steam=steam_changed))

    def restart(self, account_id: str, market: str | None = None) -> None:
        rt = self._accounts[account_id]
        self._spawn(rt.reconcile(restart={market}) if market else rt.reconcile(reset_steam=True))

    async def delete(self, account_id: str) -> None:
        rt = self._accounts.pop(account_id)
        await rt.reconcile(closing=True)
        self._store.delete_account(account_id)
        self._update_redaction()

    def snapshot(self, account_id: str) -> dict:
        return self._accounts[account_id].snapshot()
