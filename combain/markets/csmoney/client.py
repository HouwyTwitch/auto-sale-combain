import asyncio
from typing import Optional

from curl_cffi.requests import Response, Session

from ...health import Health
from ...net import curl_proxy
from . import const as config


class SessionExpiredError(Exception):
    """Raised when CS.Money returns 401/403, indicating the session has expired."""


class RateLimitedError(Exception):
    """Raised when CS.Money returns error code 9999 or HTTP 429 (rate limited)."""


class CsMoneyError(Exception):
    """Any other unsuccessful CS.Money response."""


def _build_headers(extra: Optional[dict] = None) -> dict:
    headers = {
        "accept": "*/*",
        "accept-language": "en-US,en;q=0.9",
        "content-language": "en",
        "content-type": "application/json",
        "user-agent": config.USER_AGENT,
        "x-client-app": "CS.Money extension",
        "x-clent-version": config.EXTENSION_VERSION,
    }
    if extra:
        headers.update(extra)
    return headers


def _ext_headers(extra: Optional[dict] = None) -> dict:
    """Headers for requests that come from the extension origin."""
    return _build_headers(
        {"origin": f"chrome-extension://{config.EXTENSION_ID}", **(extra or {})}
    )


def _is_unauthorized(resp: Response) -> bool:
    """Part of the API answers HTTP 400 with error code 6 instead of 401."""
    if resp.status_code != 400:
        return False
    try:
        return any(e.get("code") == 6 for e in resp.json().get("errors") or [])
    except (ValueError, AttributeError):
        return False


class CsMoneyClient:
    def __init__(self, cookies: dict, health: Health, proxy: str = ""):
        # Отпечаток TLS и заголовки как у Chrome: иначе запросы отсеивает Cloudflare.
        self._http = Session(impersonate=config.IMPERSONATE, proxies=curl_proxy(proxy), timeout=45)
        self._base = config.BASE_URL
        self._cookies = cookies
        self._health = health

    def close(self) -> None:
        self._http.close()

    def update_cookies(self, cookies: dict) -> None:
        self._cookies = cookies

    async def _call(self, method: str, url: str, headers: dict, **kwargs) -> Response:
        try:
            resp = await asyncio.to_thread(
                self._http.request, method, url, headers=headers, cookies=self._cookies, **kwargs)
            if resp.status_code in (401, 403) or _is_unauthorized(resp):
                raise SessionExpiredError(f"CS.Money: сессия отклонена (HTTP {resp.status_code})")
            if resp.status_code == 429:
                raise RateLimitedError("CS.Money: слишком много запросов")
            if resp.status_code >= 400:
                # Тело ответа помогает понять отказ по конкретной сделке.
                raise CsMoneyError(f"CS.Money: HTTP {resp.status_code} {(resp.content or b"")[:200].decode("utf-8", "replace")}")
        except Exception as exc:
            self._health.fail("CS.Money API", exc)
            raise
        self._health.ok("CS.Money API")
        return resp

    async def _get(self, url: str, headers: dict):
        return await self._call("GET", url, headers)

    async def _post(self, url: str, headers: dict, **kwargs):
        return await self._call("POST", url, headers, **kwargs)

    async def _patch(self, url: str, headers: dict, **kwargs):
        return await self._call("PATCH", url, headers, **kwargs)

    async def _delete(self, url: str, headers: dict, **kwargs):
        return await self._call("DELETE", url, headers, **kwargs)

    # ── notification endpoints ────────────────────────────────────────────────

    async def get_notifications(self, updated_from: int) -> dict:
        url = (
            f"{self._base}/1.0/market/notifications"
            f"?updatedFrom={updated_from}&limit={config.NOTIFICATIONS_LIMIT}"
        )
        resp = await self._get(url, _build_headers({"x-client-app": "web"}))
        return resp.json()

    async def mark_notifications_viewed(self, notification_ids: list[str]) -> None:
        url = f"{self._base}/1.0/market/notifications/mark-viewed"
        await self._post(
            url,
            _build_headers(
                {
                    "content-type": "application/json;charset=UTF-8",
                    "origin": config.BASE_URL,
                    "x-client-app": "web",
                }
            ),
            json={"notificationsIds": notification_ids},
        )

    # ── active-offers endpoints ───────────────────────────────────────────────

    async def get_active_offers(self) -> dict:
        url = f"{self._base}/3.0/market/active-offers"
        resp = await self._get(url, _ext_headers({"content-type": "application/json"}))
        return resp.json()

    # ── trade-offer draft lifecycle ───────────────────────────────────────────

    async def initiate_trade_offer(self, active_offer_id: int) -> None:
        """
        POST /3.0/market/offers/tradeoffer
        Notify CS.Money that we are starting to create the trade offer.
        Success → HTTP 201 empty body.
        Rate-limited → body contains {"errors": [{"code": 9999}]}.
        """
        url = f"{self._base}/3.0/market/offers/tradeoffer"
        resp = await self._post(
            url,
            _ext_headers({"content-type": "application/json"}),
            json={"activeOfferId": active_offer_id},
        )
        if resp.content:
            body = resp.json()
            errors = body.get("errors", [])
            if any(e.get("code") == 9999 for e in errors):
                raise RateLimitedError(
                    "CS.Money временно ограничил создание обменов (код 9999)"
                )

    async def delete_trade_offer_draft(self, active_offer_id: int) -> None:
        """DELETE /3.0/market/offers/tradeoffer — cancel the draft on error."""
        url = f"{self._base}/3.0/market/offers/tradeoffer"
        await self._delete(
            url,
            _ext_headers({"content-type": "application/json"}),
            json={"activeOfferId": active_offer_id},
        )

    async def report_trade_offer(
        self,
        offer_id: int,
        trade_offer_id: str,
        session_id: str,
        session_data: str,
        correlation_id: str,
    ) -> None:
        """PATCH /4.0/market/offers/tradeoffer — report back the Steam trade-offer ID."""
        url = f"{self._base}/4.0/market/offers/tradeoffer"
        resp = await self._patch(
            url,
            _ext_headers({"content-type": "application/json"}),
            json={
                "offerId": offer_id,
                "tradeOfferId": trade_offer_id,
                "sessionId": session_id,
                "sessionData": session_data,
                "correlationId": correlation_id,
            },
        )
        body = resp.json() if resp.content else {}
        errors = body.get("errors", [])
        if errors:
            raise CsMoneyError(f"CS.Money не принял номер обмена: {errors}")

    # ── session / security-key endpoints ─────────────────────────────────────

    async def get_security_key(self) -> dict:
        url = f"{self._base}/1.0/market/secure/key"
        resp = await self._post(
            url,
            _ext_headers({"content-type": "application/json", "content-length": "0"}),
            data=b"",
        )
        return resp.json()

    async def send_session(
        self, session_id: str, session_data: str, correlation_id: str
    ) -> None:
        """POST /4.0/market/offers/session — used for historyOutdate re-sync."""
        url = f"{self._base}/4.0/market/offers/session"
        resp = await self._post(
            url,
            _ext_headers({"content-type": "application/json"}),
            json={
                "sessionId": session_id,
                "sessionData": session_data,
                "correlationId": correlation_id,
            },
        )
        body = resp.json() if resp.content else {}
        errors = body.get("errors", [])
        if errors:
            raise CsMoneyError(f"CS.Money не принял сессию Steam: {errors}")

    async def get_user_store(self) -> dict:
        url = f"{self._base}/1.0/market/user-store"
        resp = await self._get(url, _build_headers({"x-client-app": "web"}))
        return resp.json()
