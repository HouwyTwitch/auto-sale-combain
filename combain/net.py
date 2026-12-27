"""Общие сетевые утилиты: сессии aiohttp, прокси, описание ошибок."""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from typing import Any

import aiohttp
from aiohttp.abc import AbstractResolver
from yarl import URL

TIMEOUT = aiohttp.ClientTimeout(total=60, sock_connect=20, sock_read=30)


class ProxyError(OSError):
    """Прокси не отвечает или отклонил соединение."""


class _NoResolver(AbstractResolver):
    """Имена хостов разрешает сам прокси, чтобы не было утечки DNS."""

    async def resolve(self, host: str, port: int = 0, family: int = socket.AF_INET) -> list[dict]:
        return [{"hostname": host, "host": host, "port": port, "family": socket.AF_INET, "proto": 0, "flags": 0}]

    async def close(self) -> None:
        pass


_SOCKS_ERRORS = {
    1: "общая ошибка", 2: "соединение запрещено правилами", 3: "сеть недоступна", 4: "хост недоступен",
    5: "соединение отклонено", 6: "истекло время", 7: "команда не поддерживается", 8: "тип адреса не поддерживается",
}


async def socks5_connect(proxy: URL, host: str, port: int) -> socket.socket:
    """Открыть соединение через SOCKS5 (RFC 1928, вход по паролю — RFC 1929)."""
    loop = asyncio.get_running_loop()
    try:
        infos = await loop.getaddrinfo(proxy.host, proxy.port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ProxyError(f"не найден адрес {proxy.host}") from exc

    last: OSError | None = None
    for family, kind, proto, _, address in infos:
        sock = socket.socket(family, kind, proto)
        sock.setblocking(False)
        try:
            await loop.sock_connect(sock, address)
            break
        except OSError as exc:
            sock.close()
            last = exc
        except BaseException:
            sock.close()
            raise
    else:
        raise ProxyError(f"нет соединения с {proxy.host}:{proxy.port}") from last

    async def read(n: int) -> bytes:
        data = b""
        while len(data) < n:
            chunk = await loop.sock_recv(sock, n - len(data))
            if not chunk:
                raise ProxyError("прокси закрыл соединение")
            data += chunk
        return data

    try:
        user, password = (proxy.user or "").encode(), (proxy.password or "").encode()
        await loop.sock_sendall(sock, b"\x05\x02\x00\x02" if user else b"\x05\x01\x00")
        version, method = await read(2)
        if version != 5:
            raise ProxyError("это не SOCKS5-прокси")
        if method == 2 and user:
            await loop.sock_sendall(
                sock, b"\x01" + bytes([len(user)]) + user + bytes([len(password)]) + password)
            if (await read(2))[1] != 0:
                raise ProxyError("неверный логин или пароль прокси")
        elif method != 0:
            raise ProxyError("прокси требует логин и пароль")

        try:
            ip = ipaddress.ip_address(host)
            target = (b"\x01" if ip.version == 4 else b"\x04") + ip.packed
        except ValueError:
            name = host.encode("idna")
            target = b"\x03" + bytes([len(name)]) + name
        await loop.sock_sendall(sock, b"\x05\x01\x00" + target + port.to_bytes(2, "big"))
        _, status, _, kind = await read(4)
        if status:
            raise ProxyError(_SOCKS_ERRORS.get(status, f"код {status}"))
        await read({1: 4, 4: 16}.get(kind) or (await read(1))[0])
        await read(2)
        return sock
    except BaseException:
        sock.close()
        raise


class Socks5Connector(aiohttp.TCPConnector):
    """
    Соединения aiohttp через SOCKS5.

    Переопределяет внутренний метод aiohttp: версия библиотеки закреплена
    в requirements.lock, а поведение проверяют тесты.
    """

    def __init__(self, proxy: URL, **kwargs: Any) -> None:
        super().__init__(resolver=_NoResolver(), **kwargs)
        self._socks_proxy = proxy

    async def _wrap_create_connection(self, *args: Any, addr_infos, req, timeout,  # type: ignore[override]
                                      client_error=aiohttp.ClientConnectorError, **kwargs: Any):
        host, port = addr_infos[0][4][:2]
        try:
            async with asyncio.timeout(timeout.sock_connect):
                sock = await socks5_connect(self._socks_proxy, host, port)
                try:
                    return await self._loop.create_connection(*args, **kwargs, sock=sock)
                except BaseException:
                    sock.close()
                    raise
        except ProxyError as exc:
            raise aiohttp.ClientProxyConnectionError(req.connection_key, exc) from exc
        except TimeoutError as exc:
            raise aiohttp.ServerTimeoutError("Прокси не ответил вовремя") from exc
        except OSError as exc:
            raise client_error(req.connection_key, exc) from exc


def make_session(proxy: str = "", **kwargs: Any) -> aiohttp.ClientSession:
    """
    Сессия aiohttp, при необходимости через HTTP/SOCKS5-прокси.

    Если прокси недоступен, запрос завершается ошибкой: напрямую, в обход
    прокси, соединение никогда не устанавливается.
    """
    kwargs.setdefault("timeout", TIMEOUT)
    url = URL(proxy) if proxy else None
    if url and url.scheme == "socks5":
        return aiohttp.ClientSession(connector=Socks5Connector(url, limit_per_host=10), **kwargs)
    return aiohttp.ClientSession(connector=aiohttp.TCPConnector(limit_per_host=10), proxy=url, **kwargs)


def curl_proxy(proxy: str) -> dict[str, str] | None:
    """Прокси для curl_cffi: socks5h — имена хостов разрешает сам прокси."""
    if not proxy:
        return None
    if proxy.startswith("socks5://"):
        proxy = "socks5h://" + proxy.removeprefix("socks5://")
    return {"http": proxy, "https": proxy}


def describe_error(exc: BaseException) -> str:
    """Понятное пользователю описание ошибки в одну строку."""
    if isinstance(exc, aiohttp.ClientHttpProxyError):
        reason = "неверный логин или пароль" if exc.status == 407 else f"HTTP {exc.status}"
        return f"Прокси отклонил соединение: {reason}"
    if isinstance(exc, aiohttp.ClientProxyConnectionError):
        return f"Прокси не работает: {exc.os_error}"
    if isinstance(exc, aiohttp.ClientResponseError):
        host = exc.request_info.real_url.host if exc.request_info else ""
        reason = "слишком много запросов" if exc.status == 429 else exc.message
        return f"{host}: HTTP {exc.status} {reason}".strip()
    if isinstance(exc, TimeoutError):
        return "Сервер не ответил вовремя"
    if isinstance(exc, aiohttp.ClientConnectorDNSError):
        return f"Не удалось найти {exc.host}: проверьте интернет или DNS"
    if isinstance(exc, aiohttp.ClientConnectorCertificateError):
        return f"{exc.host}: недействительный сертификат, соединение прервано"
    if isinstance(exc, aiohttp.ClientConnectionError):
        return f"Нет соединения: {exc or type(exc).__name__}"
    return str(exc) or type(exc).__name__
