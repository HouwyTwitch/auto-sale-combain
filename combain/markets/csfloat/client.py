"""
CSFloat REST API client.

Handles all communication with the CSFloat API:
 - Fetching user info / actionable trade count  (lightweight poll)
 - Fetching pending / queued sell trades (slim listing, like the extension)
 - Fetching a single full trade (trade URL / token for sending the offer)
 - Bulk-accepting trades
 - Reporting Steam trade / offer state back to CSFloat (``steam-status``,
   ``cancel-ping``, ``rollback``, blocked users, extension status) — the same
   requests the CSFloat browser extension (5.19.2) sends from its background
   trade-tracking alarm.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

import aiohttp

from ...health import Health
from ...net import describe_error

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Endpoint constants
# ---------------------------------------------------------------------------
_BASE = "https://csfloat.com/api/v1"

URL_ME                   = f"{_BASE}/me"
URL_NOTIFICATIONS_TIMELINE = f"{_BASE}/me/notifications/timeline"
URL_NOTIFICATIONS        = f"{_BASE}/me/notifications"  # legacy, replaced by /timeline
URL_TRADES               = f"{_BASE}/me/trades"
URL_TRADES_SLIM          = f"{_BASE}/me/trades/slim"
URL_TRADE                = f"{_BASE}/trades/{{trade_id}}"
URL_ACCEPT_BULK          = f"{_BASE}/trades/bulk/accept"
URL_STEAM_STATUS_OFFER   = f"{_BASE}/trades/steam-status/offer"
URL_STEAM_STATUS_NEW_OFFER = f"{_BASE}/trades/steam-status/new-offer"
URL_STEAM_STATUS_HISTORY = f"{_BASE}/trades/steam-status/trade-history"
URL_TRADE_CANCEL_PING    = f"{_BASE}/trades/{{trade_id}}/cancel-ping"
URL_TRADE_ROLLBACK       = f"{_BASE}/trades/{{trade_id}}/rollback"
URL_STEAM_STATUS_BLOCKED = f"{_BASE}/trades/steam-status/blocked-users"
URL_EXTENSION_STATUS     = f"{_BASE}/me/extension/status"

# Steam TradeOfferState enum values
TRADE_STATE_ACTIVE = 2
TRADE_STATE_ACCEPTED = 3
TRADE_STATE_NEEDS_CONFIRMATION = 9

# ``type`` field of steam-status reports: data came from the Steam Web API
# (as opposed to 2 = scraped from HTML).
STATUS_SOURCE_API = 1

# ``origin`` of rollback reports (RollbackOrigin.EXTENSION in the extension).
# The bot reads Steam through the Web API like the extension does.
ROLLBACK_ORIGIN_EXTENSION = 1

# Statuses on the slim endpoint that mean "not available for this auth method"
# — fall back to the full /me/trades listing instead.
_SLIM_UNAVAILABLE = frozenset({401, 403, 404, 405})


def _explain(status: int, body: str) -> str:
    reasons = {
        401: "API-ключ не принят, проверьте его в настройках аккаунта",
        403: "доступ запрещён, проверьте API-ключ и прокси",
        429: "слишком много запросов",
    }
    return f"CSFloat: HTTP {status}, {reasons.get(status) or body[:200]}"


class CSFloatAPIError(Exception):
    """Raised on non-2xx responses from CSFloat."""

    def __init__(self, status: int, body: str) -> None:
        super().__init__(_explain(status, body))
        self.status = status
        self.body = body


# Failures the best-effort report / annotate calls swallow (returning False):
# an HTTP error from CSFloat, or a network error that outlived the retries.
_REPORT_ERRORS = (CSFloatAPIError, aiohttp.ClientError, asyncio.TimeoutError)


class CSFloatClient:
    """
    Thin async wrapper around the CSFloat REST API.

    Args:
        api_key:        CSFloat API key (from your profile → Developer tab).
        session:        An *already-created* aiohttp.ClientSession to reuse.
        health:         Receives the outcome of every request for the panel.
        retry_max:      Maximum number of retry attempts for transient errors.
        retry_delay:    Base delay (seconds) between retries (doubles each time).
        timeout:        Per-request time limit (seconds).  A response that
                        stalls mid-body is abandoned after ``timeout / 2``
                        seconds without data instead of aiohttp's 5-minute
                        default.
    """

    def __init__(
        self,
        api_key: str,
        session: aiohttp.ClientSession,
        health: Health,
        retry_max: int = 6,
        retry_delay: float = 2.0,
        timeout: float = 60.0,
    ) -> None:
        self._key = api_key
        self._session = session
        self._retry_max = retry_max
        self._retry_delay = retry_delay
        self._health = health
        self._timeout = aiohttp.ClientTimeout(total=timeout, sock_read=timeout / 2)
        self._slim_available = True
        # Notification endpoints still to try, newest first; one that answers
        # 404/405 is dropped for the rest of the run.
        self._notif_urls = [URL_NOTIFICATIONS_TIMELINE, URL_NOTIFICATIONS]

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _headers(self) -> dict[str, str]:
        return {"Authorization": self._key}

    async def _request(self, method: str, url: str, **kwargs: Any) -> Any:
        """Execute a request and record whether CSFloat is answering."""
        try:
            result = await self._send(method, url, **kwargs)
        except CSFloatAPIError as exc:
            # 4xx on a single trade is a business error, not an outage.
            if exc.status in (401, 403, 429) or exc.status >= 500:
                self._health.fail("CSFloat API", exc)
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            self._health.fail("CSFloat API", describe_error(exc))
            raise
        self._health.ok("CSFloat API")
        return result

    async def _send(
        self,
        method: str,
        url: str,
        *,
        json: Any = None,
        params: dict | None = None,
        label: str = "",
    ) -> Any:
        """Execute an HTTP request with exponential-backoff retry."""
        delay = self._retry_delay
        error_attempts = 0
        rate_limit_attempts = 0
        max_rate_limit = 10  # separate budget so 429s don't eat error retries
        while True:
            try:
                async with self._session.request(
                    method,
                    url,
                    headers=self._headers(),
                    json=json,
                    params=params,
                    timeout=self._timeout,
                ) as resp:
                    text = await resp.text()
                    if resp.status == 429:
                        rate_limit_attempts += 1
                        if rate_limit_attempts > max_rate_limit:
                            raise CSFloatAPIError(resp.status, text)
                        retry_after = _retry_after(resp.headers.get("Retry-After"), delay)
                        log.warning(
                            "CSFloat ограничил запросы (%d из %d), жду %.0f сек",
                            rate_limit_attempts, max_rate_limit, retry_after,
                        )
                        await asyncio.sleep(retry_after)
                        continue
                    if not resp.ok:
                        raise CSFloatAPIError(resp.status, text)
                    if resp.content_type == "application/json":
                        return await resp.json(content_type=None)
                    return text

            except CSFloatAPIError:
                raise  # propagate immediately — caller decides
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                error_attempts += 1
                if error_attempts > self._retry_max:
                    log.error("%s: нет ответа после %d попыток: %s", label or url, error_attempts, describe_error(exc))
                    raise
                log.warning(
                    "%s: сбой (%d из %d): %s. Повтор через %.0f сек",
                    label or url,
                    error_attempts,
                    self._retry_max,
                    describe_error(exc),
                    delay,
                )
                await asyncio.sleep(delay)
                delay = min(delay * 2, 60.0)

    # ------------------------------------------------------------------
    # Public API methods
    # ------------------------------------------------------------------

    async def get_me(self) -> dict:
        """Return current user profile (includes ``actionable_trades`` count)."""
        return await self._request("GET", URL_ME, label="get_me")

    async def get_notifications(self) -> list[dict]:
        """
        Fetch the latest notifications, newest first.

        CSFloat does not expose a WebSocket / SSE stream publicly, so we poll
        this lightweight endpoint every few seconds as a push-notification proxy.
        It typically reflects new trades faster than polling ``/me/trades``.

        Uses ``/me/notifications/timeline`` (what csfloat.com calls since late
        Nov 2026; returns ``{"data": [...], "cursor", "latest_notification_id"}``
        with ``notification_id`` per item), falling back to the legacy
        ``/me/notifications`` if the timeline route doesn't exist.  Each item
        gets an ``id`` key (copied from ``notification_id``) for the poller.

        Raises CSFloatAPIError when no notification endpoint is available or
        the request is rejected; the caller relies on the ``/me`` heartbeat then.
        """
        while self._notif_urls:
            url = self._notif_urls[0]
            try:
                if url == URL_NOTIFICATIONS:
                    data = await self._request("GET", url, params={"limit": "50"}, label="get_notifications")
                else:
                    data = await self._request("GET", url, label="get_notifications")
            except CSFloatAPIError as exc:
                if exc.status in (404, 405) and len(self._notif_urls) > 1:
                    log.warning(
                        "Адрес уведомлений %s недоступен (HTTP %d), пробую %s",
                        url, exc.status, self._notif_urls[1],
                    )
                    self._notif_urls.pop(0)
                    continue
                raise
            items = data if isinstance(data, list) else (data or {}).get("data") or []
            out = []
            for n in items:
                if isinstance(n, dict):
                    n = dict(n)
                    n.setdefault("id", n.get("notification_id"))
                    out.append(n)
            return out
        raise CSFloatAPIError(404, "no notifications endpoint available")

    async def get_sell_trades(
        self,
        my_steam_id: int,
        states: str = "queued,pending",
        limit: int = 1000,
    ) -> list[dict]:
        """
        Return pending/queued sell trades for *my_steam_id*.

        Uses ``/me/trades/slim`` — the lightweight listing the CSFloat
        extension polls.  The full ``/me/trades`` listing now regularly stalls
        and gets cut off mid-response.  Slim trades carry no ``trade_url`` /
        ``trade_token``; fetch those with :meth:`get_trade` when needed.
        Falls back to the full listing if the slim endpoint is unavailable.

        Filters out trades with ``wait_for_cancel_ping=true`` (buyer-initiated
        cancellations) which must not be acted upon.
        """
        trades = await self._list_trades(states, limit, role="seller", label="get_sell_trades")
        return [t for t in trades if _is_actionable_sale(t, my_steam_id)]

    async def get_pending_trades(self, limit: int = 5000) -> list[dict]:
        """
        Return *all* pending trades (as buyer or seller), unfiltered.

        This is the listing the CSFloat mobile app feeds into its background
        trade-state sync (``/me/trades/slim?state=pending&limit=5000``).
        """
        return await self._list_trades("pending", limit, role=None, label="get_pending_trades")

    async def _list_trades(
        self,
        states: str,
        limit: int,
        *,
        role: str | None,
        label: str,
    ) -> list[dict]:
        """List trades via the slim endpoint, falling back to the full listing."""
        data = None
        if self._slim_available:
            try:
                data = await self._request(
                    "GET",
                    URL_TRADES_SLIM,
                    params={"state": states, "limit": str(limit), "page": "0"},
                    label=label,
                )
            except CSFloatAPIError as exc:
                if exc.status not in _SLIM_UNAVAILABLE:
                    raise
                log.warning(
                    "Краткий список сделок недоступен (HTTP %d), использую полный",
                    exc.status,
                )
                self._slim_available = False

        if data is None:
            params = {
                "state": states,
                "limit": str(limit),
                "exclude_wait_for_settlement": "false",
                "page": "0",
            }
            if role:
                params["role"] = role
            data = await self._request("GET", URL_TRADES, params=params, label=label)

        return data.get("trades", []) if isinstance(data, dict) else []

    async def get_trade(self, trade_id: str | int) -> dict:
        """Return the full trade record (incl. ``trade_url`` / ``trade_token``)."""
        return await self._request(
            "GET",
            URL_TRADE.format(trade_id=trade_id),
            label=f"get_trade({trade_id})",
        )

    async def bulk_accept(self, trade_ids: list[str]) -> list[dict] | None:
        """
        Accept multiple trades in a single API call.

        Returns the accepted trades as echoed back by CSFloat (full records,
        ``{"data": [...]}``) — possibly empty if the response carries none —
        or None if the server reports failure.
        """
        if not trade_ids:
            return []
        try:
            data = await self._request(
                "POST",
                URL_ACCEPT_BULK,
                json={"trade_ids": trade_ids},
                label="bulk_accept",
            )
        except CSFloatAPIError as exc:
            log.error("Не удалось принять сделки: %s", exc)
            return None
        accepted = data.get("data") if isinstance(data, dict) else None
        return [t for t in accepted if isinstance(t, dict)] if isinstance(accepted, list) else []

    async def annotate_offer(
        self,
        offer_id: str,
        given_asset_ids: list[int | str],
        buyer_steam_id64: int | None = None,
        received_asset_ids: list[int | str] | None = None,
    ) -> bool:
        """
        Link a Steam trade offer to CSFloat's internal trade records.

        Equivalent to the extension's ``AnnotateOffer``
        (POST /api/v1/trades/steam-status/new-offer), which it sends for offers
        created outside of CSFloat's site (i.e. sent by this bot).
        """
        payload: dict[str, Any] = {
            "offer_id": str(offer_id),
            "given_asset_ids": [str(a) for a in given_asset_ids],
            "received_asset_ids": [str(a) for a in received_asset_ids or ()],
        }
        if buyer_steam_id64:
            payload["other_steam_id64"] = str(buyer_steam_id64)
        try:
            await self._request(
                "POST",
                URL_STEAM_STATUS_NEW_OFFER,
                json=payload,
                label=f"annotate_offer({offer_id})",
            )
            return True
        except _REPORT_ERRORS as exc:
            log.warning("Привязка обмена %s не удалась: %s", offer_id, exc)
            return False

    async def ping_offer_status(
        self,
        offer_id: str,
        given_asset_ids: list[int | str],
        buyer_steam_id64: int,
        time_created: int | None = None,
        state: int = TRADE_STATE_ACTIVE,
    ) -> bool:
        """
        Report the current status of a sent Steam trade offer to CSFloat
        (POST /api/v1/trades/steam-status/offer).

        *state* defaults to 2 (Active: confirmed, awaiting the buyer); pass 9
        (NeedsConfirmation) when mobile confirmation hasn't gone through.
        """
        now = int(time.time())
        offer = {
            "offer_id": str(offer_id),
            "state": state,
            "given_asset_ids": [str(a) for a in given_asset_ids],
            "received_asset_ids": [],
            "time_created": time_created or now,
            "time_updated": now,
            "other_steam_id64": str(buyer_steam_id64),
        }
        return await self.report_offer_states([offer], label=f"ping_offer_status({offer_id})")

    async def report_offer_states(self, offers: list[dict], *, label: str = "report_offer_states") -> bool:
        """
        POST /trades/steam-status/offer with Steam offer states.

        Each offer uses the extension's ``OfferStatus`` shape: ``offer_id``,
        ``state``, ``given_asset_ids``, ``received_asset_ids``,
        ``time_created``, ``time_updated``, ``other_steam_id64``.
        """
        if not offers:
            return True
        payload = {"sent_offers": offers, "type": STATUS_SOURCE_API}
        try:
            await self._request("POST", URL_STEAM_STATUS_OFFER, json=payload, label=label)
            return True
        except _REPORT_ERRORS as exc:
            log.warning("%s: ошибка отчёта: %s", label, exc)
            return False

    async def report_trade_history(self, history: list[dict]) -> bool:
        """
        POST /trades/steam-status/trade-history with Steam trade-history entries.

        This is how the extension / mobile app tell CSFloat that a sale's
        Steam trade actually went through (or failed / was rolled back), which
        is what CSFloat verifies the sale against.
        """
        if not history:
            return True
        payload = {"history": history, "type": STATUS_SOURCE_API}
        try:
            await self._request(
                "POST",
                URL_STEAM_STATUS_HISTORY,
                json=payload,
                label="report_trade_history",
            )
            return True
        except _REPORT_ERRORS as exc:
            log.warning("Отчёт об истории обменов не отправлен: %s", exc)
            return False

    async def cancel_ping(self, trade_id: str | int, steam_id: str | None = None) -> bool:
        """
        POST /trades/{id}/cancel-ping — confirm that no live Steam offer exists
        for a trade the counter-party asked to cancel (``wait_for_cancel_ping``).

        *steam_id* is the account the Steam data was read from (the extension
        sends the SteamID of its Web API token).
        """
        try:
            await self._request(
                "POST",
                URL_TRADE_CANCEL_PING.format(trade_id=trade_id),
                json={"steam_id": str(steam_id)} if steam_id else {},
                label=f"cancel_ping({trade_id})",
            )
            return True
        except _REPORT_ERRORS as exc:
            log.warning("Сделка %s: подтверждение отмены не отправлено: %s", trade_id, exc)
            return False

    async def report_rollback(self, trade_id: str | int, rollback_trade_id: str | None) -> bool:
        """
        POST /trades/{id}/rollback — report that the Steam trade for a CSFloat
        trade was reversed under Steam's trade protection.
        """
        payload: dict[str, Any] = {"origin": ROLLBACK_ORIGIN_EXTENSION}
        if rollback_trade_id:
            payload["rollback_trade_id"] = str(rollback_trade_id)
        try:
            await self._request(
                "POST",
                URL_TRADE_ROLLBACK.format(trade_id=trade_id),
                json=payload,
                label=f"report_rollback({trade_id})",
            )
            return True
        except _REPORT_ERRORS as exc:
            log.warning("Сделка %s: отчёт об откате не отправлен: %s", trade_id, exc)
            return False

    async def report_blocked_users(self, blocked_steam_ids: list[str]) -> bool:
        """
        POST /trades/steam-status/blocked-users — counter-parties of pending
        trades that are on our Steam block list (they can't receive offers).
        """
        if not blocked_steam_ids:
            return True
        try:
            await self._request(
                "POST",
                URL_STEAM_STATUS_BLOCKED,
                json={"blocked_steam_ids": [str(i) for i in blocked_steam_ids]},
                label="report_blocked_users",
            )
            return True
        except _REPORT_ERRORS as exc:
            log.warning("Отчёт о заблокированных не отправлен: %s", exc)
            return False

    async def ping_extension_status(
        self,
        *,
        version: str,
        access_token_steam_id: str = "",
        history_error: str = "",
        trade_offer_error: str = "",
    ) -> bool:
        """
        POST /me/extension/status — the trade-tracking health report the
        extension sends after every run: Steam access, which account the Web
        API token belongs to, and the last history / offer fetch errors.
        """
        payload = {
            "steam_community_permission": True,
            "steam_powered_permission": True,
            "version": version,
            "access_token_steam_id": access_token_steam_id or "",
            "history_error": history_error or "",
            "trade_offer_error": trade_offer_error or "",
        }
        try:
            await self._request("POST", URL_EXTENSION_STATUS, json=payload, label="ping_extension_status")
            return True
        except _REPORT_ERRORS as exc:
            log.warning("Статус синхронизации не отправлен: %s", exc)
            return False


# ---------------------------------------------------------------------------
# Utility
# ---------------------------------------------------------------------------

def _retry_after(value: str | None, default: float) -> float:
    try:
        return min(max(float(value), 1.0), 300.0) if value else default
    except ValueError:  # HTTP-date form
        return default


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).lower() in ("yes", "true", "t", "1", "y")


def _is_actionable_sale(trade: dict, my_steam_id: int) -> bool:
    """True for our own sale that is not waiting on a buyer cancel ping."""
    return (
        int(trade.get("seller_id", 0)) == my_steam_id
        and not _truthy(trade.get("wait_for_cancel_ping"))
    )


def offer_already_sent(trade: dict) -> bool:
    """
    True if CSFloat already tracks a live Steam offer for *trade*
    (``steam_offer.state`` is Active or Accepted), so no new offer is needed.
    """
    offer = trade.get("steam_offer") or {}
    return bool(offer.get("id")) and offer.get("state") in (
        TRADE_STATE_ACTIVE,
        TRADE_STATE_ACCEPTED,
    )
