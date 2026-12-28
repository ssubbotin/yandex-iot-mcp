import json

import pytest
from httpx import Response

from yandex_iot_mcp import alarms, web
from yandex_iot_mcp._app import YandexIotError


def _speaker(number, **extra):
    return {
        "id": f"dev-{number}",
        "name": f"Speaker {number}",
        "type": "devices.types.smart_speaker",
        "capabilities": [{"type": "devices.capabilities.quasar"}],
        "quasar_info": {"device_id": f"station-{number}", "platform": "p"},
        **extra,
    }


ITEMS = [
    _speaker(1),
    _speaker(2),
    _speaker(3, sharing_info={"owner": "x"}),
    _speaker(4, capabilities=[]),
    _speaker(5, quasar_info={"device_id": "hub", "platform": "saturn"}),
    {"id": "lamp", "name": "Lamp", "type": "devices.types.light"},
]
WEEKLY = {
    "alarm_id": "a-1",
    "device_id": "station-1",
    "enabled": True,
    "time": "07:30",
    "recurring": {"days_of_week": ["Monday"]},
}


class FakeAlarms:
    def __init__(self, router):
        self.calls = []
        self.alarms = {"alarms": [WEEKLY], "failed_device_ids": ["station-2"]}
        router.get(f"{web.QUASAR}/m/v3/user/devices").respond(
            json={
                "status": "ok",
                "households": [{"id": "hh-1", "name": "Home", "all": ITEMS}],
            }
        )
        router.post(url__startswith=alarms.ALARMS).mock(side_effect=self._call)

    def _call(self, request):
        method = request.url.path.split("/")[-1]
        assert request.headers["x-ya-app-type"] == "iot-app"
        assert request.headers["x-csrf-token"] == "csrf-1"
        self.calls.append((method, json.loads(request.content)))
        if method == "get_alarms":
            asked = self.calls[-1][1]["device_ids"]
            answer = {
                "alarms": [
                    a for a in self.alarms["alarms"] if a["device_id"] in asked
                ],
                "failed_device_ids": [
                    i for i in self.alarms["failed_device_ids"] if i in asked
                ],
            }
            return Response(200, json=answer)
        return Response(200)  # an empty body is a success

    def sent(self, method):
        (body,) = [body for name, body in self.calls if name == method]
        return body


@pytest.fixture
def fake(web_login, respx_mock):
    return FakeAlarms(respx_mock)


@pytest.mark.asyncio
async def test_list_alarms(fake):
    result = json.loads(await alarms.list_alarms())
    assert fake.sent("get_alarms") == {"device_ids": ["station-1", "station-2"]}
    assert result["alarms"] == [
        {**WEEKLY, "device_id": "dev-1", "device_name": "Speaker 1"}
    ]
    assert result["failed_devices"] == ["Speaker 2"]


@pytest.mark.asyncio
@pytest.mark.parametrize("device_id", ["lamp", "dev-3", "dev-5"])
async def test_only_own_speakers_have_alarms(fake, device_id):
    with pytest.raises(YandexIotError, match="not a speaker"):
        await alarms.list_alarms(device_id)
    assert not fake.calls


@pytest.mark.asyncio
async def test_create_alarm(fake):
    await alarms.create_alarm("dev-1", "7:05", date="2099-01-07")
    assert fake.sent("create_alarm") == {
        "alarm": {
            "alarm_id": "",
            "enabled": True,
            "device_id": "station-1",
            "time": "07:05",
            "date": "2099-01-07",
        },
        "device_type": "devices.types.smart_speaker",
    }


@pytest.mark.asyncio
async def test_update_keeps_what_is_not_given(fake):
    await alarms.update_alarm("dev-1", "a-1", enabled=False)
    assert fake.sent("change_alarm")["alarm"] == {**WEEKLY, "enabled": False}


@pytest.mark.asyncio
async def test_update_from_weekly_to_once(fake):
    await alarms.update_alarm("dev-1", "a-1", date="2099-01-07")
    alarm = fake.sent("change_alarm")["alarm"]
    assert alarm["date"] == "2099-01-07"
    assert alarm["time"] == "07:30"
    assert "recurring" not in alarm


@pytest.mark.asyncio
async def test_delete_alarm(fake):
    await alarms.delete_alarm("dev-1", "a-1")
    assert fake.sent("cancel_alarms") == {
        "device_alarm_ids": [{"alarm_id": "a-1", "device_id": "station-1"}]
    }


@pytest.mark.asyncio
async def test_unknown_alarm_is_not_touched(fake):
    with pytest.raises(YandexIotError, match="no alarm"):
        await alarms.delete_alarm("dev-1", "a-2")
    with pytest.raises(YandexIotError, match="no alarm"):
        await alarms.update_alarm("dev-1", "a-2", time="08:00")
    assert {name for name, _ in fake.calls} == {"get_alarms"}


@pytest.mark.asyncio
async def test_unreadable_speaker(fake):
    fake.alarms = {"alarms": [], "failed_device_ids": ["station-1"]}
    created = await alarms.create_alarm("dev-1", "07:00", date="2099-01-07")
    assert "done, but" in json.loads(created)["warning"]
    with pytest.raises(YandexIotError, match="cannot be read now"):
        await alarms.delete_alarm("dev-1", "a-1")
    assert "cancel_alarms" not in {name for name, _ in fake.calls}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "arguments",
    [
        {"time": "07:00"},
        {"time": "", "date": "2099-01-07"},
        {"time": "25:00", "date": "2099-01-07"},
        {"time": "07:00", "days": []},
        {"time": "07:00", "date": "7 January"},
        {"time": "07:00", "date": "2020-01-07"},
        {"time": "07:00", "days": ["Monday"], "date": "2099-01-07"},
    ],
)
async def test_bad_arguments(fake, arguments):
    with pytest.raises(YandexIotError):
        await alarms.create_alarm("dev-1", **arguments)
    assert not fake.calls
