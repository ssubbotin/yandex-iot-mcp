"""Home layout of the web API: devices, rooms, groups and connected skills."""

from __future__ import annotations

import asyncio
import json
from typing import Annotated, Any

from pydantic import Field

from . import web
from ._app import DESTRUCTIVE, READ_ONLY, YandexIotError, check_id, mcp

# Where the home is. Responses carry it next to the home's name, and no tool
# needs it.
_LOCATION_KEYS = {
    "address",
    "geo",
    "latitude",
    "location",
    "longitude",
    "short_address",
}
_ENVELOPE = {"status", "request_id"}

DeviceIds = Annotated[
    list[str], Field(description="Device IDs from list_devices")
]
NewDeviceIds = Annotated[
    list[str] | None,
    Field(
        description="The full new list of device IDs (it replaces the old "
        "one); omit to keep"
    ),
]
NewName = Annotated[str, Field(description="New name; empty: keep")]


def _without_location(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: _without_location(item)
            for key, item in value.items()
            if key not in _LOCATION_KEYS
        }
    if isinstance(value, list):
        return [_without_location(item) for item in value]
    return value


def _dump(value: Any) -> str:
    return json.dumps(_without_location(value), ensure_ascii=False)


def _check_ids(device_ids: list[str]) -> list[str]:
    return [check_id("device_id", i) for i in dict.fromkeys(device_ids)]


def _check_name(name: str) -> str:
    if not name.strip():
        raise YandexIotError("the name is empty")
    return name.strip()


async def _item(kind: str, item_id: str) -> dict:
    """A device or a group by its ID."""
    check_id(f"{kind}_id", item_id)
    for item in await web.home_items():
        is_group = item.get("item_type") == "group"
        if item.get("id") == item_id and is_group == (kind == "group"):
            return item
    raise YandexIotError(f"no {kind} {item_id}")


async def _rename(kind: str, item_id: str, old: str, new: str) -> None:
    await web.request(
        "PUT",
        f"/m/user/{kind}s/{item_id}/name",
        {"old_name": old, "new_name": new},
    )


# --- devices ----------------------------------------------------------------


@mcp.tool(annotations=READ_ONLY)
async def get_device_configuration(device_id: str) -> str:
    """Get the settings of a device: home, room, hub, model, firmware.

    For its state use get_device. device_id: from list_devices.
    """
    check_id("device_id", device_id)
    payload = await web.request(
        "GET", f"/m/user/devices/{device_id}/configuration"
    )
    return _dump({k: v for k, v in payload.items() if k not in _ENVELOPE})


@mcp.tool(annotations=DESTRUCTIVE)
async def rename_device(device_id: str, name: str) -> str:
    """Rename a device; Alice will know it by the new name.

    Yandex accepts Russian letters and digits. device_id: from list_devices.
    """
    name = _check_name(name)
    device = await _item("device", device_id)
    await _rename("device", device_id, device.get("name", ""), name)
    return _dump({"id": device_id, "old_name": device.get("name"), "name": name})


@mcp.tool(annotations=DESTRUCTIVE)
async def move_device(device_id: str, room_id: str) -> str:
    """Move a device to another room.

    device_id: from list_devices; room_id: from list_rooms.
    """
    check_id("device_id", device_id)
    check_id("room_id", room_id)
    await web.request(
        "PUT", f"/m/user/devices/{device_id}/room", {"room": room_id}
    )
    return _dump({"id": device_id, "room_id": room_id})


@mcp.tool(annotations=DESTRUCTIVE)
async def delete_device(device_id: str) -> str:
    """Remove a device from the smart home. It must be set up again to return.

    device_id: from list_devices.
    """
    check_id("device_id", device_id)
    await web.request("DELETE", f"/m/user/devices/{device_id}")
    return _dump({"deleted": device_id})


# --- rooms ------------------------------------------------------------------


async def _rooms() -> list[dict]:
    payload = await web.request("GET", "/m/user/rooms")
    rooms = payload.get("rooms")
    if not isinstance(rooms, list):
        raise YandexIotError("the response has no list of rooms")
    return rooms


async def _homes_of_rooms(room_ids: set[str]) -> dict[str, dict]:
    """The home of each room by the room's ID, as far as it can be found."""
    homes = await web.homes()
    if len(homes) == 1:
        return dict.fromkeys(room_ids, homes[0])
    found = {
        room.get("id"): home
        for home in homes
        for room in home.get("rooms") or []
    }
    # The list of devices leaves out empty rooms. Another request has them,
    # but it is only known from the code of the web page: do without it if it
    # fails.
    for home in homes:
        if room_ids <= set(found):
            break
        try:
            payload = await web.request(
                "GET", f"/m/user/households/{home.get('id')}/rooms"
            )
        except YandexIotError:
            continue
        rooms = payload.get("rooms")
        for room in rooms if isinstance(rooms, list) else []:
            if isinstance(room, dict):
                found.setdefault(room.get("id"), home)
    return found


@mcp.tool(annotations=READ_ONLY)
async def list_rooms() -> str:
    """List all rooms with their IDs and homes, including empty rooms.

    Two homes may have rooms of the same name. household_id is null when the
    home of an empty room could not be found out.
    """
    rooms = await _rooms()
    homes = await _homes_of_rooms({str(room.get("id")) for room in rooms})
    return _dump(
        [
            {
                **room,
                "household_id": homes.get(room.get("id"), {}).get("id"),
                "household_name": homes.get(room.get("id"), {}).get("name"),
            }
            for room in rooms
        ]
    )


@mcp.tool(annotations=DESTRUCTIVE)
async def create_room(
    name: str, household_id: str, device_ids: DeviceIds | None = None
) -> str:
    """Create a room, optionally moving devices into it.

    household_id: from list_households.
    """
    body = {
        "name": _check_name(name),
        "devices": _check_ids(device_ids or []),
        "multidevices": [],
        "household_id": check_id("household_id", household_id),
    }
    payload = await web.request("POST", "/m/user/rooms", body)
    return _dump({k: v for k, v in payload.items() if k not in _ENVELOPE})


@mcp.tool(annotations=DESTRUCTIVE)
async def update_room(
    room_id: str, name: NewName = "", device_ids: NewDeviceIds = None
) -> str:
    """Rename a room or replace its list of devices.

    To move a single device, use move_device. room_id: from list_rooms.
    """
    check_id("room_id", room_id)
    if not name and device_ids is None:
        raise YandexIotError("give a name, device_ids or both")
    room = next((r for r in await _rooms() if r.get("id") == room_id), None)
    if room is None:
        raise YandexIotError(f"no room {room_id}")
    old_name = room.get("name", "")
    new_name = _check_name(name) if name else old_name
    if device_ids is None:
        await _rename("room", room_id, old_name, new_name)
    else:
        await web.request(
            "PUT",
            f"/m/user/rooms/{room_id}",
            {"name": new_name, "devices": _check_ids(device_ids)},
        )
    return _dump({"id": room_id, "old_name": old_name, "name": new_name})


@mcp.tool(annotations=DESTRUCTIVE)
async def delete_room(room_id: str) -> str:
    """Delete a room. To keep its devices in a room, move them out first.

    room_id: from list_rooms.
    """
    check_id("room_id", room_id)
    await web.request("DELETE", f"/m/user/rooms/{room_id}")
    return _dump({"deleted": room_id})


# --- groups -----------------------------------------------------------------


async def _group_ids(household_id: str, name: str) -> set[str]:
    return {
        item["id"]
        for item in await web.home_items()
        if item.get("item_type") == "group"
        and item.get("household_id") == household_id
        and item.get("name") == name
    }


@mcp.tool(annotations=DESTRUCTIVE)
async def create_group(
    name: str, household_id: str, device_ids: DeviceIds
) -> str:
    """Create a group of devices that are controlled together.

    household_id: from list_households.
    """
    if not device_ids:
        raise YandexIotError("a group needs devices")
    name = _check_name(name)
    body = {
        "name": name,
        "devices": _check_ids(device_ids),
        "household_id": check_id("household_id", household_id),
    }
    before = await _group_ids(household_id, name)
    await web.request("POST", "/m/user/groups", body)
    # The answer has no ID, so look for the group that was not there before.
    # From here on it exists: failing to find it is not an error.
    result: dict[str, Any] = {"id": None, "name": name}
    for attempt in range(3):
        if attempt:
            await asyncio.sleep(2)
        try:
            new = await _group_ids(household_id, name) - before
        except YandexIotError:
            continue
        if len(new) == 1:
            return _dump({**result, "id": new.pop()})
    return _dump(
        {
            **result,
            "warning": "the group was created, but its ID was not found; "
            "see list_groups",
        }
    )


@mcp.tool(annotations=DESTRUCTIVE)
async def update_group(
    group_id: str, name: NewName = "", device_ids: NewDeviceIds = None
) -> str:
    """Rename a group or replace its list of devices.

    group_id: from list_groups, which also shows the current devices.
    """
    if not name and device_ids is None:
        raise YandexIotError("give a name, device_ids or both")
    if device_ids is not None and not device_ids:
        raise YandexIotError("a group needs devices; see delete_group")
    group = await _item("group", group_id)
    old_name = group.get("name", "")
    new_name = _check_name(name) if name else old_name
    if device_ids is None:
        await _rename("group", group_id, old_name, new_name)
    else:
        await web.request(
            "PUT",
            f"/m/user/groups/{group_id}",
            {
                "name": new_name,
                "devices": _check_ids(device_ids),
                "household_id": group["household_id"],
            },
        )
    return _dump({"id": group_id, "old_name": old_name, "name": new_name})


@mcp.tool(annotations=DESTRUCTIVE)
async def delete_group(group_id: str) -> str:
    """Delete a group; its devices stay. group_id: from list_groups."""
    check_id("group_id", group_id)
    await web.request("DELETE", f"/m/user/groups/{group_id}")
    return _dump({"deleted": group_id})


# --- skills -----------------------------------------------------------------


@mcp.tool(annotations=READ_ONLY)
async def list_skills() -> str:
    """List the connected skills: the integrations that provide devices."""
    payload = await web.request("GET", "/m/user/skills")
    return _dump(payload.get("user_skills") or [])


@mcp.tool(annotations=DESTRUCTIVE)
async def refresh_skill_devices(skill_id: str) -> str:
    """Ask a skill for its devices again: finds new and changed ones.

    skill_id: from list_skills.
    """
    check_id("skill_id", skill_id)
    payload = await web.request(
        "POST", f"/m/v3/user/skills/{skill_id}/discovery", {}
    )
    return _dump({k: v for k, v in payload.items() if k not in _ENVELOPE})


@mcp.tool(annotations=DESTRUCTIVE)
async def disconnect_skill(
    skill_id: str,
    delete_devices: Annotated[
        bool, Field(description="Also delete the devices of the skill")
    ] = False,
) -> str:
    """Disconnect a skill from the account; its devices stop working.

    Connecting it again needs the Yandex app. skill_id: from list_skills.
    """
    check_id("skill_id", skill_id)
    # Without the parameter Yandex deletes the devices.
    params = None if delete_devices else {"save_devices": "true"}
    await web.request(
        "POST", f"/m/user/skills/{skill_id}/unbind", params=params
    )
    return _dump({"disconnected": skill_id, "devices_deleted": delete_devices})
