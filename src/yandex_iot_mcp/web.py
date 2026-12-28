"""The web API behind yandex.ru/iot, for what the official API cannot do.

It takes the session of a logged-in Yandex account, not an OAuth token:
``yandex-iot-mcp login`` stores an x-token, web cookies and a CSRF token are
made from it in memory. The flows follow AlexxIT/YandexStation (MIT),
``core/yandex_session.py``.

The x-token opens the whole Yandex account. Neither it nor anything made
from it may reach an error message or a log.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from ._app import YandexIotError

PASSPORT = "https://passport.yandex.ru"
MOBILEPROXY = "https://mobileproxy.passport.yandex.net"
QUASAR = "https://iot.quasar.yandex.ru"
IOT_PAGE = "https://yandex.ru/iot"
# The Yandex mobile app: it may exchange a web session for an x-token.
_X_CLIENT = {
    "client_id": "c0ebe342af7d48fbbbfcf2d2eedb8f9e",
    "client_secret": "ad0a908f0aa341a182a37ecd75bc319e",
}
_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 Chrome/131 Safari/537.36"
)
_TOKEN_RE = re.compile(r"[\x21-\x7e]+")
_PAUSE = 0.2  # seconds between requests, to be gentle with Yandex
_ATTEMPTS = 3

# httpx logs every URL at INFO, and the URLs of the login carry one-time keys.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)


# --- the account file -------------------------------------------------------


def account_path() -> Path:
    path = os.environ.get("YANDEX_IOT_ACCOUNT", "").strip()
    if path:
        return Path(path).expanduser()
    return Path.home() / ".config" / "yandex-iot-mcp" / "account.json"


def load_account() -> dict[str, Any] | None:
    """The stored account, or None when nobody has logged in."""
    path = account_path()
    try:
        account = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise YandexIotError(
            f"cannot read the account file {path}: {type(exc).__name__}"
        ) from None
    token = account.get("x_token") if isinstance(account, dict) else None
    if not isinstance(token, str) or not _TOKEN_RE.fullmatch(token):
        raise YandexIotError(
            f"no valid x_token in {path}; run `yandex-iot-mcp login`"
        )
    return account


def save_account(account: dict[str, Any]) -> Path:
    path = account_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # mkstemp creates the file with mode 0600.
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".account-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(account, file, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise
    return path


# --- QR login (synchronous, for the command line) ---------------------------


@dataclass
class QrLogin:
    link: str
    client: httpx.Client
    headers: dict[str, str]
    track: dict[str, Any]


def _login_json(client: httpx.Client, step: str, method: str, url: str, **kw):
    """One request of the login. Errors name the step, never the content."""
    try:
        response = client.request(method, url, **kw)
        payload = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise YandexIotError(
            f"login failed at {step}: {type(exc).__name__}"
        ) from None
    if not isinstance(payload, dict):
        raise YandexIotError(f"login failed at {step}: unexpected response")
    return payload


def start_qr_login() -> QrLogin:
    client = httpx.Client(
        timeout=30.0,
        headers={"User-Agent": _USER_AGENT},
        follow_redirects=True,
    )
    try:
        page = client.get(f"{PASSPORT}/pwl-yandex")
    except httpx.HTTPError as exc:
        raise YandexIotError(
            f"login failed at the login page: {type(exc).__name__}"
        ) from None
    csrf = re.search(r'__CSRF__ = "([^"]+)', page.text)
    if page.status_code != 200 or not csrf:
        raise YandexIotError(
            f"QR login is unavailable (HTTP {page.status_code})"
        )
    headers = {"X-CSRF-Token": csrf[1]}
    api = f"{PASSPORT}/pwl-yandex/api/passport/auth"
    track = _login_json(
        client,
        "the start of the session",
        "POST",
        f"{api}/password/submit",
        json={"retpath": f"{PASSPORT}/"},
        headers=headers,
    )
    code = _login_json(
        client,
        "the QR code",
        "POST",
        f"{api}/magic/code",
        data={
            "location_id": "0",
            "magic_track_id": track.get("track_id", ""),
            "track_id": "",
        },
        headers=headers,
    )
    if not code.get("link"):
        raise YandexIotError("Yandex returned no QR code; try again later")
    return QrLogin(code["link"], client, headers, track)


def wait_qr_login(login: QrLogin, timeout: float) -> dict[str, Any]:
    """Wait until the QR code is confirmed; return the account to store."""
    client = login.client
    deadline = time.monotonic() + timeout
    while True:
        state = _login_json(
            client,
            "the confirmation",
            "POST",
            f"{PASSPORT}/pwl-yandex/api/passport/auth/magic/code/status",
            json=login.track,
            headers=login.headers,
        )
        if state.get("state") == "otp_auth_finished":
            break
        if time.monotonic() > deadline:
            raise YandexIotError("the QR code was not confirmed in time")
        time.sleep(2)
    try:
        client.post(
            f"{PASSPORT}/pwl-yandex/api/passport/sessions/get_session",
            data={"track_id": state.get("trackId", "")},
            headers=login.headers,
        )
    except httpx.HTTPError as exc:
        raise YandexIotError(
            f"login failed at the web session: {type(exc).__name__}"
        ) from None
    cookies = "; ".join(f"{c.name}={c.value}" for c in client.cookies.jar)
    token = _login_json(
        client,
        "the x-token",
        "POST",
        f"{MOBILEPROXY}/1/bundle/oauth/token_by_sessionid",
        data=_X_CLIENT,
        headers={
            "Ya-Client-Host": "passport.yandex.ru",
            "Ya-Client-Cookie": cookies,
        },
    ).get("access_token")
    if not token:
        raise YandexIotError("Yandex returned no x-token; try again")
    info = _login_json(
        client,
        "the account name",
        "GET",
        f"{MOBILEPROXY}/1/bundle/account/short_info/",
        params={"avatar_size": "islands-300"},
        headers={"Authorization": f"OAuth {token}"},
    )
    client.close()
    return {
        "x_token": token,
        "uid": str(info.get("uid", "")),
        "login": info.get("login"),
    }


# --- the web session --------------------------------------------------------


class WebSession:
    """Cookies made from the x-token, and the CSRF token of the web app."""

    def __init__(self, x_token: str):
        self.x_token = x_token
        self._client = httpx.AsyncClient(
            timeout=30.0, headers={"User-Agent": _USER_AGENT}
        )
        self._lock = asyncio.Lock()
        self._csrf: str | None = None
        self._logged_in = False
        self._last = 0.0

    async def _login(self) -> None:
        self._logged_in = False
        self._csrf = None
        self._client.cookies.clear()
        try:
            response = await self._client.post(
                f"{MOBILEPROXY}/1/bundle/auth/x_token/",
                data={"type": "x-token", "retpath": "https://www.yandex.ru"},
                headers={"Ya-Consumer-Authorization": f"OAuth {self.x_token}"},
            )
            if response.status_code >= 500 or response.status_code == 429:
                raise YandexIotError(
                    "Yandex login is unavailable "
                    f"(HTTP {response.status_code}); try again later"
                )
            track = response.json()
            if track.get("status") != "ok":
                raise YandexIotError(
                    "Yandex did not accept the stored login; log in again: "
                    "`yandex-iot-mcp login`"
                )
            response = await self._client.get(
                f"{track['passport_host']}/auth/session/",
                params={"track_id": track["track_id"]},
            )
            location = response.headers.get("location", "")
            if "/auth/finish" not in location:
                raise YandexIotError(
                    "Yandex did not open a web session "
                    f"(HTTP {response.status_code})"
                )
            await self._client.get(location, follow_redirects=True)
        except (httpx.HTTPError, httpx.InvalidURL, ValueError, KeyError) as exc:
            raise YandexIotError(
                f"Yandex web login failed: {type(exc).__name__}"
            ) from None
        self._logged_in = True

    async def _csrf_token(self) -> str:
        for attempt in range(2):
            if attempt:
                await self._login()  # the page of a logged-out user has none
            try:
                page = await self._client.get(IOT_PAGE, follow_redirects=True)
            except httpx.HTTPError as exc:
                raise YandexIotError(
                    f"cannot open {IOT_PAGE}: {type(exc).__name__}"
                ) from None
            token = re.search(r'"csrfToken2":"(.+?)"', page.text)
            if token:
                return token[1]
        raise YandexIotError(
            f"no CSRF token on {IOT_PAGE} (HTTP {page.status_code})"
        )

    async def request(
        self,
        method: str,
        url: str,
        body: dict | None = None,
        params: dict | None = None,
        headers: dict | None = None,
    ) -> dict:
        # One request at a time: they share the cookies, the CSRF token and
        # the pause.
        async with self._lock:
            for attempt in range(1, _ATTEMPTS + 1):
                if not self._logged_in:
                    await self._login()
                send = dict(headers or {})
                if method != "GET":
                    if self._csrf is None:
                        self._csrf = await self._csrf_token()
                    send["x-csrf-token"] = self._csrf
                pause = self._last + _PAUSE - time.monotonic()
                if pause > 0:
                    await asyncio.sleep(pause)
                self._last = time.monotonic()
                try:
                    response = await self._client.request(
                        method, url, json=body, params=params, headers=send
                    )
                except httpx.HTTPError as exc:
                    raise YandexIotError(
                        f"Yandex web API {method} {url}: network error: "
                        f"{type(exc).__name__}"
                    ) from None
                if attempt == _ATTEMPTS:
                    break
                if response.status_code == 401:
                    self._logged_in = False  # the cookies have expired
                elif response.status_code == 403 and method == "GET":
                    self._logged_in = False
                elif response.status_code == 403:
                    # A stale CSRF token; if a new one did not help, the
                    # cookies.
                    self._csrf = None
                    self._logged_in = attempt == 1
                else:
                    break
        return _payload(method, url, response)


def _payload(method: str, url: str, response: httpx.Response) -> dict:
    ok = response.status_code == 200
    if ok and not response.content.strip():
        return {}
    try:
        payload = response.json()
    except ValueError:
        payload = None
    if not isinstance(payload, dict):
        raise YandexIotError(
            f"Yandex web API {method} {url} failed "
            f"(HTTP {response.status_code}): the response is not JSON"
        )
    if not ok or payload.get("status") not in (None, "ok"):
        details = [payload.get("code"), payload.get("message")]
        reason = ": ".join(str(d) for d in details if d) or "no details"
        raise YandexIotError(
            f"Yandex web API {method} {url} failed "
            f"(HTTP {response.status_code}): {reason}"
        )
    return payload


_session: WebSession | None = None


async def request(
    method: str,
    path: str,
    body: dict | None = None,
    params: dict | None = None,
    headers: dict | None = None,
) -> dict:
    """Call the web API; path is one of iot.quasar.yandex.ru or a full URL."""
    global _session
    account = load_account()
    if account is None:
        raise YandexIotError(
            "This tool needs a Yandex account login, the OAuth token is not "
            "enough. Ask the user to run `yandex-iot-mcp login` in a terminal "
            "and scan the QR code."
        )
    if _session is None or _session.x_token != account["x_token"]:
        _session = WebSession(account["x_token"])
    url = f"{QUASAR}{path}" if path.startswith("/") else path
    return await _session.request(method, url, body, params, headers)


async def homes() -> list[dict]:
    """All homes: "all" has the devices and groups, "rooms" non-empty rooms."""
    payload = await request("GET", "/m/v3/user/devices")
    return payload.get("households") or []


async def home_items() -> list[dict]:
    """Devices and groups of all homes, with the home's ID and name added."""
    return [
        {
            **item,
            "household_id": home.get("id"),
            "household_name": home.get("name"),
        }
        for home in await homes()
        for item in home.get("all") or []
    ]
