"""Запуск без окна консоли (используется start.bat и автозапуском)."""

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)
# У pythonw.exe нет консоли: вывод библиотек некуда писать.
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w", encoding="utf-8")

from combain.app import main  # noqa: E402

raise SystemExit(main())
