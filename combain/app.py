"""Точка входа: единственный экземпляр, веб-сервер, корректная остановка."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import signal
import socket
import sys
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path

from aiohttp import web

from . import APP_ID, APP_NAME, __version__, logs, winapi
from .lan import LanAccess
from .paths import data_dir
from .runtime import Manager
from .store import Store
from .web import HOST, Panel

log = logging.getLogger(__name__)

# Локальные запросы не должны уходить в системный прокси.
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class InstanceLock:
    """Блокировка файла: ОС снимает её сама, даже если процесс упал."""

    def __init__(self, path: Path) -> None:
        self._file = open(path, "a+b")

    def acquire(self) -> bool:
        try:
            if sys.platform == "win32":
                import msvcrt

                self._file.seek(0)
                msvcrt.locking(self._file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            return False


def _instance() -> dict | None:
    """Адрес и токен запущенного экземпляра, если он отвечает."""
    try:
        info = json.loads((data_dir() / "instance.json").read_text("utf-8"))
        with _opener.open(f"http://{HOST}:{info['port']}/api/ping", timeout=3) as r:
            return info if json.load(r).get("app") == APP_ID else None
    except (OSError, ValueError, KeyError):
        return None


def _wait_instance(seconds: float) -> dict | None:
    deadline = time.monotonic() + seconds
    while True:
        if info := _instance():
            return info
        if time.monotonic() > deadline:
            return None
        time.sleep(0.3)


def _stop_running() -> int:
    """Остановить запущенный экземпляр (stop.bat, обновление)."""
    info = _instance()
    if info:
        req = urllib.request.Request(
            f"http://{HOST}:{info['port']}/api/shutdown-token",
            data=json.dumps({"token": info["token"]}).encode(),
            headers={"Content-Type": "application/json", "X-Combain": "1"},
        )
        try:
            _opener.open(req, timeout=5).close()
        except urllib.error.URLError:
            return 1
    # Ждём освобождения блокировки: файлы программы больше не используются.
    for _ in range(200):
        lock = InstanceLock(data_dir() / "combain.lock")
        if lock.acquire():
            return 0
        time.sleep(0.3)
    return 1


def _bind(port: int) -> socket.socket:
    """Занять порт; если он занят другой программой — ближайший свободный."""
    for candidate in [*range(port, min(port + 20, 65536)), 0]:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        if sys.platform == "win32":
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((HOST, candidate))
            return sock
        except OSError:
            sock.close()
    raise OSError("Нет свободного порта")


async def _serve(open_browser: bool) -> None:
    base = data_dir()
    store = Store(base / "combain.db")
    buffer = logs.setup(base / "logs", store.settings()["log_level"])
    log.info("%s %s", APP_NAME, __version__)

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # Windows
            signal.signal(sig, lambda *_: loop.call_soon_threadsafe(stop.set))

    manager = Manager(store)
    sock = _bind(store.settings()["port"])
    port = sock.getsockname()[1]
    panel = Panel(store, manager, buffer, port, stop.set)
    runner = web.AppRunner(panel.build(), access_log=None, shutdown_timeout=3)
    await runner.setup()
    await web.SockSite(runner, sock).start()

    panel.lan = LanAccess(runner, base, port)
    if store.settings()["lan"]:
        try:
            await panel.lan.set_enabled(True)
        except Exception as exc:
            log.error("Доступ из локальной сети не включён: %s", exc)

    instance = base / "instance.json"
    info = {"port": port, "token": panel.stop_token, "lan": panel.lan.urls, "fingerprint": panel.lan.fingerprint}
    if not store.initialized:
        info["setup_code"] = panel.setup_code
    instance.write_text(json.dumps(info), "utf-8")
    if sys.platform != "win32":
        os.chmod(instance, 0o600)
    log.info("Панель: http://%s:%d", HOST, port)

    try:
        winapi.refresh_autostart()
        if store.initialized:
            try:
                if store.try_auto_unlock():
                    manager.start()
                else:
                    log.info("Боты запустятся после входа в панель")
            except OSError as exc:
                log.warning("Автоматический запуск не удался (%s), войдите в панель", exc.strerror)
        if open_browser:
            webbrowser.open(f"http://{HOST}:{port}/")
        while not stop.is_set():
            # Таймаут нужен Windows: иначе Ctrl+C не прерывает ожидание.
            try:
                await asyncio.wait_for(stop.wait(), 1)
            except asyncio.TimeoutError:
                pass
        log.info("Останавливаю…")
    finally:
        await panel.lan.set_enabled(False)
        await manager.shutdown()
        await runner.cleanup()
        instance.unlink(missing_ok=True)
        store.close()
        log.info("Остановлено")


def main() -> int:
    parser = argparse.ArgumentParser(prog="combain", description=APP_NAME)
    parser.add_argument("--background", action="store_true", help="не открывать браузер")
    parser.add_argument("--stop", action="store_true", help="остановить запущенную программу")
    args = parser.parse_args()

    if args.stop:
        return _stop_running()

    lock = InstanceLock(data_dir() / "combain.lock")
    if not lock.acquire():
        info = _wait_instance(15)
        if not info:
            winapi.error_box("Программа уже запущена, но панель не отвечает. Остановите её и запустите снова.")
            return 1
        if not args.background:
            webbrowser.open(f"http://{HOST}:{info['port']}/")
        return 0

    try:
        asyncio.run(_serve(open_browser=not args.background))
        return 0
    except Exception as exc:
        log.exception("Аварийное завершение")
        winapi.error_box(f"Не удалось запустить {APP_NAME}:\n\n{exc}\n\nЖурнал: {data_dir() / 'logs'}")
        return 1
