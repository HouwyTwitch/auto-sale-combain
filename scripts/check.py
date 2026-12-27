"""Проверка установленной сборки: все модули загружаются, шифрование Windows работает."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from combain import app, winapi  # noqa: E402
from combain.markets.csmoney.client import CsMoneyClient  # noqa: E402
from combain.health import Health  # noqa: E402

CsMoneyClient({}, Health()).close()  # загружает нативную библиотеку curl
if winapi.IS_WINDOWS:
    if winapi.unprotect(winapi.protect(b"check")) != b"check":
        raise SystemExit("Windows DPAPI работает неправильно")
print("OK", app.__version__)
