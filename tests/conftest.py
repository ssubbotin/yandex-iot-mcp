import json

import pytest
import respx

from yandex_iot_mcp import web


@pytest.fixture(autouse=True)
def _no_account(monkeypatch, tmp_path):
    """No test may read the account of the developer who runs it."""
    monkeypatch.setenv("YANDEX_IOT_ACCOUNT", str(tmp_path / "account.json"))
    monkeypatch.setenv("YANDEX_IOT_TIMEZONE", "Europe/Moscow")
    monkeypatch.setattr(web, "_session", None)
    monkeypatch.setattr(web, "_PAUSE", 0)


@pytest.fixture
def respx_mock():
    with respx.mock(assert_all_called=False) as router:
        yield router


@pytest.fixture
def account(tmp_path):
    path = tmp_path / "account.json"
    path.write_text(
        json.dumps({"x_token": "x-token-secret", "uid": "1", "login": "user"})
    )
    return path


@pytest.fixture
def web_login(account, respx_mock):
    """A logged-in account and mocks of the requests that open a session."""
    routes = {
        "x_token": respx_mock.post(f"{web.MOBILEPROXY}/1/bundle/auth/x_token/"),
        "session": respx_mock.get(
            "https://passport.example/auth/session/", params={"track_id": "t-1"}
        ),
        "finish": respx_mock.get("https://passport.example/auth/finish"),
        "page": respx_mock.get(web.IOT_PAGE),
    }
    routes["x_token"].respond(
        json={
            "status": "ok",
            "passport_host": "https://passport.example",
            "track_id": "t-1",
        }
    )
    routes["session"].respond(
        302, headers={"location": "https://passport.example/auth/finish"}
    )
    routes["finish"].respond(
        200, headers={"set-cookie": "Session_id=cookie-secret; Path=/"}
    )
    routes["page"].respond(text='{"csrfToken2":"csrf-1"}')
    return routes
