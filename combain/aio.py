"""Мелкие помощники asyncio."""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from typing import Any


async def run_together(*coros: Coroutine[Any, Any, None]) -> None:
    """Выполнять циклы бота вместе; первая ошибка останавливает все и пробрасывается как есть."""
    try:
        async with asyncio.TaskGroup() as tg:
            for coro in coros:
                tg.create_task(coro)
    except ExceptionGroup as group:
        exc: BaseException = group
        while isinstance(exc, ExceptionGroup):
            exc = exc.exceptions[0]
        raise exc from None
