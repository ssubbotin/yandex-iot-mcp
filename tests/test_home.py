import json

import pytest
from httpx import Response

from yandex_iot_mcp import home, web
from yandex_iot_mcp._app import YandexIotError

USER = f"{web.QUASAR}/m/user"
OK = {"status": "ok", "request_id": "r-1"}


@pytest.fixture
def api(web_login, respx_mock):
    respx_mock.get(f"{web.QUASAR}/m/v3/user/devices").respond(
        json={
            "status": "ok",
            "households": [
                {"id": "hh-1", "name": "Home", "all": []},
                {
                    "id": "hh-2",
                    "name": "Dacha",
                    "all": [
                        {"id": "dev-1", "name": "Lamp", "item_type": "device"},
                        {"id": "grp-1", "name": "Lamps", "item_type": "group"},
                    ],
                    "rooms": [{"id": "room-1", "name": "Hall"}],
                },
            ],
        }
    )
    respx_mock.get(f"{USER}/rooms").respond(
        json={
            **OK,
            "rooms": [
                {"id": "room-1", "name": "Hall", "devices": ["dev-1"]},
                {"id": "room-2", "name": "Attic", "devices": []},
            ],
        }
    )
    return respx_mock


def _sent(route):
    (call,) = route.calls
    return json.loads(call.request.content)


@pytest.mark.asyncio
async def test_configuration_has_no_address(api):
    api.get(f"{USER}/devices/dev-1/configuration").respond(
        json={
            **OK,
            "name": "Lamp",
            "household": {
                "name": "Home",
                "address": "Secret street 1",
                "location": {"latitude": 1.5},
            },
            "device_info": {"sw_version": "1.0"},
        }
    )
    result = json.loads(await home.get_device_configuration("dev-1"))
    assert result == {
        "name": "Lamp",
        "household": {"name": "Home"},
        "device_info": {"sw_version": "1.0"},
    }


@pytest.mark.asyncio
async def test_rename_sends_the_old_name(api):
    device = api.put(f"{USER}/devices/dev-1/name").respond(json=OK)
    room = api.put(f"{USER}/rooms/room-1/name").respond(json=OK)
    group = api.put(f"{USER}/groups/grp-1/name").respond(json=OK)
    await home.rename_device("dev-1", " Night lamp ")
    await home.update_room("room-1", name="Corridor")
    await home.update_group("grp-1", name="Chandelier")
    assert _sent(device) == {"old_name": "Lamp", "new_name": "Night lamp"}
    assert _sent(room) == {"old_name": "Hall", "new_name": "Corridor"}
    assert _sent(group) == {"old_name": "Lamps", "new_name": "Chandelier"}


@pytest.mark.asyncio
async def test_move_and_delete_device(api):
    move = api.put(f"{USER}/devices/dev-1/room").respond(json=OK)
    delete = api.delete(f"{USER}/devices/dev-1").respond(json=OK)
    await home.move_device("dev-1", "room-2")
    await home.delete_device("dev-1")
    assert _sent(move) == {"room": "room-2"}
    assert delete.called


@pytest.mark.asyncio
async def test_rooms(api):
    create = api.post(f"{USER}/rooms").respond(
        json={**OK, "room_id": "room-3", "household": {"address": "Secret"}}
    )
    update = api.put(f"{USER}/rooms/room-1").respond(json=OK)
    delete = api.delete(f"{USER}/rooms/room-1").respond(json=OK)
    created = json.loads(await home.create_room("Cellar", "hh-1"))
    assert created == {"room_id": "room-3", "household": {}}
    assert _sent(create) == {
        "name": "Cellar",
        "devices": [],
        "multidevices": [],
        "household_id": "hh-1",
    }
    # Only the devices change: the name is sent as it was.
    await home.update_room("room-1", device_ids=[])
    assert _sent(update) == {"name": "Hall", "devices": []}
    await home.delete_room("room-1")
    assert delete.called


@pytest.mark.asyncio
async def test_rooms_have_their_home(api):
    # Non-empty rooms come with the devices, empty ones from another request.
    first = api.get(f"{USER}/households/hh-1/rooms").respond(
        json={**OK, "rooms": [{"id": "room-2", "name": "Attic"}]}
    )
    second = api.get(f"{USER}/households/hh-2/rooms").respond(500)
    rooms = json.loads(await home.list_rooms())
    assert rooms == [
        {
            "id": "room-1",
            "name": "Hall",
            "devices": ["dev-1"],
            "household_id": "hh-2",
            "household_name": "Dacha",
        },
        {
            "id": "room-2",
            "name": "Attic",
            "devices": [],
            "household_id": "hh-1",
            "household_name": "Home",
        },
    ]
    assert not second.called
    # That request is not known to work: the list must do without it.
    first.respond(404)
    rooms = json.loads(await home.list_rooms())
    assert [r["household_id"] for r in rooms] == ["hh-2", None]


@pytest.mark.asyncio
async def test_rooms_of_a_single_home(web_login, respx_mock):
    respx_mock.get(f"{web.QUASAR}/m/v3/user/devices").respond(
        json={**OK, "households": [{"id": "hh-1", "name": "Home"}]}
    )
    respx_mock.get(f"{USER}/rooms").respond(
        json={**OK, "rooms": [{"id": "room-2", "name": "Attic"}]}
    )
    (room,) = json.loads(await home.list_rooms())
    assert room["household_id"] == "hh-1"


@pytest.mark.asyncio
@pytest.mark.parametrize("shown", [True, False])
async def test_create_group_finds_the_id(api, monkeypatch, shown):
    async def no_sleep(_seconds):
        pass

    monkeypatch.setattr(home.asyncio, "sleep", no_sleep)
    # A group of the same name in the same home, and one in another home.
    old = {"id": "grp-1", "name": "Lights", "item_type": "group"}
    created = {**old, "id": "grp-2"}
    groups = [old]

    def devices(_request):
        homes = [
            {"id": "hh-1", "name": "Home", "all": groups},
            {"id": "hh-2", "name": "Dacha", "all": [{**old, "id": "grp-3"}]},
        ]
        return Response(200, json={**OK, "households": homes})

    def create(_request):
        if shown:
            groups.append(created)
        return Response(200, json=OK)

    api.get(f"{web.QUASAR}/m/v3/user/devices").mock(side_effect=devices)
    api.post(f"{USER}/groups").mock(side_effect=create)
    result = json.loads(await home.create_group("Lights", "hh-1", ["dev-1"]))
    assert result["id"] == ("grp-2" if shown else None)
    assert ("warning" in result) is not shown


@pytest.mark.asyncio
async def test_groups(api, monkeypatch):
    async def no_sleep(_seconds):
        pass

    monkeypatch.setattr(home.asyncio, "sleep", no_sleep)
    create = api.post(f"{USER}/groups").respond(json=OK)
    update = api.put(f"{USER}/groups/grp-1").respond(json=OK)
    delete = api.delete(f"{USER}/groups/grp-1").respond(json=OK)
    await home.create_group("Lights", "hh-1", ["dev-1", "dev-2", "dev-1"])
    assert _sent(create) == {
        "name": "Lights",
        "devices": ["dev-1", "dev-2"],
        "household_id": "hh-1",
    }
    # The home is the one the group is in, not the first one.
    await home.update_group("grp-1", device_ids=["dev-2"])
    assert _sent(update) == {
        "name": "Lamps",
        "devices": ["dev-2"],
        "household_id": "hh-2",
    }
    await home.delete_group("grp-1")
    assert delete.called


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "call",
    [
        lambda: home.rename_device("dev-1", "  "),
        lambda: home.rename_device("dev-9", "New"),
        lambda: home.rename_device("grp-1", "New"),
        lambda: home.update_group("dev-1", name="New"),
        lambda: home.update_group("grp-1"),
        lambda: home.update_group("grp-1", device_ids=[]),
        lambda: home.create_group("Lights", "hh-1", []),
        lambda: home.update_room("room-1"),
        lambda: home.update_room("room-9", name="New"),
        lambda: home.delete_room("a/b"),
        lambda: home.delete_device(".."),
    ],
)
async def test_bad_arguments_change_nothing(api, call):
    with pytest.raises(YandexIotError):
        await call()
    methods = {
        call.request.method
        for call in api.calls
        if str(call.request.url).startswith(web.QUASAR)
    }
    assert methods <= {"GET"}


@pytest.mark.asyncio
async def test_skills(api):
    api.get(f"{USER}/skills").respond(
        json={**OK, "skills": [{}] * 9, "user_skills": [{"skill_id": "s-1"}]}
    )
    discovery = api.post(
        f"{web.QUASAR}/m/v3/user/skills/s-1/discovery"
    ).respond(json={**OK, "new_devices": 1})
    unbind = api.post(f"{USER}/skills/s-1/unbind").respond(json=OK)
    assert json.loads(await home.list_skills()) == [{"skill_id": "s-1"}]
    refreshed = json.loads(await home.refresh_skill_devices("s-1"))
    assert refreshed == {"new_devices": 1}
    assert discovery.called
    await home.disconnect_skill("s-1")
    await home.disconnect_skill("s-1", delete_devices=True)
    urls = [str(c.request.url) for c in unbind.calls]
    assert urls[0].endswith("/unbind?save_devices=true")
    assert urls[1].endswith("/unbind")
