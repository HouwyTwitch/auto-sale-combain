"""
Журнал: привязка записей к аккаунту и площадке, вырезание секретов,
буфер последних записей для панели и ротация файлов.
"""

from __future__ import annotations

import logging
import logging.handlers
import re
from collections import deque
from contextvars import ContextVar
from pathlib import Path
from typing import NamedTuple


class Scope(NamedTuple):
    account_id: str = ""
    account_name: str = ""
    market: str = ""


# Наследуется дочерними задачами asyncio и asyncio.to_thread.
scope: ContextVar[Scope] = ContextVar("scope", default=Scope())

_PATTERNS = [
    (re.compile(r"eyJ[\w-]{8,}\.[\w-]+\.[\w-]+"), "***"),
    (re.compile(r"((?:access_token|refresh_token|key|token|nonce|steamLoginSecure|sessionid|csgo_ses|session)"
                r"[\"']?\s*[=:]\s*[\"']?)[^&\s'\",;}]{6,}", re.I), r"\1***"),
    (re.compile(r"([?&](?:k|ck|cid|p|ticket)=)[^&\s'\"]+"), r"\1***"),
    (re.compile(r"(\w+://[^:/@\s]+:)[^@/\s]+@"), r"\1***@"),
]


class Redactor:
    """Заменяет известные секреты и похожие на токены строки на ``***``."""

    def __init__(self) -> None:
        self._secrets: list[str] = []

    def set_secrets(self, values: set[str]) -> None:
        # Длинные — первыми, чтобы не оставлять хвосты вложенных значений.
        self._secrets = sorted((v for v in values if len(v) >= 5), key=len, reverse=True)

    def __call__(self, text: object) -> str:
        text = str(text)
        for secret in self._secrets:
            if secret in text:
                text = text.replace(secret, "***")
        for pattern, repl in _PATTERNS:
            text = pattern.sub(repl, text)
        return text


redact = Redactor()


class _RedactingFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        s = scope.get()
        record.where = " / ".join(p for p in (s.account_name, s.market) if p) or "система"
        return redact(super().format(record))


class LogBuffer(logging.Handler):
    """Последние записи для страницы «Журнал»."""

    def __init__(self, capacity: int = 5000) -> None:
        super().__init__()
        self._items: deque[dict] = deque(maxlen=capacity)
        self._next_id = 1

    def emit(self, record: logging.LogRecord) -> None:
        try:
            s = scope.get()
            msg = record.getMessage()
            if record.exc_info and record.exc_info[1] and str(record.exc_info[1]) not in msg:
                msg += f" ({type(record.exc_info[1]).__name__}: {record.exc_info[1]})"
            self._items.append({
                "id": self._next_id, "ts": record.created, "level": record.levelname,
                "account_id": s.account_id, "account": s.account_name, "market": s.market,
                "text": redact(msg)[:2000],
            })
            self._next_id += 1
        except Exception:
            self.handleError(record)

    def query(
        self, *, after: int = 0, account_id: str = "", market: str = "",
        level: str = "", search: str = "", limit: int = 500,
    ) -> tuple[list[dict], int]:
        min_level = logging.getLevelNamesMapping().get(level, 0)
        search = search.casefold()
        out: list[dict] = []
        for item in reversed(self._items):
            if item["id"] <= after or len(out) >= limit:
                break
            if account_id and item["account_id"] != account_id:
                continue
            if market and item["market"] != market:
                continue
            if min_level and logging.getLevelNamesMapping()[item["level"]] < min_level:
                continue
            if search and search not in item["text"].casefold():
                continue
            out.append(item)
        out.reverse()
        return out, self._next_id - 1


def setup(log_dir: Path, level: str) -> LogBuffer:
    log_dir.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    root.setLevel(logging.WARNING)
    buffer = LogBuffer()
    # Ротация: 5 МБ × 6 файлов.
    file = logging.handlers.RotatingFileHandler(
        log_dir / "combain.log", maxBytes=5 * 1024 * 1024, backupCount=5, encoding="utf-8"
    )
    file.setFormatter(_RedactingFormatter("%(asctime)s  %(levelname)-7s  [%(where)s]  %(message)s"))
    root.handlers = [buffer, file]
    set_level(level)
    return buffer


def set_level(level: str) -> None:
    logging.getLogger("combain").setLevel(level)
