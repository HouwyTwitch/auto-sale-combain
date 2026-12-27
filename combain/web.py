"""
Веб-панель. Слушает 127.0.0.1 и, если разрешено, адреса локальной сети (lan.py).

Защита от запросов с посторонних сайтов, открытых в том же браузере:
  * проверка Host — против DNS rebinding;
  * проверка Origin и обязательный заголовок X-Combain — против CSRF;
  * cookie сессии HttpOnly + SameSite=Strict;
  * строгая Content-Security-Policy, внешних ресурсов нет.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import time
from collections.abc import Callable
from importlib.resources import files

from aiohttp import web

from . import APP_ID, __version__, schema, winapi
from .lan import SUPPORTED as LAN_SUPPORTED
from .lan import LanAccess, lan_hostnames
from .logs import LogBuffer, set_level
from .paths import data_dir
from .runtime import Manager
from .schema import MARKETS, ValidationError
from .store import MIN_PASSWORD, Store, WrongPassword, derive_key

log = logging.getLogger(__name__)

HOST = "127.0.0.1"
_COOKIE = "combain_session"
_STATIC = {
    "/": ("index.html", "text/html"),
    "/app.css": ("app.css", "text/css"),
    "/app.js": ("app.js", "text/javascript"),
    "/icon.svg": ("icon.svg", "image/svg+xml"),
}
_PUBLIC_API = frozenset({"/api/ping", "/api/setup", "/api/login", "/api/shutdown-token"})
_SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; connect-src 'self'; "
        "form-action 'none'; base-uri 'none'; frame-ancestors 'none'"
    ),
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cache-Control": "no-store",
}


class ApiError(Exception):
    def __init__(self, status: int, message: str, fields: dict[str, str] | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.fields = fields or {}


class Panel:
    def __init__(self, store: Store, manager: Manager, logs: LogBuffer, port: int,
                 request_stop: Callable[[], None]) -> None:
        self._store = store
        self._manager = manager
        self._logs = logs
        self._port = port
        self._hosts = {f"{HOST}:{port}", f"localhost:{port}"}
        self.lan: LanAccess | None = None
        self._request_stop = request_stop
        self._sessions: dict[str, float] = {}
        self._auth_lock = asyncio.Lock()
        # Неудачные входы считаются по адресам: устройство в сети, подбирающее
        # пароль, не блокирует вход владельцу. {адрес: (ошибок, заблокирован до)}
        self._auth_failures: dict[str, tuple[int, float]] = {}
        # Первую настройку из локальной сети разрешает только код, который
        # установщик показывает владельцу.
        self.setup_code = secrets.token_hex(5)
        # Разрешает stop.bat остановить программу без пароля: токен лежит
        # в каталоге данных, доступном только текущему пользователю.
        self.stop_token = secrets.token_urlsafe(32)

    def build(self) -> web.Application:
        app = web.Application(middlewares=[self._middleware], client_max_size=256 * 1024)
        r = app.router
        for path in _STATIC:
            r.add_get(path, self._static)
        r.add_get("/api/ping", self._ping)
        r.add_post("/api/setup", self._setup)
        r.add_post("/api/login", self._login)
        r.add_post("/api/logout", self._logout)
        r.add_post("/api/shutdown-token", self._shutdown_token)
        r.add_get("/api/schema", self._schema)
        r.add_get("/api/state", self._state)
        r.add_get("/api/logs", self._get_logs)
        r.add_get("/api/deals", self._get_deals)
        r.add_post("/api/accounts", self._create)
        r.add_put("/api/accounts/{id}", self._update)
        r.add_delete("/api/accounts/{id}", self._delete)
        r.add_post("/api/accounts/{id}/restart", self._restart)
        r.add_post("/api/accounts/{id}/{market}/restart", self._restart)
        r.add_post("/api/pause-all", self._pause_all)
        r.add_get("/api/settings", self._get_settings)
        r.add_put("/api/settings", self._put_settings)
        r.add_post("/api/password", self._password)
        r.add_get("/api/backup", self._backup)
        r.add_post("/api/shutdown", self._shutdown)
        return app

    # ── безопасность ──────────────────────────────────────────────────────────

    @web.middleware
    async def _middleware(self, request: web.Request, handler) -> web.StreamResponse:
        try:
            self._check_request(request)
            response = await handler(request)
        except ApiError as exc:
            response = web.json_response({"error": str(exc), "fields": exc.fields}, status=exc.status)
        except ValidationError as exc:
            response = web.json_response({"error": "Проверьте выделенные поля", "fields": exc.errors}, status=422)
        except web.HTTPException as exc:
            response = web.json_response({"error": exc.reason}, status=exc.status)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Ошибка панели: %s %s", request.method, request.path)
            response = web.json_response({"error": "Внутренняя ошибка, подробности в журнале"}, status=500)
        response.headers.update(_SECURITY_HEADERS)
        return response

    def _check_request(self, request: web.Request) -> None:
        hosts, scheme = self._hosts, "http"
        if not self._is_local(request):
            local, peer = request.transport.get_extra_info("sockname")[0], request.remote or ""
            if not self.lan or not self.lan.allows(local, peer):
                raise ApiError(403, "Доступ только из локальной сети")
            hosts, scheme = {f"{h}:{self._port}" for h in (local, *lan_hostnames())}, "https"
        if request.headers.get("Host", "").lower() not in hosts:
            raise ApiError(403, "Недопустимый адрес")
        origin = request.headers.get("Origin")
        if origin is not None and origin.lower() not in {f"{scheme}://{h}" for h in hosts}:
            raise ApiError(403, "Запрос с постороннего сайта отклонён")
        if not request.path.startswith("/api/"):
            return
        if request.method != "GET" and request.headers.get("X-Combain") != "1":
            raise ApiError(403, "Запрос отклонён")
        if request.path in _PUBLIC_API:
            return
        token = request.cookies.get(_COOKIE, "")
        now = time.monotonic()
        if self._sessions.get(token, 0) < now or self._store.locked:
            self._sessions.pop(token, None)
            raise ApiError(401, "Войдите в панель")
        self._sessions[token] = now + self._session_seconds()

    @staticmethod
    def _is_local(request: web.Request) -> bool:
        """Соединение с этого же компьютера (или через SSH-туннель)."""
        if request.transport is None:
            raise ApiError(400, "Соединение закрыто")
        return request.transport.get_extra_info("sockname")[0] == HOST

    def _session_seconds(self) -> float:
        return float(self._store.settings()["session_hours"]) * 3600

    def _open_session(self, request: web.Request) -> web.Response:
        now = time.monotonic()
        self._sessions = {t: exp for t, exp in self._sessions.items() if exp > now}
        token = secrets.token_urlsafe(32)
        self._sessions[token] = now + self._session_seconds()
        response = web.json_response({"ok": True})
        response.set_cookie(_COOKIE, token, httponly=True, samesite="Strict", path="/", secure=request.secure)
        return response

    def _check_blocked(self, peer: str) -> None:
        wait = self._auth_failures.get(peer, (0, 0.0))[1] - time.monotonic()
        if wait > 0:
            raise ApiError(429, f"Слишком много попыток. Повторите через {int(wait) + 1} сек")

    def _note_failure(self, peer: str) -> None:
        """После 5 ошибок с одного адреса — растущая пауза."""
        count = self._auth_failures.get(peer, (0, 0.0))[0] + 1
        pause = min(30 * 2 ** (count - 5), 900) if count >= 5 else 0
        self._auth_failures[peer] = (count, time.monotonic() + pause)
        log.warning("Неверный пароль или код панели с %s, попытка %d", peer, count)

    async def _verify_password(self, request: web.Request, password: str) -> bytes:
        peer = request.remote or ""
        async with self._auth_lock:
            self._check_blocked(peer)
            kek = await asyncio.to_thread(derive_key, password, self._store.salt)
            try:
                self._store.unlock(kek)
            except WrongPassword:
                self._note_failure(peer)
                raise ApiError(403, "Неверный пароль") from None
            self._auth_failures.pop(peer, None)
            return kek

    # ── вход ──────────────────────────────────────────────────────────────────

    async def _static(self, request: web.Request) -> web.Response:
        name, mime = _STATIC[request.path]
        body = files(__package__).joinpath("static", name).read_bytes()
        return web.Response(body=body, content_type=mime, charset="utf-8")

    async def _ping(self, request: web.Request) -> web.Response:
        token = request.cookies.get(_COOKIE, "")
        return web.json_response({
            "app": APP_ID, "version": __version__,
            "initialized": self._store.initialized,
            "authorized": self._sessions.get(token, 0) > time.monotonic() and not self._store.locked,
            "windows": winapi.IS_WINDOWS,
            "code_required": not self._store.initialized and not self._is_local(request),
        })

    async def _setup(self, request: web.Request) -> web.Response:
        body = await _json(request)
        password = _new_password(body.get("password"))
        async with self._auth_lock:
            if self._store.initialized:
                raise ApiError(409, "Панель уже настроена")
            if not self._is_local(request):
                peer = request.remote or ""
                self._check_blocked(peer)
                code = str(body.get("code") or "").strip().lower()
                if not secrets.compare_digest(code.encode(), self.setup_code.encode()):
                    self._note_failure(peer)
                    raise ApiError(403, "Неверный код установки")
            salt = os.urandom(16)
            kek = await asyncio.to_thread(derive_key, password, salt)
            self._store.initialize(kek, salt)
        if body.get("autostart"):
            self._store.set_auto_unlock(True)
            if winapi.IS_WINDOWS:
                winapi.set_autostart(True)
        self._manager.start()
        return self._open_session(request)

    async def _login(self, request: web.Request) -> web.Response:
        if not self._store.initialized:
            raise ApiError(409, "Сначала задайте мастер-пароль")
        await self._verify_password(request, _text(await _json(request), "password"))
        self._manager.start()
        return self._open_session(request)

    async def _logout(self, request: web.Request) -> web.Response:
        self._sessions.pop(request.cookies.get(_COOKIE, ""), None)
        response = web.json_response({"ok": True})
        response.del_cookie(_COOKIE)
        return response

    # ── данные ────────────────────────────────────────────────────────────────

    async def _schema(self, _: web.Request) -> web.Response:
        return web.json_response(schema.describe())

    async def _state(self, _: web.Request) -> web.Response:
        midnight = time.mktime((*time.localtime()[:3], 0, 0, 0, 0, 0, -1))
        return web.json_response({
            "version": __version__,
            "now": time.time(),
            "accounts": [
                {**schema.public_view(a), "runtime": self._manager.snapshot(a["id"])}
                for a in self._manager.accounts()
            ],
            "stats": self._store.deal_stats(midnight),
        })

    async def _get_logs(self, request: web.Request) -> web.Response:
        q = request.query
        items, last_id = self._logs.query(
            after=_int(q.get("after"), 0), account_id=q.get("account", ""), market=q.get("market", ""),
            level=q.get("level", ""), search=q.get("search", ""), limit=500,
        )
        return web.json_response({"items": items, "last_id": last_id})

    async def _get_deals(self, request: web.Request) -> web.Response:
        q = request.query
        items, total = self._store.deals(
            account_id=q.get("account", ""), market=q.get("market", ""), status=q.get("status", ""),
            search=q.get("search", "").strip(), limit=min(max(_int(q.get("limit"), 50), 1), 200),
            offset=max(_int(q.get("offset"), 0), 0),
        )
        return web.json_response({"items": items, "total": total})

    # ── аккаунты ──────────────────────────────────────────────────────────────

    def _account(self, request: web.Request) -> dict:
        account = self._manager.get(request.match_info["id"])
        if not account:
            raise ApiError(404, "Аккаунт не найден")
        return account

    def _save(self, current: dict | None, patch: dict) -> dict:
        account = schema.apply_patch(current, patch)
        for other in self._manager.accounts():
            if other["id"] != account["id"] and other["steam_id"] == account["steam_id"]:
                raise ValidationError({"steam_id": f"Этот аккаунт Steam уже добавлен: {other['name']}"})
        self._manager.save(account)
        return account

    async def _create(self, request: web.Request) -> web.Response:
        account = self._save(None, await _json(request))
        log.info("Добавлен аккаунт «%s»", account["name"])
        return web.json_response(schema.public_view(account), status=201)

    async def _update(self, request: web.Request) -> web.Response:
        patch = await _json(request)
        return web.json_response(schema.public_view(self._save(self._account(request), patch)))

    async def _delete(self, request: web.Request) -> web.Response:
        account = self._account(request)
        await self._manager.delete(account["id"])
        log.info("Удалён аккаунт «%s»", account["name"])
        return web.json_response({"ok": True})

    async def _restart(self, request: web.Request) -> web.Response:
        account = self._account(request)
        market = request.match_info.get("market")
        if market is not None and market not in MARKETS:
            raise ApiError(404, "Площадка не найдена")
        self._manager.restart(account["id"], market)
        return web.json_response({"ok": True})

    async def _pause_all(self, request: web.Request) -> web.Response:
        paused = (await _json(request)).get("paused")
        if not isinstance(paused, bool):
            raise ApiError(400, "Неверный запрос")
        for account in self._manager.accounts():
            if account["paused"] != paused:
                self._manager.save({**account, "paused": paused})
        log.info("Все аккаунты остановлены" if paused else "Все аккаунты запущены")
        return web.json_response({"ok": True})

    # ── настройки ─────────────────────────────────────────────────────────────

    async def _get_settings(self, _: web.Request) -> web.Response:
        return web.json_response({
            **self._store.settings(),
            "autostart": winapi.autostart_enabled(),
            "auto_unlock": self._store.auto_unlock,
            "windows": winapi.IS_WINDOWS,
            "lan_supported": LAN_SUPPORTED,
            "lan_urls": self.lan.urls if self.lan else [],
            "lan_fingerprint": self.lan.fingerprint if self.lan else "",
            "data_dir": str(data_dir()),
            "version": __version__,
        })

    async def _put_settings(self, request: web.Request) -> web.Response:
        body = await _json(request)
        values, errors = {}, {}
        for key, lo, hi, title in (("port", 1024, 65535, "Порт"), ("session_hours", 1, 720, "Время сеанса")):
            if key in body:
                v = body[key]
                if not isinstance(v, int) or isinstance(v, bool) or not lo <= v <= hi:
                    errors[key] = f"{title}: целое число от {lo} до {hi}"
                values[key] = v
        if "log_level" in body:
            if body["log_level"] not in ("DEBUG", "INFO", "WARNING", "ERROR"):
                errors["log_level"] = "Неизвестный уровень журнала"
            values["log_level"] = body["log_level"]
        if errors:
            raise ValidationError(errors)
        try:
            if isinstance(body.get("auto_unlock"), bool) and body["auto_unlock"] != self._store.auto_unlock:
                self._store.set_auto_unlock(body["auto_unlock"])
            if isinstance(body.get("autostart"), bool) and body["autostart"] != winapi.autostart_enabled():
                winapi.set_autostart(body["autostart"])
        except OSError as exc:
            raise ApiError(400, exc.strerror or str(exc)) from exc
        if isinstance(body.get("lan"), bool) and LAN_SUPPORTED:
            values["lan"] = body["lan"]
        self._store.save_settings(values)
        if "lan" in values and self.lan:
            # После ответа: выключение может закрыть и это соединение.
            asyncio.get_running_loop().call_later(0.3, self._apply_lan, values["lan"])
        if "log_level" in values:
            set_level(values["log_level"])
        return await self._get_settings(request)

    def _apply_lan(self, enabled: bool) -> None:
        task = asyncio.ensure_future(self.lan.set_enabled(enabled))
        self._lan_task = task  # ссылка, чтобы задачу не собрал сборщик мусора
        task.add_done_callback(
            lambda t: t.exception() and log.error("Доступ из локальной сети: %s", t.exception()))

    async def _password(self, request: web.Request) -> web.Response:
        body = await _json(request)
        new = _new_password(body.get("new"))
        old_kek = await self._verify_password(request, _text(body, "current"))
        salt = os.urandom(16)
        self._store.change_password(old_kek, await asyncio.to_thread(derive_key, new, salt), salt)
        self._sessions.clear()
        log.info("Мастер-пароль изменён")
        return self._open_session(request)

    async def _backup(self, _: web.Request) -> web.Response:
        name = time.strftime("combain-backup-%Y-%m-%d.db")
        return web.Response(body=self._store.backup(), content_type="application/octet-stream",
                            headers={"Content-Disposition": f'attachment; filename="{name}"'})

    async def _shutdown(self, _: web.Request) -> web.Response:
        self._request_stop()
        return web.json_response({"ok": True})

    async def _shutdown_token(self, request: web.Request) -> web.Response:
        if not self._is_local(request) or not secrets.compare_digest(_text(await _json(request), "token").encode(), self.stop_token.encode()):
            raise ApiError(403, "Запрос отклонён")
        self._request_stop()
        return web.json_response({"ok": True})


async def _json(request: web.Request) -> dict:
    if request.content_type != "application/json":
        raise ApiError(415, "Ожидается JSON")
    try:
        body = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise ApiError(400, "Неверный запрос") from None
    if not isinstance(body, dict):
        raise ApiError(400, "Неверный запрос")
    return body


def _text(body: dict, key: str) -> str:
    value = body.get(key)
    if not isinstance(value, str) or len(value) > 1000:
        raise ApiError(400, "Неверный запрос")
    return value


def _new_password(value: object) -> str:
    if not isinstance(value, str) or not MIN_PASSWORD <= len(value) <= 1000:
        raise ApiError(422, f"Мастер-пароль: не короче {MIN_PASSWORD} символов",
                       {"password": f"Не короче {MIN_PASSWORD} символов"})
    return value


def _int(value: str | None, default: int) -> int:
    try:
        return int(value or default)
    except ValueError:
        return default
