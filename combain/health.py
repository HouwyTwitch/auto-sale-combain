"""Состояние отдельных проверок сервиса: что работает, а что нет."""

from __future__ import annotations

import time

from .logs import redact


class Health:
    def __init__(self) -> None:
        self._checks: dict[str, dict] = {}

    def ok(self, name: str) -> None:
        c = self._checks.setdefault(name, {"name": name, "fails": 0, "last_ok": None, "error": None})
        c.update(fails=0, last_ok=time.time(), error=None)

    def fail(self, name: str, error: object) -> None:
        c = self._checks.setdefault(name, {"name": name, "fails": 0, "last_ok": None, "error": None})
        c["fails"] += 1
        c["error"] = redact(error)[:300]

    @property
    def failing(self) -> bool:
        """Единичный сбой сети не считаем проблемой."""
        return any(c["fails"] >= 2 for c in self._checks.values())

    def snapshot(self) -> list[dict]:
        return [dict(c) for c in self._checks.values()]
