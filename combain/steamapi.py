"""
Минимальный клиент Steam: вход, Steam Guard, обмены, Web API.

Собственная реализация без сторонних Steam-библиотек: через этот код проходят
пароль и секреты аутентификатора, поэтому он держится небольшим и проверяемым.
Протокол соответствует веб-клиенту Steam; последовательность запросов сверена
с aiosteampy (MIT, © Dmytro Tkachenko) и node-steam-session (MIT).
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import json
import secrets
import struct
import time
from email.utils import parsedate_to_datetime
from http.cookies import SimpleCookie
from typing import Any, NamedTuple

import aiohttp
from cryptography.hazmat.primitives.asymmetric.padding import PKCS1v15
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicNumbers
from yarl import URL

COMMUNITY = URL("https://steamcommunity.com/")
STORE = URL("https://store.steampowered.com/")
HELP = URL("https://help.steampowered.com/")
LOGIN = URL("https://login.steampowered.com/")
API = URL("https://api.steampowered.com/")

STEAMID64_BASE = 76561197960265728
_CODE_ALPHABET = "23456789BCDFGHJKMNPQRTVWXY"
_REFERER = {"Referer": str(COMMUNITY)}
_AJAX_HEADERS = {
    "Accept": "application/json, text/plain, */*",
    "Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "cors", "Sec-Fetch-Dest": "empty",
}
_COOKIE_DOMAINS = ("steamcommunity.com", "steampowered.com", "steam.tv")

ERESULT_OK = 1
ERESULT_FAIL = 2
_ERESULTS = {
    2: "общая ошибка", 5: "неверный логин или пароль", 8: "неверный запрос", 11: "неверное состояние",
    15: "доступ запрещён", 16: "Steam не ответил вовремя", 20: "сервис недоступен", 26: "данные устарели",
    25: "превышен лимит", 50: "вход с другого устройства", 63: "нужен код из почты",
    65: "неверный код Steam Guard", 84: "слишком много попыток, Steam временно ограничил входы",
    85: "нужен код Steam Guard", 87: "вход временно ограничен Steam", 88: "код Steam Guard не принят, проверьте shared_secret",
}


class SteamError(Exception):
    """Steam отклонил запрос."""


class LoginError(SteamError):
    """Вход не выполнен."""


class SessionExpired(SteamError):
    """Нужен повторный вход."""


def explain(code: int) -> str:
    return _ERESULTS.get(code, f"код Steam {code}")


# ── Steam Guard ───────────────────────────────────────────────────────────────

def two_factor_code(shared_secret: str, timestamp: float) -> str:
    digest = hmac.new(base64.b64decode(shared_secret), struct.pack(">Q", int(timestamp) // 30), hashlib.sha1).digest()
    offset = digest[19] & 0xF
    value = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    code = ""
    for _ in range(5):
        value, i = divmod(value, len(_CODE_ALPHABET))
        code += _CODE_ALPHABET[i]
    return code


def confirmation_key(identity_secret: str, tag: str, timestamp: int) -> str:
    message = struct.pack(">Q", timestamp) + tag.encode("ascii")
    return base64.b64encode(hmac.new(base64.b64decode(identity_secret), message, hashlib.sha1).digest()).decode()


def device_id(steam_id: int) -> str:
    h = hashlib.sha1(str(steam_id).encode()).hexdigest()
    return f"android:{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:32]}"


# ── protobuf: только то, что нужно двум запросам входа ────────────────────────

def _varint(n: int) -> bytes:
    out = bytearray()
    while n > 0x7F:
        out.append(n & 0x7F | 0x80)
        n >>= 7
    out.append(n)
    return bytes(out)


def pb_encode(fields: list[tuple[int, int | str | bytes]]) -> bytes:
    out = b""
    for number, value in fields:
        if isinstance(value, int):
            out += _varint(number << 3) + _varint(value)
        else:
            raw = value.encode() if isinstance(value, str) else value
            out += _varint(number << 3 | 2) + _varint(len(raw)) + raw
    return out


def pb_decode(data: bytes) -> dict[int, int | bytes]:
    """Поля верхнего уровня; для повторяющихся остаётся последнее значение."""
    pos = 0

    def varint() -> int:
        nonlocal pos
        shift = result = 0
        while True:
            byte = data[pos]
            pos += 1
            result |= (byte & 0x7F) << shift
            if not byte & 0x80:
                return result
            shift += 7

    out: dict[int, int | bytes] = {}
    try:
        while pos < len(data):
            key = varint()
            wire = key & 7
            if wire == 0:
                out[key >> 3] = varint()
                continue
            if wire not in (1, 2, 5):
                raise ValueError(wire)
            size = varint() if wire == 2 else 8 if wire == 1 else 4
            if pos + size > len(data):
                raise IndexError
            out[key >> 3] = data[pos:pos + size]
            pos += size
    except (IndexError, ValueError):
        raise SteamError("Steam прислал нераспознанный ответ") from None
    return out


# ── токены и cookie ───────────────────────────────────────────────────────────

def decode_jwt(token: str) -> dict:
    """Содержимое токена (подпись проверяет сам Steam)."""
    try:
        payload = token.split(".")[1]
        return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (IndexError, ValueError, binascii.Error):
        return {}


def get_cookie(session: aiohttp.ClientSession, url: URL, name: str) -> str:
    morsel = session.cookie_jar.filter_cookies(url).get(name)
    return morsel.value if morsel else ""


def set_cookie(session: aiohttp.ClientSession, url: URL, name: str, value: str) -> None:
    jar = SimpleCookie()
    jar[name] = value
    jar[name]["path"] = "/"
    jar[name]["domain"] = url.host
    jar[name]["secure"] = True
    session.cookie_jar.update_cookies(jar, url)


def dump_cookies(session: aiohttp.ClientSession) -> list[dict]:
    """Cookie доменов Steam. Cookie площадок сюда не попадают."""
    return [
        {"name": c.key, "value": c.value, "domain": c["domain"], "path": c["path"] or "/",
         "expires": c["expires"], "secure": bool(c["secure"])}
        for c in session.cookie_jar
        if c["domain"].lstrip(".").endswith(_COOKIE_DOMAINS)
    ]


def restore_cookies(session: aiohttp.ClientSession, cookies: list[dict]) -> None:
    for c in cookies:
        jar = SimpleCookie()
        jar[c["name"]] = c["value"]
        morsel = jar[c["name"]]
        morsel["domain"], morsel["path"] = c["domain"], c["path"]
        if c["expires"]:
            morsel["expires"] = c["expires"]
        if c["secure"]:
            morsel["secure"] = True
        session.cookie_jar.update_cookies(jar, URL(f"https://{c['domain'].lstrip('.')}/"))


class Confirmation(NamedTuple):
    id: str
    nonce: str
    creator_id: int  # для обмена — номер обмена


def _eresult(response: aiohttp.ClientResponse) -> int:
    try:
        return int(response.headers.get("X-Eresult", ERESULT_OK))
    except ValueError:
        return ERESULT_FAIL


# ── клиент ────────────────────────────────────────────────────────────────────

class SteamClient:
    """Сессия должна быть создана с ``raise_for_status=True``."""

    def __init__(
        self, *, steam_id: int, username: str, password: str, shared_secret: str,
        identity_secret: str, session: aiohttp.ClientSession, user_agent: str,
    ) -> None:
        self.steam_id = steam_id
        self.session = session
        self.time_offset = 0.0  # поправка к часам компьютера, сек
        self._username = username
        self._password = password
        self._shared_secret = shared_secret
        self._identity_secret = identity_secret
        self._user_agent = user_agent
        session.headers["User-Agent"] = user_agent
        self._set_locale()

    def _set_locale(self) -> None:
        for url in (COMMUNITY, STORE, HELP):
            set_cookie(self.session, url, "Steam_Language", "english")
            set_cookie(self.session, url, "timezoneOffset", "0,0")

    def now(self) -> float:
        return time.time() + self.time_offset

    # ── сессия ────────────────────────────────────────────────────────────────

    @property
    def access_token(self) -> str:
        value = get_cookie(self.session, COMMUNITY, "steamLoginSecure")
        return value.replace("%7C", "|").rpartition("||")[2]

    @property
    def access_token_data(self) -> dict:
        return decode_jwt(self.access_token)

    def token_alive(self, reserve: float = 0) -> bool:
        return self.access_token_data.get("exp", 0) > self.now() + reserve

    def refresh_token_alive(self) -> bool:
        value = get_cookie(self.session, LOGIN, "steamRefresh_steam")
        return decode_jwt(value.replace("%7C", "|").rpartition("||")[2]).get("exp", 0) > self.now()

    @property
    def session_id(self) -> str:
        return get_cookie(self.session, COMMUNITY, "sessionid")

    def forget(self) -> None:
        self.session.cookie_jar.clear(lambda c: c["domain"].lstrip(".").endswith(_COOKIE_DOMAINS))
        self._set_locale()

    async def sync_clock(self) -> float:
        """Сверить часы по заголовку Date; вернуть расхождение в секундах."""
        started = time.time()
        async with self.session.get(COMMUNITY / "about", allow_redirects=False) as r:
            date = r.headers.get("Date")
        if date:
            offset = parsedate_to_datetime(date).timestamp() - (started + time.time()) / 2
            self.time_offset = 0.0 if abs(offset) < 3 else offset
        return self.time_offset

    async def is_alive(self) -> bool:
        async with self.session.get(COMMUNITY) as r:
            text = await r.text()
        return f'g_steamID = "{self.steam_id}"' in text or self._username.lower() in text.lower()

    async def refresh(self) -> None:
        """Получить новый токен доступа по токену обновления."""
        async with self.session.get(LOGIN / "jwt/refresh" % {"redir": str(COMMUNITY)}):
            pass

    async def login(self) -> None:
        self.forget()
        async with self.session.get(COMMUNITY):
            pass  # Steam выдаёт sessionid

        begin = await self._begin_auth(*await self._rsa_encrypt())
        client_id, request_id, steam_id = begin.get(1), begin.get(2), begin.get(5)
        if not client_id or not request_id:
            raise LoginError("Steam не начал вход, проверьте логин и пароль")
        if steam_id and self._as_uint64(steam_id) != self.steam_id:
            raise LoginError(f"логин принадлежит другому аккаунту (SteamID64 {self._as_uint64(steam_id)})")

        async with self.session.post(
            API / "IAuthenticationService/UpdateAuthSessionWithSteamGuardCode/v1", headers=_REFERER,
            data={"client_id": str(client_id), "steamid": str(self.steam_id), "code_type": "3",
                  "code": two_factor_code(self._shared_secret, self.now())},
        ) as r:
            if (code := _eresult(r)) not in (ERESULT_OK, 29):  # 29 — код уже принят
                raise LoginError(explain(code))

        poll = await self._auth_call("PollAuthSessionStatus", pb_encode([(1, client_id), (2, request_id)]))
        refresh_token = poll.get(3)
        if not isinstance(refresh_token, bytes):
            raise LoginError("Steam не подтвердил вход, проверьте shared_secret")
        await self._finalize(refresh_token.decode())
        if not self.access_token:
            raise LoginError("Steam не выдал сессию")

    @staticmethod
    def _as_uint64(value: int | bytes) -> int:
        return value if isinstance(value, int) else int.from_bytes(value, "little")

    async def _rsa_encrypt(self) -> tuple[str, int]:
        async with self.session.get(
            API / "IAuthenticationService/GetPasswordRSAPublicKey/v1", params={"account_name": self._username},
        ) as r:
            key = (await r.json()).get("response") or {}
        if "publickey_mod" not in key:
            raise LoginError("Steam не выдал ключ для входа")
        public = RSAPublicNumbers(int(key["publickey_exp"], 16), int(key["publickey_mod"], 16)).public_key()
        encrypted = public.encrypt(self._password.encode("utf-8"), PKCS1v15())
        return base64.b64encode(encrypted).decode(), int(key["timestamp"])

    async def _begin_auth(self, encrypted_password: str, timestamp: int) -> dict[int, int | bytes]:
        return await self._auth_call("BeginAuthSessionViaCredentials", encode_begin_auth(
            self._username, encrypted_password, timestamp, self._user_agent))

    async def _auth_call(self, method: str, message: bytes) -> dict[int, int | bytes]:
        async with self.session.post(
            API / f"IAuthenticationService/{method}/v1", headers=_REFERER,
            data={"input_protobuf_encoded": base64.b64encode(message).decode()},
        ) as r:
            body = await r.read()
            if (code := _eresult(r)) != ERESULT_OK:
                raise LoginError(explain(code))
        return pb_decode(body)

    async def _finalize(self, refresh_token: str) -> None:
        async with self.session.post(
            LOGIN / "jwt/finalizelogin",
            data={"nonce": refresh_token, "sessionid": self.session_id,
                  "redir": str(COMMUNITY / "login/home/?goto=")},
            headers={**_AJAX_HEADERS, **_REFERER, "Origin": "https://steamcommunity.com"},
        ) as r:
            data = await r.json(content_type=None)
        if not data or data.get("error") or not data.get("transfer_info"):
            raise LoginError("Steam не завершил вход")

        # У каждого домена Steam свой токен; обязателен только steamcommunity.com.
        async def transfer(item: dict) -> None:
            url = URL(item["url"])
            if url.scheme != "https" or not (url.host or "").endswith(_COOKIE_DOMAINS):
                return
            async with self.session.post(url, data={**item["params"], "steamID": data["steamID"]}):
                pass
            origin = url.origin()
            if not get_cookie(self.session, origin, "sessionid"):
                set_cookie(self.session, origin, "sessionid", secrets.token_hex(12))

        await asyncio.gather(*(transfer(i) for i in data["transfer_info"]), return_exceptions=True)

    # ── подтверждения ─────────────────────────────────────────────────────────

    async def _mobileconf(self, op: str, tag: str, extra: dict[str, str] | None = None) -> dict:
        ts = int(self.now())
        params = {
            "p": device_id(self.steam_id), "a": str(self.steam_id), "t": str(ts), "m": "android", "tag": tag,
            "k": confirmation_key(self._identity_secret, tag, ts), **(extra or {}),
        }
        async with self.session.get(COMMUNITY / "mobileconf" / op, params=params) as r:
            data = await r.json(content_type=None)
        if not data or data.get("needauth"):
            raise SessionExpired("Сессия Steam истекла")
        if not data.get("success"):
            raise SteamError(data.get("message") or "Steam отклонил подтверждение, проверьте identity_secret")
        return data

    async def confirmations(self) -> list[Confirmation]:
        data = await self._mobileconf("getlist", "getlist")
        return [Confirmation(str(c["id"]), str(c["nonce"]), int(c["creator_id"])) for c in data.get("conf") or []]

    async def allow(self, conf: Confirmation) -> None:
        await self._mobileconf("ajaxop", "allow", {"op": "allow", "cid": conf.id, "ck": conf.nonce})

    # ── инвентарь и обмены ────────────────────────────────────────────────────

    async def inventory_page(self, app_id: int, context_id: int, last: str | None) -> tuple[set[int], str | None]:
        """Номера предметов на странице инвентаря и указатель на следующую."""
        base = COMMUNITY / f"inventory/{self.steam_id}"
        params = {"l": "english", "count": "2000", **({"start_assetid": last} if last else {})}
        async with self.session.get(
            base / f"{app_id}/{context_id}", params=params, headers={"Referer": f"{base}/"},
        ) as r:
            data = await r.json(content_type=None)
        if not data or data.get("success") != ERESULT_OK:
            raise SteamError("Steam не отдал инвентарь")
        return ({int(a["assetid"]) for a in data.get("assets") or []},
                str(data["last_assetid"]) if data.get("last_assetid") else None)

    async def send_offer(self, partner: int, assets: list[dict], token: str, message: str) -> str:
        """
        Отправить обмен, в котором мы только отдаём предметы. Вернуть его номер.

        *assets*: ``[{"appid": 730, "contextid": "2", "amount": 1, "assetid": "…"}]``
        """
        side = {"assets": [], "currency": [], "ready": False}
        async with self.session.post(
            COMMUNITY / "tradeoffer/new/send", raise_for_status=False,
            headers={"Referer": str(COMMUNITY / "tradeoffer/new/" % {
                "partner": str(partner - STEAMID64_BASE), "token": token})},
            data={
                "sessionid": self.session_id, "serverid": "1", "partner": str(partner),
                "tradeoffermessage": message, "captcha": "",
                "json_tradeoffer": json.dumps({
                    "newversion": True, "version": len(assets) + 1, "me": {**side, "assets": assets}, "them": side}),
                "trade_offer_create_params": json.dumps({"trade_offer_access_token": token}),
            },
        ) as r:
            if r.status == 401:
                raise SessionExpired("Сессия Steam истекла")
            try:
                data = await r.json(content_type=None) or {}
            except ValueError:
                data = {}
        if data.get("tradeofferid"):
            return str(data["tradeofferid"])
        raise SteamError(f"Steam не создал обмен: {str(data.get('strError') or f'HTTP {r.status}')[:300]}")

    async def cancel_offer(self, offer_id: int) -> None:
        async with self.session.post(
            COMMUNITY / f"tradeoffer/{offer_id}/cancel", data={"sessionid": self.session_id}, headers=_REFERER,
        ) as r:
            data = await r.json(content_type=None) or {}
        if str(data.get("tradeofferid")) != str(offer_id):
            raise SteamError("Steam не отменил обмен")

    # ── Web API ───────────────────────────────────────────────────────────────

    async def web_api(self, method: str, params: dict[str, Any]) -> dict:
        """GET-запрос к api.steampowered.com; *method* — например ``IEconService/GetTradeOffers``."""
        async with self.session.get(
            API / f"{method}/v1", params={**params, "access_token": self.access_token}, raise_for_status=False,
        ) as r:
            if r.status == 401 or (r.status == 403 and not self.token_alive()):
                raise SessionExpired("Токен Steam истёк")
            if r.status == 403:
                raise SteamError("Steam Web API: доступ запрещён")
            r.raise_for_status()
            code = _eresult(r)
            data = await r.json(content_type=None)
        response = (data or {}).get("response")
        # Steam иногда отвечает «ошибка» вместе с корректными данными.
        if code != ERESULT_OK and not (code == ERESULT_FAIL and response):
            raise SteamError(f"Steam Web API: {explain(code)}")
        if not isinstance(response, dict):
            raise SteamError("Steam Web API: пустой ответ")
        return response


def encode_begin_auth(username: str, encrypted_password: str, timestamp: int, device_name: str) -> bytes:
    """CAuthentication_BeginAuthSessionViaCredentials_Request."""
    return pb_encode([
        (2, username), (3, encrypted_password), (4, timestamp),
        (5, 1),            # remember_login
        (7, 1),            # persistence: постоянная сессия
        (8, "Community"),  # website_id
        (9, pb_encode([(1, device_name), (2, 2)])),  # устройство: веб-браузер
        (11, 8),
    ])
