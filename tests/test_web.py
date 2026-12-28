import json
import logging
import stat

import httpx
import pytest
from httpx import Response

from yandex_iot_mcp import cli, server, web
from yandex_iot_mcp._app import YandexIotError

URL = f"{web.QUASAR}/m/user/rooms"
SECRETS = ("x-token-secret", "cookie-secret", "csrf-1", "t-1", "track-secret")


@pytest.mark.asyncio
async def test_request_logs_in_once_and_sends_csrf_only_when_writing(
    web_login, respx_mock
):
    get = respx_mock.get(URL).respond(json={"status": "ok", "rooms": []})
    post = respx_mock.post(URL).respond(json={"status": "ok"})
    assert await web.request("GET", "/m/user/rooms") == {
        "status": "ok",
        "rooms": [],
    }
    assert web_login["page"].call_count == 0
    await web.request("POST", "/m/user/rooms", {"name": "Hall"})
    await web.request("POST", "/m/user/rooms", {"name": "Attic"})
    assert "x-csrf-token" not in get.calls[0].request.headers
    assert post.calls[0].request.headers["x-csrf-token"] == "csrf-1"
    assert web_login["x_token"].call_count == 1
    assert web_login["page"].call_count == 1


@pytest.mark.asyncio
async def test_expired_cookies_are_renewed(web_login, respx_mock):
    route = respx_mock.get(URL).mock(
        side_effect=[Response(401), Response(200, json={"status": "ok"})]
    )
    await web.request("GET", "/m/user/rooms")
    assert route.call_count == 2
    assert web_login["x_token"].call_count == 2


@pytest.mark.asyncio
async def test_stale_csrf_token_is_renewed(web_login, respx_mock):
    web_login["page"].mock(
        side_effect=[
            Response(200, text='"csrfToken2":"old"'),
            Response(200, text='"csrfToken2":"new"'),
        ]
    )
    route = respx_mock.post(URL).mock(
        side_effect=[Response(403), Response(200, json={"status": "ok"})]
    )
    await web.request("POST", "/m/user/rooms", {"name": "Hall"})
    sent = [c.request.headers["x-csrf-token"] for c in route.calls]
    assert sent == ["old", "new"]
    assert web_login["x_token"].call_count == 1


@pytest.mark.asyncio
async def test_a_page_without_csrf_token_means_a_new_login(
    web_login, respx_mock
):
    web_login["page"].mock(
        side_effect=[
            Response(200, text="please log in"),
            Response(200, text='"csrfToken2":"new"'),
        ]
    )
    route = respx_mock.post(URL).respond(json={"status": "ok"})
    await web.request("POST", "/m/user/rooms", {"name": "Hall"})
    assert route.calls[0].request.headers["x-csrf-token"] == "new"
    assert web_login["x_token"].call_count == 2


@pytest.mark.asyncio
async def test_a_refused_request_is_not_repeated_forever(web_login, respx_mock):
    route = respx_mock.post(URL).respond(
        403, json={"status": "error", "code": "FORBIDDEN"}
    )
    with pytest.raises(YandexIotError, match="HTTP 403.*FORBIDDEN"):
        await web.request("POST", "/m/user/rooms", {})
    assert route.call_count == 3


@pytest.mark.parametrize("http_status", [200, 400])
@pytest.mark.asyncio
async def test_error_code_is_shown(web_login, respx_mock, http_status):
    route = respx_mock.post(URL).respond(
        http_status,
        json={"status": "error", "code": "NAME_TAKEN", "message": "Taken"},
    )
    with pytest.raises(YandexIotError, match="NAME_TAKEN: Taken"):
        await web.request("POST", "/m/user/rooms", {})
    assert route.call_count == 1


@pytest.mark.asyncio
async def test_a_write_is_not_repeated_after_a_network_error(
    web_login, respx_mock
):
    route = respx_mock.post(URL).mock(side_effect=httpx.ReadTimeout("late"))
    with pytest.raises(YandexIotError, match="ReadTimeout"):
        await web.request("POST", "/m/user/rooms", {})
    assert route.call_count == 1


@pytest.mark.asyncio
async def test_without_login_the_error_says_how_to_log_in(respx_mock):
    with pytest.raises(YandexIotError, match="yandex-iot-mcp login"):
        await web.request("GET", "/m/user/rooms")
    assert not respx_mock.calls


@pytest.mark.asyncio
async def test_official_api_needs_no_login(respx_mock, monkeypatch):
    monkeypatch.setenv("YANDEX_IOT_TOKEN", "oauth")
    respx_mock.get(f"{server.API_BASE}/user/info").respond(
        json={"status": "ok", "scenarios": []}
    )
    assert json.loads(await server.list_scenarios()) == []


@pytest.mark.asyncio
async def test_a_new_login_is_picked_up(web_login, account, respx_mock):
    respx_mock.get(URL).respond(json={"status": "ok"})
    await web.request("GET", "/m/user/rooms")
    account.write_text(json.dumps({"x_token": "second"}))
    await web.request("GET", "/m/user/rooms")
    calls = web_login["x_token"].calls
    sent = [c.request.headers["ya-consumer-authorization"] for c in calls]
    assert sent == ["OAuth x-token-secret", "OAuth second"]


@pytest.mark.parametrize(
    ("route", "answer"),
    [
        ("x_token", Response(200, json={"status": "error", "x": "t-1"})),
        ("x_token", Response(200, text="x-token-secret")),
        ("x_token", httpx.ConnectError("x-token-secret")),
        ("x_token", Response(200, json={"status": "ok"})),
        ("session", Response(200, text="t-1")),
        ("session", httpx.ConnectError("track_id=t-1")),
        ("finish", httpx.ConnectError("cookie-secret")),
        ("page", Response(200, text="cookie-secret")),
        ("page", httpx.ConnectError("cookie-secret")),
    ],
)
@pytest.mark.asyncio
async def test_login_errors_and_logs_have_no_secrets(
    web_login, respx_mock, caplog, route, answer
):
    caplog.set_level(logging.DEBUG)
    if isinstance(answer, Response):
        web_login[route].mock(return_value=answer)
    else:
        web_login[route].mock(side_effect=answer)
    respx_mock.post(URL).respond(json={"status": "ok"})
    with pytest.raises(YandexIotError) as error:
        await web.request("POST", "/m/user/rooms", {})
    assert error.value.__suppress_context__ or not error.value.__context__
    for secret in SECRETS:
        assert secret not in str(error.value)
        assert secret not in caplog.text


@pytest.mark.asyncio
async def test_urls_of_the_login_are_not_logged(web_login, respx_mock, caplog):
    caplog.set_level(logging.INFO)
    respx_mock.get(URL).respond(json={"status": "ok"})
    await web.request("GET", "/m/user/rooms")
    assert "track_id" not in caplog.text


def test_account_file_is_private(tmp_path, monkeypatch):
    path = tmp_path / "new" / "account.json"
    monkeypatch.setenv("YANDEX_IOT_ACCOUNT", str(path))
    account = {"x_token": "abc", "uid": "1", "login": "user"}
    assert web.save_account(account) == path
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert web.load_account() == account
    assert [p.name for p in path.parent.iterdir()] == ["account.json"]


@pytest.mark.parametrize(
    "content", ["not json secret", "[]", "{}", '{"x_token": "se cret\\n"}']
)
def test_broken_account_file(account, content):
    account.write_text(content)
    with pytest.raises(YandexIotError) as error:
        web.load_account()
    assert "cret" not in str(error.value)


def _mock_qr_login(router, token_answer):
    passport = f"{web.PASSPORT}/pwl-yandex"
    router.get(passport).respond(text='window.__CSRF__ = "form-csrf"')
    router.post(f"{passport}/api/passport/auth/password/submit").respond(
        json={"track_id": "track-secret"}
    )
    router.post(f"{passport}/api/passport/auth/magic/code").respond(
        json={"link": "https://passport.example/magic?key=track-secret"}
    )
    router.post(f"{passport}/api/passport/auth/magic/code/status").mock(
        side_effect=[
            Response(200, json={"state": "waiting"}),
            Response(
                200, json={"state": "otp_auth_finished", "trackId": "track-2"}
            ),
        ]
    )
    router.post(f"{passport}/api/passport/sessions/get_session").respond(
        json={}, headers={"set-cookie": "Session_id=cookie-secret; Path=/"}
    )
    router.post(
        f"{web.MOBILEPROXY}/1/bundle/oauth/token_by_sessionid"
    ).respond(json=token_answer)
    router.get(f"{web.MOBILEPROXY}/1/bundle/account/short_info/").respond(
        json={"uid": 7, "login": "user"}
    )


def test_login_command(respx_mock, monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(web.time, "sleep", lambda _: None)
    _mock_qr_login(respx_mock, {"access_token": "x-token-secret"})
    png = tmp_path / "qr.png"
    assert cli.main(["status"]) == 1
    assert cli.main(["login", "--png", str(png)]) == 0
    assert png.read_bytes().startswith(b"\x89PNG")
    assert web.load_account() == {
        "x_token": "x-token-secret",
        "uid": "7",
        "login": "user",
    }
    assert cli.main(["status"]) == 0
    output = capsys.readouterr()
    assert "logged in as user" in output.out
    assert "x-token-secret" not in output.out + output.err


def test_login_command_failure(respx_mock, monkeypatch, capsys):
    monkeypatch.setattr(web.time, "sleep", lambda _: None)
    _mock_qr_login(respx_mock, {"error": "cookie-secret"})
    assert cli.main(["login"]) == 1
    error = capsys.readouterr().err
    assert "no x-token" in error
    assert "secret" not in error
    assert web.load_account() is None
