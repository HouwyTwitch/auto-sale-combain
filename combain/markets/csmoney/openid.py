"""
CS.Money OpenID authentication via Steam.

Flow:
  1. GET the cs.money / auth.dota.trade login URL and follow the redirect
     chain until it lands on the Steam OpenID approval page.
  2. GET the Steam OpenID page with the Steam session:
       a. If Steam redirected off-domain it auto-approved — that URL IS the
          auth.dota.trade callback, use it directly.
       b. Otherwise extract the hidden form fields, read the nonce from the
          `sessionidSecureOpenIDNonce` cookie Steam set on this GET (Steam no
          longer embeds the nonce in the form body), and POST the form to
          /openid/login (multipart) → 302 to the auth.dota.trade callback.
  3. Follow the auth.dota.trade callback through cs.money/login?token → cs.money
     with the cs.money session, which sets the `csgo_ses` cookie.
"""

from curl_cffi import CurlMime
from curl_cffi.requests import Session

from ...net import curl_proxy
from .const import IMPERSONATE, USER_AGENT

_LOGIN_URL = (
    "https://auth.dota.trade/login"
    "?redirectUrl=https://cs.money/"
    "&callbackUrl=https://cs.money/login"
    "&redirectQuery="
)
_STEAM_OPENID_URL = "https://steamcommunity.com/openid/login"
# Hidden fields submitted back to Steam. The nonce is NOT in this list — Steam
# now delivers it via the `sessionidSecureOpenIDNonce` cookie instead of the form.
_OPENID_FIELDS = ["openidparams", "openid.mode", "action"]
# Maximum redirect hops to follow while resolving the Steam OpenID page.
_MAX_AUTH_HOPS = 5


def _make_steam_session(steam_login_secure: str, session_id: str, proxy: str) -> Session:
    session = Session(impersonate=IMPERSONATE, http_version=2, timeout=30, proxies=curl_proxy(proxy))
    session.headers.update({"user-agent": USER_AGENT})
    session.cookies.update(
        {
            "steamLoginSecure": steam_login_secure,
            "sessionid": session_id,
        }
    )
    return session


def _make_csmoney_session(proxy: str) -> Session:
    session = Session(impersonate=IMPERSONATE, http_version=3, timeout=30, proxies=curl_proxy(proxy))
    session.headers.update(
        {
            "accept": (
                "text/html,application/xhtml+xml,application/xml;q=0.9,"
                "image/avif,image/webp,image/apng,*/*;q=0.8,"
                "application/signed-exchange;v=b3;q=0.7"
            ),
            "accept-language": "en-US,en;q=0.9",
            "priority": "u=0, i",
            "referer": "https://cs.money/",
            "upgrade-insecure-requests": "1",
            "user-agent": USER_AGENT,
        }
    )
    return session


def _get_auth_link(csmoney_session: Session, login_url: str) -> str:
    """
    Follow the login redirect chain (cs.money → auth.dota.trade → Steam) until
    it lands on the Steam OpenID page, and return that URL.
    """
    url = login_url
    for hop in range(_MAX_AUTH_HOPS):
        response = csmoney_session.get(url, allow_redirects=False)
        location = response.headers.get("Location", "")
        if not location:
            if hop == 0:
                raise RuntimeError(
                    f"CS.Money не открыл страницу входа: HTTP {response.status_code}"
                )
            # No further redirect; the last resolved URL is the OpenID page.
            return url
        if "steamcommunity.com/openid" in location:
            return location
        url = location
    raise RuntimeError("CS.Money не перенаправил на вход через Steam")


def _extract_openid_fields(html: str) -> dict:
    fields = {}
    for name in _OPENID_FIELDS:
        marker = f'name="{name}" value="'
        fields[name] = html.split(marker)[-1].split('"')[0] if marker in html else ""
    return fields


def _build_multipart(fields: dict) -> CurlMime:
    m = CurlMime()
    for name, value in fields.items():
        m.addpart(name=name, data=(value or "").encode())
    return m


def _get_openid_fields(steam_session: Session, auth_link: str) -> tuple[dict, str]:
    """
    GET the Steam OpenID approval page and return (hidden form fields, final URL).

    The nonce comes from the `sessionidSecureOpenIDNonce` cookie Steam sets on
    this response, not from the form body (with a fallback to the legacy form
    field for older Steam page layouts).
    """
    response = steam_session.get(auth_link)
    final_url = response.url
    content = response.content.decode("utf-8", errors="ignore")
    fields = _extract_openid_fields(content)

    nonce = steam_session.cookies.get("sessionidSecureOpenIDNonce", "")
    if not nonce:
        marker = 'name="nonce" value="'
        nonce = content.split(marker)[-1].split('"')[0] if marker in content else ""
    fields["nonce"] = nonce

    return fields, final_url


def _submit_openid(steam_session: Session, auth_link: str) -> str:
    """
    Approve the Steam OpenID request and return the auth.dota.trade callback URL.
    """
    fields, final_url = _get_openid_fields(steam_session, auth_link)

    # If Steam auto-approved and redirected off-domain, that IS the callback URL.
    if "steamcommunity.com" not in final_url:
        return final_url

    steam_session.headers.update(
        {
            "Origin": "https://steamcommunity.com",
            "Referer": final_url,
        }
    )
    response = steam_session.post(
        _STEAM_OPENID_URL,
        multipart=_build_multipart(fields),
        allow_redirects=False,
    )
    location = response.headers.get("Location", "")
    if not location:
        raise RuntimeError(
            f"Steam не подтвердил вход в CS.Money: HTTP {response.status_code}"
        )
    return location


def _follow_callback(csmoney_session: Session, csmoney_callback: str) -> None:
    """
    Follow the auth.dota.trade callback through cs.money/login?token → cs.money,
    letting the cs.money session collect the `csgo_ses` cookie.
    """
    csmoney_session.headers.update({"Referer": "https://steamcommunity.com/"})

    r1 = csmoney_session.get(csmoney_callback, allow_redirects=False)
    token_url = r1.headers.get("Location", "")
    if not token_url:
        return

    r2 = csmoney_session.get(token_url, allow_redirects=False)

    final_url = r2.headers.get("Location", "https://cs.money/")
    csmoney_session.get(final_url)


def openid_login(
    steam_login_secure: str, session_id: str, *, steam_proxy: str = "", market_proxy: str = "",
    login_url: str = _LOGIN_URL,
) -> dict:
    """
    Run the full OpenID flow and return all CS.Money cookies as a dict.
    The dict is guaranteed to contain the 'csgo_ses' key.
    """
    steam_session = _make_steam_session(steam_login_secure, session_id, steam_proxy)
    csmoney_session = _make_csmoney_session(market_proxy)

    auth_link = _get_auth_link(csmoney_session, login_url)

    csmoney_callback = _submit_openid(steam_session, auth_link)

    _follow_callback(csmoney_session, csmoney_callback)

    cookies = dict(csmoney_session.cookies)

    if not cookies.get("csgo_ses"):
        raise RuntimeError(
            "Вход в CS.Money не удался: площадка не выдала сессию"
        )

    return cookies
