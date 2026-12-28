"""Alarm clocks of Yandex Stations, through the API of the Yandex web app.

The request format follows AlexxIT/YandexStation (MIT),
``core/yandex_quasar.py`` and ``calendar.py``.
"""

from __future__ import annotations

import json
import re
from datetime import date as Date
from datetime import timedelta
from typing import Annotated, Any, Literal

from pydantic import Field

from . import web
from ._app import DESTRUCTIVE, READ_ONLY, YandexIotError, check_id, mcp

ALARMS = "https://rpc.alice.yandex.ru/gproxy"
HEADERS = {
    "accept": "application/json",
    "origin": "https://yandex.ru",
    "x-ya-app-type": "iot-app",
    "x-ya-application": '{"app_id":"unknown","uuid":"unknown","lang":"ru"}',
}
# A hub, a camera and headphones: they have quasar_info but no alarms.
NOT_SPEAKERS = {"saturn", "mike", "cherry"}

Weekday = Literal[
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
    "Sunday",
]
Days = Annotated[
    list[Weekday] | None,
    Field(description="Repeat on these weekdays; not together with date"),
]
OneDate = Annotated[
    str,
    Field(description="Ring once, YYYY-MM-DD; not together with days"),
]


async def _speakers() -> list[dict]:
    return [
        item
        for item in await web.home_items()
        if (item.get("quasar_info") or {}).get("device_id")
        and item["quasar_info"].get("platform") not in NOT_SPEAKERS
        and not item.get("sharing_info")  # of somebody else's home
        and item.get("capabilities")  # TVs and modules have none
    ]


async def _speaker(device_id: str) -> dict:
    check_id("device_id", device_id)
    speakers = await _speakers()
    for speaker in speakers:
        if speaker.get("id") == device_id:
            return speaker
    known = {s.get("id"): s.get("name") for s in speakers}
    raise YandexIotError(
        f"{device_id} is not a speaker with alarms; speakers: "
        f"{json.dumps(known, ensure_ascii=False)}"
    )


async def _call(method: str, body: dict) -> dict:
    return await web.request("POST", f"{ALARMS}/{method}", body, headers=HEADERS)


async def _alarms(speakers: list[dict]) -> dict:
    """Alarms of these speakers, with smart home IDs instead of station IDs."""
    if not speakers:
        return {"alarms": [], "failed_devices": []}
    by_station = {s["quasar_info"]["device_id"]: s for s in speakers}
    payload = await _call("get_alarms", {"device_ids": list(by_station)})
    alarms = []
    for alarm in payload.get("alarms") or []:
        speaker = by_station.get(alarm.get("device_id"), {})
        alarms.append(
            {
                **alarm,
                "device_id": speaker.get("id"),
                "device_name": speaker.get("name"),
            }
        )
    failed = [
        by_station.get(station, {}).get("name", station)
        for station in payload.get("failed_device_ids") or []
    ]
    return {"alarms": alarms, "failed_devices": failed}


def _timing(time: str, days: list[str] | None, date: str) -> dict[str, Any]:
    """The alarm fields for the arguments that were given."""
    fields: dict[str, Any] = {}
    if time:
        match = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", time.strip())
        if not match:
            raise YandexIotError(f"time must be HH:MM, not {time!r}")
        fields["time"] = f"{int(match[1]):02}:{match[2]}"
    if days is not None and date:
        raise YandexIotError("give either days or date, not both")
    if days is not None:
        if not days:
            raise YandexIotError("days is empty; for a single day use date")
        fields["recurring"] = {"days_of_week": list(dict.fromkeys(days))}
    if date:
        try:
            day = Date.fromisoformat(date)
        except ValueError:
            raise YandexIotError(
                f"date must be YYYY-MM-DD, not {date!r}"
            ) from None
        # The speaker may be in a zone where it is still yesterday.
        if day < Date.today() - timedelta(days=1):
            raise YandexIotError(f"{date} is in the past")
        fields["date"] = day.isoformat()
    return fields


async def _result(speaker: dict) -> str:
    """The alarms after a change: the API confirms it with HTTP 200 only."""
    try:
        now = await _alarms([speaker])
    except YandexIotError as exc:
        now = {"warning": f"done, but reading the alarms back failed: {exc}"}
    else:
        if now["failed_devices"]:
            now["warning"] = (
                "done, but the alarms could not be read back; do not repeat "
                "the change, check list_alarms later"
            )
    return json.dumps(now, ensure_ascii=False)


@mcp.tool(annotations=READ_ONLY)
async def list_alarms(
    device_id: Annotated[
        str, Field(description="Only this speaker; empty: all")
    ] = "",
) -> str:
    """List alarm clocks of Yandex Stations (time is local to the speaker).

    device_id: speaker ID from list_devices.
    """
    speakers = [await _speaker(device_id)] if device_id else await _speakers()
    return json.dumps(await _alarms(speakers), ensure_ascii=False)


@mcp.tool(annotations=DESTRUCTIVE)
async def create_alarm(
    device_id: str,
    time: Annotated[str, Field(description="Speaker's local time, HH:MM")],
    days: Days = None,
    date: OneDate = "",
) -> str:
    """Set an alarm on a Yandex Station: weekly (days) or once (date).

    Returns all alarms of the speaker. device_id: from list_devices.
    """
    fields = _timing(time, days, date)
    if "time" not in fields or not {"recurring", "date"} & set(fields):
        raise YandexIotError("give the time and either days or date")
    speaker = await _speaker(device_id)
    alarm = {
        "alarm_id": "",
        "enabled": True,
        "device_id": speaker["quasar_info"]["device_id"],
        **fields,
    }
    await _call(
        "create_alarm", {"alarm": alarm, "device_type": speaker.get("type")}
    )
    return await _result(speaker)


async def _find(speaker: dict, alarm_id: str) -> dict:
    found = await _alarms([speaker])
    for alarm in found["alarms"]:
        if alarm.get("alarm_id") == alarm_id:
            return alarm
    if found["failed_devices"]:
        raise YandexIotError(
            "the alarms of this speaker cannot be read now, nothing was "
            "changed; is it online?"
        )
    raise YandexIotError(
        f"no alarm {alarm_id!r} on this speaker; it has: "
        f"{json.dumps(found, ensure_ascii=False)}"
    )


@mcp.tool(annotations=DESTRUCTIVE)
async def update_alarm(
    device_id: str,
    alarm_id: str,
    time: Annotated[
        str, Field(description="Speaker's local time, HH:MM; empty: keep")
    ] = "",
    days: Days = None,
    date: OneDate = "",
    enabled: Annotated[
        bool | None, Field(description="Switch on or off; omit to keep")
    ] = None,
) -> str:
    """Change an alarm; what is not given stays. Returns the speaker's alarms.

    device_id, alarm_id: from list_alarms.
    """
    fields = _timing(time, days, date)
    if enabled is not None:
        fields["enabled"] = enabled
    if not fields:
        raise YandexIotError("nothing to change")
    speaker = await _speaker(device_id)
    alarm = await _find(speaker, alarm_id)
    del alarm["device_name"]
    if "date" in fields:
        alarm.pop("recurring", None)
    if "recurring" in fields:
        alarm.pop("date", None)
    alarm |= fields
    alarm["device_id"] = speaker["quasar_info"]["device_id"]
    await _call(
        "change_alarm", {"alarm": alarm, "device_type": speaker.get("type")}
    )
    return await _result(speaker)


@mcp.tool(annotations=DESTRUCTIVE)
async def delete_alarm(device_id: str, alarm_id: str) -> str:
    """Delete an alarm. Returns the alarms the speaker still has.

    device_id, alarm_id: from list_alarms.
    """
    speaker = await _speaker(device_id)
    await _find(speaker, alarm_id)
    await _call(
        "cancel_alarms",
        {
            "device_alarm_ids": [
                {
                    "alarm_id": alarm_id,
                    "device_id": speaker["quasar_info"]["device_id"],
                }
            ]
        },
    )
    return await _result(speaker)
