"""Интеграция с Windows: DPAPI, автозапуск, окно с сообщением об ошибке."""

from __future__ import annotations

import sys
from pathlib import Path

from . import APP_NAME
from .paths import ROOT

IS_WINDOWS = sys.platform == "win32"
_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
_RUN_VALUE = "AutoSaleCombain"
_ENTROPY = b"auto-sale-combain/v1"


def _dpapi(func_name: str, data: bytes) -> bytes:
    import ctypes
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    def blob(raw: bytes) -> Blob:
        buf = ctypes.create_string_buffer(raw, len(raw))
        return Blob(len(raw), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))

    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    func = getattr(crypt32, func_name)
    func.argtypes = [
        ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.POINTER(Blob),
        ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob),
    ]
    func.restype = wintypes.BOOL
    src, entropy, out = blob(data), blob(_ENTROPY), Blob()
    # 0x1 = CRYPTPROTECT_UI_FORBIDDEN
    if not func(ctypes.byref(src), None, ctypes.byref(entropy), None, None, 0x1, ctypes.byref(out)):
        raise OSError(ctypes.get_last_error(), "Windows DPAPI: операция не выполнена")
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        kernel32.LocalFree(ctypes.cast(out.pbData, ctypes.c_void_p))


def protect(data: bytes) -> bytes:
    """Зашифровать данные ключом текущего пользователя Windows."""
    return _dpapi("CryptProtectData", data)


def unprotect(data: bytes) -> bytes:
    return _dpapi("CryptUnprotectData", data)


def _autostart_command() -> str:
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    return f'"{pythonw}" "{ROOT / "run.pyw"}" --background'


def autostart_enabled() -> bool:
    if not IS_WINDOWS:
        return False
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_KEY) as key:
            winreg.QueryValueEx(key, _RUN_VALUE)
        return True
    except FileNotFoundError:
        return False


def set_autostart(enabled: bool) -> None:
    if not IS_WINDOWS:
        raise OSError("Автозапуск доступен только в Windows")
    import winreg

    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, _RUN_KEY) as key:
        if enabled:
            winreg.SetValueEx(key, _RUN_VALUE, 0, winreg.REG_SZ, _autostart_command())
        else:
            try:
                winreg.DeleteValue(key, _RUN_VALUE)
            except FileNotFoundError:
                pass


def refresh_autostart() -> None:
    """Обновить путь в автозапуске, если папку с программой перенесли."""
    if autostart_enabled():
        set_autostart(True)


def error_box(text: str) -> None:
    if IS_WINDOWS:
        import ctypes

        ctypes.windll.user32.MessageBoxW(None, text, APP_NAME, 0x10)
    elif sys.stderr:
        print(text, file=sys.stderr)
