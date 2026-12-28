import json

import httpx
import pytest
import respx
from httpx import Response

from yandex_iot_mcp import server

try:
    from mcp.server.mcpserver.exceptions import ToolError
except ImportError:  # mcp 1.x
    from mcp.server.fastmcp.exceptions import ToolError

API = server.API_BASE


@pytest.fixture(autouse=True)
def _token(monkeypatch):
    monkeypatch.setenv("YANDEX_IOT_TOKEN", "test-token")


@pytest.fixture(autouse=True)
def _fast_sleep(monkeypatch):
    async def fake_sleep(_seconds):
        pass

    monkeypatch.setattr(server.asyncio, "sleep", fake_sleep)


USER_INFO = {
    "status": "ok",
    "rooms": [{"id": "room-1", "name": "Server room", "devices": ["dev-1"]}],
    "households": [{"id": "hh-1", "name": "Home"}],
    "groups": [{"id": "grp-1", "name": "All sockets", "devices": ["dev-1"]}],
    "scenarios": [{"id": "scn-1", "name": "Night", "is_active": True}],
    "devices": [
        {
            "id": "dev-1",
            "name": "Socket",
            "type": "devices.types.socket",
            "room": "room-1",
            "household_id": "hh-1",
            "capabilities": [
                {
                    "type": "devices.capabilities.on_off",
                    "state": {"instance": "on", "value": True},
                }
            ],
            "properties": [
                {
                    "type": "devices.properties.float",
                    "state": {"instance": "power", "value": 42.5},
                }
            ],
        }
    ],
}


def _action_ok(device_id="dev-1"):
    return {
        "status": "ok",
        "devices": [
            {
                "id": device_id,
                "capabilities": [
                    {
                        "type": "devices.capabilities.on_off",
                        "state": {
                            "instance": "on",
                            "action_result": {"status": "DONE"},
                        },
                    }
                ],
            }
        ],
    }


def _action_error(code="DEVICE_UNREACHABLE", message=None):
    payload = _action_ok()
    result = {"status": "ERROR", "error_code": code}
    if message:
        result["error_message"] = message
    payload["devices"][0]["capabilities"][0]["state"]["action_result"] = result
    return payload


@pytest.mark.asyncio
@respx.mock
async def test_list_devices():
    respx.get(f"{API}/user/info").mock(
        return_value=Response(200, json=USER_INFO)
    )
    result = json.loads(await server.list_devices())
    assert result[0]["id"] == "dev-1"
    assert result[0]["room"] == "Server room"
    assert result[0]["household"] == "Home"
    assert result[0]["capabilities"][0]["value"] is True
    assert result[0]["properties"][0]["instance"] == "power"
    assert "state" not in result[0]


@pytest.mark.asyncio
@respx.mock
async def test_list_groups():
    respx.get(f"{API}/user/info").mock(
        return_value=Response(200, json=USER_INFO)
    )
    result = json.loads(await server.list_groups())
    assert result[0]["id"] == "grp-1"


def _two_households():
    info = json.loads(json.dumps(USER_INFO))
    info["households"].append({"id": "hh-2", "name": "Dacha"})
    other = json.loads(json.dumps(info["devices"][0]))
    other.update(id="dev-2", household_id="hh-2")
    info["devices"].append(other)
    info["groups"][0]["household_id"] = "hh-1"
    info["groups"].append(
        {"id": "grp-2", "name": "Lights", "household_id": "hh-2"}
    )
    return info


@pytest.mark.asyncio
@respx.mock
async def test_list_households():
    respx.get(f"{API}/user/info").mock(
        return_value=Response(200, json=_two_households())
    )
    result = json.loads(await server.list_households())
    assert result == [
        {"id": "hh-1", "name": "Home"},
        {"id": "hh-2", "name": "Dacha"},
    ]


@pytest.mark.asyncio
@respx.mock
async def test_list_devices_filters_by_household_name_or_id():
    respx.get(f"{API}/user/info").mock(
        return_value=Response(200, json=_two_households())
    )
    by_name = json.loads(await server.list_devices(household="Dacha"))
    assert [d["id"] for d in by_name] == ["dev-2"]
    by_id = json.loads(await server.list_devices(household="hh-1"))
    assert [d["id"] for d in by_id] == ["dev-1"]
    everything = json.loads(await server.list_devices())
    assert [d["id"] for d in everything] == ["dev-1", "dev-2"]


@pytest.mark.asyncio
@respx.mock
async def test_list_groups_filters_by_household():
    respx.get(f"{API}/user/info").mock(
        return_value=Response(200, json=_two_households())
    )
    result = json.loads(await server.list_groups(household="Dacha"))
    assert [g["id"] for g in result] == ["grp-2"]


@pytest.mark.asyncio
@respx.mock
async def test_unknown_household_is_an_error():
    respx.get(f"{API}/user/info").mock(
        return_value=Response(200, json=_two_households())
    )
    with pytest.raises(server.YandexIotError, match="unknown household"):
        await server.list_devices(household="Nowhere")


@pytest.mark.asyncio
@respx.mock
async def test_turn_off_sends_on_off_action():
    route = respx.post(f"{API}/devices/actions").mock(
        return_value=Response(200, json=_action_ok())
    )
    result = json.loads(await server.turn_off("dev-1"))
    assert result[0]["status"] == "DONE"
    sent = json.loads(route.calls[0].request.content)
    action = sent["devices"][0]["actions"][0]
    assert action["type"] == "devices.capabilities.on_off"
    assert action["state"] == {"instance": "on", "value": False}


@pytest.mark.asyncio
@respx.mock
async def test_power_cycle_off_then_on():
    route = respx.post(f"{API}/devices/actions").mock(
        return_value=Response(200, json=_action_ok())
    )
    result = json.loads(await server.power_cycle("dev-1", off_seconds=5))
    assert result["waited_seconds"] == 5
    first = json.loads(route.calls[0].request.content)
    second = json.loads(route.calls[1].request.content)
    assert first["devices"][0]["actions"][0]["state"]["value"] is False
    assert second["devices"][0]["actions"][0]["state"]["value"] is True


@pytest.mark.asyncio
@respx.mock
async def test_power_cycle_retries_failed_turn_on():
    responses = [
        Response(200, json=_action_ok()),  # off
        Response(200, json=_action_error()),  # on attempt 1 fails
        Response(200, json=_action_ok()),  # on attempt 2 succeeds
    ]
    route = respx.post(f"{API}/devices/actions").mock(
        side_effect=responses
    )
    result = json.loads(await server.power_cycle("dev-1", off_seconds=1))
    assert result["on"][0]["status"] == "DONE"
    assert route.call_count == 3


@pytest.mark.asyncio
@respx.mock
async def test_power_cycle_reports_device_left_off():
    responses = [Response(200, json=_action_ok())] + [
        Response(200, json=_action_error())
    ] * 4
    respx.post(f"{API}/devices/actions").mock(side_effect=responses)
    with pytest.raises(server.YandexIotError, match="LEFT POWERED OFF"):
        await server.power_cycle("dev-1", off_seconds=1)


@pytest.mark.asyncio
@respx.mock
async def test_failed_action_includes_error_code():
    respx.post(f"{API}/devices/actions").mock(
        return_value=Response(200, json=_action_error("DEVICE_UNREACHABLE"))
    )
    with pytest.raises(server.YandexIotError, match="DEVICE_UNREACHABLE"):
        await server.turn_on("dev-1")


@pytest.mark.asyncio
@respx.mock
async def test_api_error_raises():
    respx.get(f"{API}/user/info").mock(
        return_value=Response(
            403, json={"status": "error", "message": "no permission"}
        )
    )
    with pytest.raises(server.YandexIotError, match="no permission"):
        await server.list_devices()


@pytest.mark.asyncio
@respx.mock
async def test_transport_error_wrapped():
    respx.get(f"{API}/user/info").mock(
        side_effect=httpx.ConnectError("dns failure")
    )
    with pytest.raises(server.YandexIotError, match="network error"):
        await server.list_devices()


@pytest.mark.asyncio
async def test_missing_token(monkeypatch):
    monkeypatch.delenv("YANDEX_IOT_TOKEN")
    with pytest.raises(server.YandexIotError, match="YANDEX_IOT_TOKEN"):
        await server.list_devices()


@pytest.mark.asyncio
async def test_malformed_token_not_echoed(monkeypatch):
    monkeypatch.setenv("YANDEX_IOT_TOKEN", "bad token\nwith newline")
    with pytest.raises(server.YandexIotError) as exc_info:
        await server.list_devices()
    assert "bad token" not in str(exc_info.value)


@pytest.mark.asyncio
async def test_invalid_device_id_rejected():
    with pytest.raises(server.YandexIotError, match="invalid device_id"):
        await server.turn_on("../evil")


@pytest.mark.asyncio
async def test_power_cycle_validates_range():
    with pytest.raises(server.YandexIotError, match="off_seconds"):
        await server.power_cycle("dev-1", off_seconds=0)


async def _call_tool(name, arguments):
    """Call a tool through the MCP layer; return (is_error, text)."""
    try:
        result = await server.mcp.call_tool(name, arguments)
    except ToolError as exc:  # mcp 1.x raises instead of is_error
        return True, str(exc)
    is_error = getattr(result, "is_error", None)
    if is_error is None:
        is_error = getattr(result, "isError", False)
    return bool(is_error), repr(result)


@pytest.mark.asyncio
@respx.mock
@pytest.mark.parametrize("household", [" ", "null", "none"])
async def test_household_strings_are_not_coerced_through_mcp(household):
    respx.get(f"{API}/user/info").mock(
        return_value=Response(200, json=_two_households())
    )
    is_error, text = await _call_tool("list_devices", {"household": household})
    assert is_error
    assert "unknown household" in text


@pytest.mark.asyncio
@respx.mock
async def test_empty_household_through_mcp_lists_everything():
    respx.get(f"{API}/user/info").mock(
        return_value=Response(200, json=_two_households())
    )
    is_error, text = await _call_tool("list_devices", {"household": ""})
    assert not is_error
    assert "dev-1" in text and "dev-2" in text


@pytest.mark.asyncio
@respx.mock
async def test_ambiguous_household_name_requires_id():
    info = _two_households()
    info["households"][1]["name"] = "Home"
    respx.get(f"{API}/user/info").mock(return_value=Response(200, json=info))
    with pytest.raises(server.YandexIotError, match="ambiguous"):
        await server.list_devices(household="Home")
    by_id = json.loads(await server.list_devices(household="hh-2"))
    assert [d["id"] for d in by_id] == ["dev-2"]


@pytest.mark.asyncio
async def test_error_message_reaches_the_client(monkeypatch):
    monkeypatch.delenv("YANDEX_IOT_TOKEN")
    try:
        result = await server.mcp.call_tool("list_devices", {})
    except ToolError as exc:  # mcp 1.x raises
        text = str(exc)
    else:  # mcp 2.x returns an error result
        assert result.is_error
        text = result.content[0].text
    assert "YANDEX_IOT_TOKEN is not set" in text


def _group_action_payload(
    statuses, capability="devices.capabilities.on_off", instance="on"
):
    return {
        "status": "ok",
        "devices": [
            {
                "id": f"dev-{i}",
                "capabilities": [
                    {
                        "type": capability,
                        "state": {
                            "instance": instance,
                            "action_result": {"status": status},
                        },
                    }
                ],
            }
            for i, status in enumerate(statuses, 1)
        ],
    }


@pytest.mark.asyncio
@respx.mock
async def test_get_group():
    route = respx.get(f"{API}/groups/grp-1").mock(
        return_value=Response(
            200, json={"status": "ok", "id": "grp-1", "state": "online"}
        )
    )
    result = json.loads(await server.get_group("grp-1"))
    assert route.called
    assert result["state"] == "online"


@pytest.mark.asyncio
@respx.mock
async def test_group_turn_on_sends_group_action():
    route = respx.post(f"{API}/groups/grp-1/actions").mock(
        return_value=Response(200, json=_group_action_payload(["DONE"] * 2))
    )
    result = json.loads(await server.group_turn_on("grp-1"))
    body = json.loads(route.calls.last.request.content)
    assert body == {
        "actions": [
            {
                "type": "devices.capabilities.on_off",
                "state": {"instance": "on", "value": True},
            }
        ]
    }
    assert [r["status"] for r in result] == ["DONE", "DONE"]


@pytest.mark.asyncio
@respx.mock
async def test_group_turn_off_sends_false():
    route = respx.post(f"{API}/groups/grp-1/actions").mock(
        return_value=Response(200, json=_group_action_payload(["DONE"]))
    )
    await server.group_turn_off("grp-1")
    body = json.loads(route.calls.last.request.content)
    assert body["actions"][0]["state"]["value"] is False


@pytest.mark.asyncio
@respx.mock
async def test_group_action_parses_json_value():
    route = respx.post(f"{API}/groups/grp-1/actions").mock(
        return_value=Response(
            200,
            json=_group_action_payload(
                ["DONE"],
                capability="devices.capabilities.range",
                instance="brightness",
            ),
        )
    )
    await server.group_action(
        "grp-1", "devices.capabilities.range", "brightness", "50"
    )
    body = json.loads(route.calls.last.request.content)
    assert body["actions"][0] == {
        "type": "devices.capabilities.range",
        "state": {"instance": "brightness", "value": 50},
    }


@pytest.mark.asyncio
@respx.mock
async def test_group_action_reports_partial_failure():
    respx.post(f"{API}/groups/grp-1/actions").mock(
        return_value=Response(
            200, json=_group_action_payload(["DONE", "ERROR"])
        )
    )
    with pytest.raises(server.YandexIotError, match="1 of 2 devices"):
        await server.group_turn_on("grp-1")


@pytest.mark.asyncio
async def test_group_id_is_validated():
    with pytest.raises(server.YandexIotError, match="invalid group_id"):
        await server.group_turn_on("../devices")


@pytest.mark.asyncio
@respx.mock
async def test_group_action_without_devices_is_not_success():
    respx.post(f"{API}/groups/grp-1/actions").mock(
        return_value=Response(200, json={"status": "ok", "devices": []})
    )
    with pytest.raises(server.YandexIotError, match="not confirmed"):
        await server.group_turn_off("grp-1")


@pytest.mark.asyncio
@respx.mock
async def test_group_action_device_without_result_is_not_success():
    payload = _group_action_payload(["DONE", "DONE"])
    payload["devices"][1]["capabilities"] = []
    respx.post(f"{API}/groups/grp-1/actions").mock(
        return_value=Response(200, json=payload)
    )
    with pytest.raises(server.YandexIotError, match="1 of 2 devices"):
        await server.group_turn_off("grp-1")


@pytest.mark.asyncio
@respx.mock
async def test_group_action_result_must_match_requested_capability():
    # The request changes brightness; the response only confirms on_off.
    respx.post(f"{API}/groups/grp-1/actions").mock(
        return_value=Response(200, json=_group_action_payload(["DONE"]))
    )
    with pytest.raises(server.YandexIotError, match="0 of 1 devices"):
        await server.group_action(
            "grp-1", "devices.capabilities.range", "brightness", "50"
        )


@pytest.mark.asyncio
@respx.mock
async def test_group_action_result_must_match_requested_instance():
    # Same capability type, different instance: not a confirmation.
    respx.post(f"{API}/groups/grp-1/actions").mock(
        return_value=Response(
            200,
            json=_group_action_payload(
                ["DONE"],
                capability="devices.capabilities.color_setting",
                instance="hsv",
            ),
        )
    )
    with pytest.raises(server.YandexIotError, match="0 of 1 devices"):
        await server.group_action(
            "grp-1",
            "devices.capabilities.color_setting",
            "temperature_k",
            "4500",
        )
