"""
Описание всех настраиваемых полей.

По этой схеме панель строит формы, а сервер проверяет значения.
Секреты наружу не отдаются: вместо значения возвращается признак «задано».
"""

from __future__ import annotations

import base64
import binascii
import re
import uuid
from dataclasses import asdict, dataclass
from typing import Any
from urllib.parse import urlsplit

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36"
)


class ValidationError(ValueError):
    def __init__(self, errors: dict[str, str]) -> None:
        super().__init__("; ".join(errors.values()))
        self.errors = errors


@dataclass(frozen=True)
class Field:
    key: str
    label: str
    type: str = "text"  # text | secret | base64 | steamid | proxy | number | bool | select
    default: Any = ""
    required: bool = False
    hint: str = ""
    min: float | None = None
    max: float | None = None
    unit: str = ""
    options: tuple[tuple[str, str], ...] = ()
    advanced: bool = False

    @property
    def secret(self) -> bool:
        return self.type in ("secret", "base64")


ACCOUNT_FIELDS = (
    Field("name", "Название", required=True, hint="Как аккаунт называется в панели"),
    Field("steam_id", "SteamID64", "steamid", required=True, hint="17 цифр, начинается с 7656"),
    Field("login", "Логин Steam", required=True),
    Field("password", "Пароль Steam", "secret", required=True),
    Field("shared_secret", "shared_secret", "base64", required=True, hint="Из .maFile, для кодов входа"),
    Field("identity_secret", "identity_secret", "base64", required=True, hint="Из .maFile, для подтверждения обменов"),
    Field("proxy", "Прокси", "proxy", hint="http://user:pass@host:port или socks5://user:pass@host:port"),
    Field("steam_use_proxy", "Использовать прокси и для Steam", "bool", True,
          hint="Если выключить, через прокси идут только запросы к площадкам"),
    Field("user_agent", "User-Agent", default=DEFAULT_UA, advanced=True),
)

_PROXY = Field("proxy", "Отдельный прокси", "proxy", hint="Пусто: используется прокси аккаунта", advanced=True)
_NOTIF = Field("notif_interval", "Проверка новых продаж", "number", 15, min=5, max=3600, unit="сек", advanced=True)
_HEARTBEAT = Field("heartbeat_interval", "Контрольная проверка", "number", 60, min=15, max=3600, unit="сек",
                   hint="Подстраховка на случай пропущенного уведомления", advanced=True)
_POST_RUN = Field("post_run_delay", "Повторная проверка после продажи", "number", 5, min=1, max=300,
                  unit="сек", advanced=True)

MARKETS: dict[str, dict[str, Any]] = {
    "csfloat": {
        "title": "CSFloat",
        "summary": "Принимает продажи, отправляет и подтверждает обмены, сообщает CSFloat их состояние",
        "fields": (
            Field("api_key", "API-ключ CSFloat", "secret", required=True, hint="csfloat.com → Profile → Developer"),
            _PROXY, _NOTIF, _HEARTBEAT, _POST_RUN,
            Field("trade_state_interval", "Синхронизация обменов со Steam", "number", 180, min=0, max=3600,
                  unit="сек", hint="0: выключить. Без неё CSFloat не узнает, что обмен завершён", advanced=True),
            Field("report_extension_status", "Отправлять статус расширения", "bool", True, advanced=True),
        ),
    },
    "csmoney": {
        "title": "CS.Money",
        "summary": "Входит через Steam, создаёт обмены по купленным предметам и подтверждает их",
        "fields": (
            _PROXY,
            Field("poll_interval", "Проверка новых продаж", "number", 10, min=5, max=3600, unit="сек", advanced=True),
            Field("offers_interval", "Проверка активных сделок", "number", 30, min=15, max=3600, unit="сек",
                  advanced=True),
        ),
    },
    "buff": {
        "title": "Buff.market",
        "summary": "Входит через Steam, передаёт заказы на отправку и подтверждает обмены",
        "fields": (
            Field("game", "Игра", "select", "csgo", options=(
                ("csgo", "CS2"), ("dota2", "Dota 2"), ("tf2", "Team Fortress 2"), ("rust", "Rust"))),
            _PROXY, _NOTIF, _HEARTBEAT, _POST_RUN,
        ),
    },
}

_BLANK_MARKET = {"enabled": False}


def describe() -> dict:
    """Схема для интерфейса."""
    return {
        "account": [asdict(f) for f in ACCOUNT_FIELDS],
        "markets": [
            {"id": mid, "title": m["title"], "summary": m["summary"], "fields": [asdict(f) for f in m["fields"]]}
            for mid, m in MARKETS.items()
        ],
    }


def mask_proxy(url: str) -> str:
    return re.sub(r"(//[^:/@]+:)[^@/]+@", r"\1***@", url or "")


def _clean(field: Field, value: Any) -> Any:
    """Проверить и привести одно значение. Бросает ValueError с текстом для пользователя."""
    if field.type == "bool":
        if not isinstance(value, bool):
            raise ValueError("Ожидается да/нет")
        return value
    if field.type == "number":
        try:
            num = float(value)
        except (TypeError, ValueError):
            raise ValueError("Введите число") from None
        lo, hi = field.min or 0, field.max or 1e9
        if not lo <= num <= hi:
            raise ValueError(f"Допустимо от {lo:g} до {hi:g}")
        return int(num) if num.is_integer() else num
    if not isinstance(value, str):
        raise ValueError("Ожидается текст")
    if field.type != "secret":
        value = value.strip()
    if len(value) > 2000 or any(ord(c) < 32 for c in value):
        raise ValueError("Недопустимое значение")
    if not value:
        return field.default if not field.required else ""
    if field.type == "steamid" and not re.fullmatch(r"7656119\d{10}", value):
        raise ValueError("SteamID64 состоит из 17 цифр и начинается с 7656119")
    if field.type == "base64":
        try:
            if len(base64.b64decode(value, validate=True)) < 16:
                raise ValueError
        except (binascii.Error, ValueError):
            raise ValueError("Неверный формат, скопируйте значение из .maFile целиком") from None
    if field.type == "proxy":
        try:
            parts = urlsplit(value)
            valid = parts.scheme in ("http", "socks5") and parts.hostname and parts.port
        except ValueError:
            valid = False
        if not valid:
            raise ValueError("Формат: http://user:pass@host:port или socks5://user:pass@host:port")
    if field.type == "select" and value not in dict(field.options):
        raise ValueError("Выберите значение из списка")
    return value


def _merge(fields: tuple[Field, ...], current: dict, patch: dict, prefix: str, errors: dict, check_required: bool) -> dict:
    out = {}
    for f in fields:
        value = current.get(f.key, f.default)
        if f.key in patch and patch[f.key] is not None:
            raw = patch[f.key]
            # Панель вернула прокси с замаскированным паролем, значит, его не меняли.
            if not (f.type == "proxy" and value and raw == mask_proxy(value)):
                try:
                    value = _clean(f, raw)
                except ValueError as exc:
                    errors[prefix + f.key] = f"{f.label}: {exc}"
                    continue
        if f.required and check_required and not value:
            errors[prefix + f.key] = f"{f.label}: Заполните поле"
        out[f.key] = value
    return out


def apply_patch(current: dict | None, patch: dict) -> dict:
    """Новая версия аккаунта с изменениями из *patch*; ValidationError при ошибках."""
    if not isinstance(patch, dict):
        raise ValidationError({"": "Неверный запрос"})
    base = current or {"id": uuid.uuid4().hex, "paused": False, "markets": {}}
    errors: dict[str, str] = {}
    result = {
        "id": base["id"],
        "paused": bool(patch.get("paused", base["paused"])),
        **_merge(ACCOUNT_FIELDS, base, patch, "", errors, True),
        "markets": {},
    }
    market_patches = patch.get("markets") or {}
    for mid, market in MARKETS.items():
        cur = base["markets"].get(mid, _BLANK_MARKET)
        p = market_patches.get(mid) or {}
        enabled = bool(p.get("enabled", cur["enabled"]))
        result["markets"][mid] = {
            "enabled": enabled,
            **_merge(market["fields"], cur, p, f"markets.{mid}.", errors, enabled),
        }
    if errors:
        raise ValidationError(errors)
    return result


def _public_fields(fields: tuple[Field, ...], values: dict) -> dict:
    out = {}
    for f in fields:
        v = values.get(f.key, f.default)
        out[f.key] = bool(v) if f.secret else mask_proxy(v) if f.type == "proxy" else v
    return out


def public_view(account: dict) -> dict:
    """Аккаунт для панели: без секретов."""
    return {
        "id": account["id"],
        "paused": account["paused"],
        **_public_fields(ACCOUNT_FIELDS, account),
        "markets": {
            mid: {"enabled": account["markets"][mid]["enabled"], **_public_fields(m["fields"], account["markets"][mid])}
            for mid, m in MARKETS.items()
        },
    }


def secrets_of(account: dict) -> set[str]:
    """Все секретные значения аккаунта — для вырезания из журнала."""
    out = {account.get(f.key, "") for f in ACCOUNT_FIELDS if f.secret}
    proxies = [account.get("proxy", "")]
    for mid, m in MARKETS.items():
        values = account["markets"][mid]
        out |= {values.get(f.key, "") for f in m["fields"] if f.secret}
        proxies.append(values.get("proxy", ""))
    out |= {urlsplit(p).password or "" for p in proxies if p}
    return {s for s in out if s}
