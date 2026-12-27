"""Расположение данных приложения."""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def data_dir() -> Path:
    """
    Каталог данных: ``%LOCALAPPDATA%\\AutoSaleCombain``.

    Он доступен только текущему пользователю Windows и не затрагивается при
    обновлении или переносе папки с программой.
    """
    if override := os.environ.get("COMBAIN_DATA_DIR"):
        path = Path(override)
    elif sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local"
        path = Path(base) / "AutoSaleCombain"
    else:
        path = Path.home() / ".auto-sale-combain"
    path.mkdir(parents=True, exist_ok=True)
    if sys.platform != "win32":
        path.chmod(0o700)
    return path
