"""Scenario tools of the web API: read in full, edit, schedule, history."""

from __future__ import annotations

import asyncio
import functools
import json
import os
import re
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone, tzinfo
from typing import Annotated, Any, Literal
from zoneinfo import ZoneInfo

from pydantic import Field

from . import web
from ._app import DESTRUCTIVE, READ_ONLY, YandexIotError, check_id, mcp

TIMETABLE = "scenario.trigger.timetable"
WEEKDAYS = [
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
]
Weekday = Literal[
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
]
DAY = 24 * 60 * 60

# What the web app sends when it saves a scenario.
BODY_FIELDS = (
    "name",
    "icon",
    "triggers",
    "steps",
    "effective_time",
    "settings",
    "custom_data",
    "notifications",
    "archivation_policy",
    "activation_policy",
    "scoped_household_id",
)
# What a save must leave alone; compared before and after it.
CHECKED_FIELDS = (
    "name",
    "icon",
    "effective_time",
    "settings",
    "favorite",
    "household_ids",
)

Timezone = Annotated[
    str,
    Field(
        description="IANA time zone of the home, e.g. Europe/Moscow; empty: "
        "YANDEX_IOT_TIMEZONE, else the zone of the computer"
    ),
]
LocalTime = Annotated[str, Field(description="Local time, HH:MM")]

# A save replaces the scenario as a whole, so two edits at the same time
# would undo each other: the tools that write take turns. A started edit runs
# to its end even if the client gives up waiting, or it would be left half done.
_editing = asyncio.Lock()
_running: set[asyncio.Task] = set()  # asyncio itself keeps no reference


def _one_at_a_time(tool):
    @functools.wraps(tool)
    async def wrapper(*args, **kwargs):
        lock = _editing
        await lock.acquire()
        task = asyncio.create_task(tool(*args, **kwargs))
        _running.add(task)

        def done(_task):
            _running.discard(task)
            lock.release()

        task.add_done_callback(done)
        return await asyncio.shield(task)

    return wrapper


# --- time -------------------------------------------------------------------


def _zone(name: str) -> tzinfo | None:
    """The time zone to use; None stands for the zone of the computer."""
    name = name or os.environ.get("YANDEX_IOT_TIMEZONE", "").strip()
    if not name:
        return None
    try:
        return ZoneInfo(name)
    except (OSError, ValueError, LookupError):
        raise YandexIotError(
            f"unknown time zone {name!r}; use an IANA name such as "
            "Europe/Moscow"
        ) from None


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _utc_offset(zone: tzinfo | None) -> int:
    offset = _now().astimezone(zone).utcoffset() or timedelta()
    return int(offset.total_seconds())


def _parse_time(value: str) -> int:
    """HH:MM as seconds from midnight."""
    match = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", value.strip())
    if not match:
        raise YandexIotError(f"time must be HH:MM (00:00-23:59), not {value!r}")
    return int(match[1]) * 3600 + int(match[2]) * 60


def _format_time(seconds: int) -> str:
    text = f"{seconds // 3600:02}:{seconds % 3600 // 60:02}"
    return f"{text}:{seconds % 60:02}" if seconds % 60 else text


def _parse_date(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise YandexIotError(
            f"date must be YYYY-MM-DD, not {value!r}"
        ) from None


def _shift(seconds: int, days: list[str], by: int) -> tuple[int, list[str]]:
    """Move a weekly time by some seconds; the weekdays move along."""
    day_shift, seconds = divmod(seconds + by, DAY)
    indexes = sorted((WEEKDAYS.index(d) + day_shift) % 7 for d in set(days))
    return seconds, [WEEKDAYS[i] for i in indexes]


def _to_utc(at: datetime) -> datetime:
    return at.astimezone(timezone.utc)


def _parse_utc(value: Any) -> datetime | None:
    # Python 3.10 reads neither "Z" nor an arbitrary number of decimals.
    match = re.fullmatch(
        r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.\d+)?(?:Z|\+00:00)", str(value)
    )
    if not match:
        return None
    return datetime.fromisoformat(match[1]).replace(tzinfo=timezone.utc)


# --- the scenario body ------------------------------------------------------


def _trigger_body(trigger: dict) -> dict:
    """A trigger as the API takes it, from what it returns.

    In a response the fields are repeated outside of "trigger", a sensor
    trigger holds the whole device instead of its ID, and a weekly one repeats
    the time and the weekdays next to "condition".
    """
    inner = trigger.get("trigger")
    if not isinstance(inner, dict):
        inner = trigger
    value = inner.get("value")
    if isinstance(value, dict) and isinstance(value.get("device"), dict):
        value = {
            "device_id": value["device"].get("id"),
            **{
                key: value[key]
                for key in ("property_type", "instance", "condition")
                if key in value
            },
        }
    if (
        inner.get("type") == TIMETABLE
        and isinstance(value, dict)
        and value.get("condition")
    ):
        value = {
            key: item
            for key, item in value.items()
            if key not in ("time_offset", "days_of_week")
        }
    body: dict[str, Any] = {
        "trigger": {"type": inner.get("type"), "value": value}
    }
    if trigger.get("filters") is not None:
        body["filters"] = trigger["filters"]
    return body


def _scenario_body(scenario: dict) -> dict:
    body = {
        key: scenario[key]
        for key in BODY_FIELDS
        if scenario.get(key) is not None
    }
    body["triggers"] = [
        _trigger_body(t) for t in scenario.get("triggers") or []
    ]
    return body


def _condition(trigger: dict) -> tuple[str | None, dict]:
    """Type and value of a timetable condition; (None, {}) for other triggers."""
    inner = _trigger_body(trigger)["trigger"]
    value = inner["value"]
    if inner["type"] != TIMETABLE or not isinstance(value, dict):
        return None, {}
    condition = value.get("condition") or {}
    return condition.get("type"), condition.get("value") or {}


def _is_weekly(trigger: dict) -> bool:
    kind, value = _condition(trigger)
    return kind == "specific_time" and isinstance(
        value.get("time_offset"), int
    )


def _local_schedule(trigger: dict, offset: int) -> tuple[int, list[str]]:
    _, value = _condition(trigger)
    return _shift(value["time_offset"], value.get("days_of_week") or [], offset)


def _describe_schedule(triggers: list[dict], zone: tzinfo | None) -> list[dict]:
    schedule = []
    for index, trigger in enumerate(triggers):
        kind, value = _condition(trigger)
        if kind is None:
            continue
        item: dict[str, Any] = {"trigger_index": index, "type": kind}
        if _is_weekly(trigger):
            seconds, days = _local_schedule(trigger, _utc_offset(zone))
            item |= {"time": _format_time(seconds), "days": days}
        else:
            item["value"] = value
        schedule.append(item)
    return schedule


# --- reading and saving -----------------------------------------------------


async def _get(scenario_id: str) -> dict:
    check_id("scenario_id", scenario_id)
    payload = await web.request("GET", f"/m/v4/user/scenarios/{scenario_id}/edit")
    scenario = payload.get("scenario")
    if not isinstance(scenario, dict):
        raise YandexIotError(f"no scenario {scenario_id} in the response")
    return scenario


def _unordered(triggers: list[dict]) -> list[str]:
    """For comparing: Yandex returns the triggers in an order of its own."""
    return sorted(json.dumps(trigger, sort_keys=True) for trigger in triggers)


async def _save(
    scenario_id: str, before: dict, body: dict
) -> tuple[dict | None, list[str]]:
    """Save a scenario; return it as read afterwards and what went wrong.

    Every save, even one that changes nothing, brings back the launches that
    were cancelled.
    """
    await web.request("PUT", f"/m/v4/user/scenarios/{scenario_id}", body)
    warnings = []
    after = None
    try:
        after = await _get(scenario_id)
        active = before.get("is_active")
        if active is not None and after.get("is_active") != active:
            await _set_active(scenario_id, active)
    except YandexIotError as exc:
        return after, [f"saved, but the check of the result failed: {exc}"]
    for key in CHECKED_FIELDS:
        wanted = (body if key in BODY_FIELDS else before).get(key)
        if (after.get(key) or None) != (wanted or None):
            warnings.append(f"{key} differs after the save; check it")
    if _unordered(_scenario_body(after)["triggers"]) != _unordered(
        body["triggers"]
    ):
        warnings.append("triggers differ from what was sent; check them")
    if len(after.get("steps") or []) != len(body.get("steps") or []):
        warnings.append("the number of steps differs; check them")
    return after, warnings


async def _set_active(scenario_id: str, active: bool) -> None:
    await web.request(
        "POST",
        f"/m/user/scenarios/{scenario_id}/activation",
        {"is_active": active},
    )


async def _launches(scenario_id: str) -> list[dict]:
    """Planned launches, the nearest first, with the time parsed as "at".

    Yandex lists only the nearest launch of each scenario.
    """
    payload = await web.request("GET", "/m/user/scenarios")
    launches = []
    for launch in payload.get("onetime_scenarios") or []:
        if scenario_id and launch.get("scenario_id") != scenario_id:
            continue
        if "CANCEL" in str(launch.get("status")).upper():
            continue
        at = _parse_utc(launch.get("scheduled_time"))
        launches.append({**launch, "at": at})
    far = datetime.max.replace(tzinfo=timezone.utc)
    return sorted(launches, key=lambda item: item["at"] or far)


async def _cancel(launch_id: str, scenario_id: str) -> None:
    """Cancel the next launch of a trigger, listed or not.

    The ID belongs to the trigger, so its launch a week later has the same.
    """
    check_id("launch_id", launch_id)
    await web.request(
        "DELETE",
        f"/m/user/launches/{launch_id}",
        params={"scenario_id": scenario_id},
    )


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


# --- tools ------------------------------------------------------------------


@mcp.tool(annotations=READ_ONLY)
async def get_scenario(scenario_id: str, timezone: Timezone = "") -> str:
    """Get a scenario in full: triggers, steps, settings, is_active, homes.

    "schedule" repeats the timetable triggers in local time; time_offset in
    "triggers" is seconds from midnight UTC.
    scenario_id: ID from list_scenarios.
    """
    zone = _zone(timezone)
    scenario = await _get(scenario_id)
    schedule = _describe_schedule(scenario.get("triggers") or [], zone)
    return _dump({**scenario, "schedule": schedule})


@mcp.tool(annotations=DESTRUCTIVE)
@_one_at_a_time
async def set_scenario_schedule(
    scenario_id: str,
    time: Annotated[
        str, Field(description="Local time, HH:MM; empty: keep")
    ] = "",
    days: Annotated[
        list[Weekday] | None,
        Field(description="Local weekdays; omit to keep them"),
    ] = None,
    trigger_index: Annotated[
        int | None,
        Field(
            description="Which trigger, if several have a time: the index "
            "from the latest answer, a save may reorder them"
        ),
    ] = None,
    add: Annotated[
        bool, Field(description="Add a trigger instead of changing one")
    ] = False,
    timezone: Timezone = "",
) -> str:
    """Change when a scenario runs every week: the time, the weekdays or both.

    All other triggers, steps and settings stay as they are. For one day
    only, use reschedule_scenario_once.
    scenario_id: ID from list_scenarios.
    """
    zone = _zone(timezone)
    offset = _utc_offset(zone)
    if days is not None and not days:
        raise YandexIotError(
            "days is empty; to stop a scenario use set_scenario_active"
        )
    seconds = _parse_time(time) if time else None
    if seconds is None and days is None:
        raise YandexIotError("give time, days or both")
    scenario = await _get(scenario_id)
    body = _scenario_body(scenario)
    triggers = body["triggers"]
    weekly = [i for i, t in enumerate(triggers) if _is_weekly(t)]
    if add:
        if seconds is None or days is None:
            raise YandexIotError("a new trigger needs both time and days")
        utc_seconds, utc_days = _shift(seconds, list(days), -offset)
        triggers.append(
            _timetable(
                "specific_time",
                {"time_offset": utc_seconds, "days_of_week": utc_days},
            )
        )
    else:
        if trigger_index is None and len(weekly) == 1:
            trigger_index = weekly[0]
        if trigger_index not in weekly:
            known = _describe_schedule(triggers, zone)
            raise YandexIotError(
                "give the trigger_index of a specific_time trigger, or "
                f"add=true for a new one; the schedule now: {_dump(known)}"
            )
        old_seconds, old_days = _local_schedule(triggers[trigger_index], offset)
        utc_seconds, utc_days = _shift(
            old_seconds if seconds is None else seconds,
            old_days if days is None else list(days),
            -offset,
        )
        value = triggers[trigger_index]["trigger"]["value"]
        condition = value["condition"]
        triggers[trigger_index]["trigger"]["value"] = {
            **value,
            "condition": {
                **condition,
                "value": {
                    **condition["value"],
                    "time_offset": utc_seconds,
                    "days_of_week": utc_days,
                },
            },
        }
    after, warnings = await _save(scenario_id, scenario, body)
    return _dump(
        {
            # From what was read: the order of the triggers may have changed.
            "schedule": _describe_schedule(after.get("triggers") or [], zone)
            if after
            else None,
            "utc_offset_hours": offset / 3600,
            "is_active": scenario.get("is_active"),
            "warnings": warnings,
        }
    )


def _timetable(kind: str, value: dict) -> dict:
    return {
        "trigger": {
            "type": TIMETABLE,
            "value": {"condition": {"type": kind, "value": value}},
        }
    }


def _date_value(at: datetime) -> dict:
    """The calendar_recurrence fields for a local time, without the home.

    "hour" is in the time zone of the home, unlike in a weekly trigger.
    """
    return {
        "second": "0",
        "minute": str(at.minute),
        "hour": str(at.hour),
        "day_of_month": str(at.day),
        "month": str(at.month),
        "day_of_week": "*",
    }


def _runs_at(trigger: dict, at: datetime, zone: tzinfo | None) -> bool:
    """Whether a trigger has a launch at this time, cancelled or not."""
    kind, value = _condition(trigger)
    if _is_weekly(trigger):
        utc = _to_utc(at)
        return (
            value["time_offset"] == utc.hour * 3600 + utc.minute * 60
            and WEEKDAYS[utc.weekday()] in (value.get("days_of_week") or [])
        )
    if kind == "calendar_recurrence":
        wanted = _date_value(at.astimezone(zone))
        return all(str(value.get(k)) == v for k, v in wanted.items())
    return False


async def _nearest(scenario_id: str) -> dict | None:
    for launch in await _launches(scenario_id):
        if launch.get("id") and launch["at"] and launch["at"] > _now():
            return launch
    return None


async def _wait_for_nearest(
    scenario_id: str, expected: Callable[[datetime], bool]
) -> None:
    """Wait until the time of the nearest launch is as expected."""
    for attempt in range(3):
        if attempt:
            await asyncio.sleep(2)  # the list may lag behind a change
        launch = await _nearest(scenario_id)
        if launch and expected(launch["at"]):
            return
    found = f"at {launch['at'].isoformat()}" if launch else "missing"
    raise YandexIotError(f"the nearest planned launch is {found}")


async def _cancel_while(
    scenario_id: str, unwanted: Callable[[datetime], bool]
) -> tuple[list[dict], dict | None]:
    """Cancel launches from the nearest on; return them and the next one."""
    cancelled: list[dict] = []
    for _ in range(30):
        launch = await _nearest(scenario_id)
        # An ID alone is not enough: the next launch of a trigger has the same.
        if launch and any(
            (item["id"], item["at"]) == (launch["id"], launch["at"])
            for item in cancelled
        ):
            await asyncio.sleep(2)  # the list lags behind
            continue
        if launch is None or not unwanted(launch["at"]):
            return cancelled, launch
        await _cancel(str(launch["id"]), scenario_id)
        cancelled.append(launch)
    raise YandexIotError("there are too many launches to cancel")


class _Move:
    """Moves the nearest launch of a scenario.

    Only the nearest launch is listed, and every save brings all cancelled
    ones back, so a save alone could revive a launch unseen, such as the
    original of a launch that is moved twice. Hence the steps:

    1. Cancel the old launch. Now the list shows the one that really comes
       after it: whatever else is before that one had been cancelled.
    2. Save the scenario unchanged. Everything cancelled is back; cancel it
       again up to the launch of step 1 to learn the IDs.
    3. Save with the new trigger and cancel the same launches by their IDs.
    """

    def __init__(self, scenario_id: str, scenario: dict, old: datetime):
        self.scenario_id = scenario_id
        self.scenario = scenario
        self.old = old
        self.touched = False
        self.dropped: list[dict] | None = None  # of step 2, with the old one
        self.next: datetime | None = None

    async def _save(self, body: dict) -> list[str]:
        _, warnings = await _save(self.scenario_id, self.scenario, body)
        return warnings

    async def run(self, body: dict, new: datetime) -> list[str]:
        await _wait_for_nearest(self.scenario_id, lambda at: at == self.old)
        self.touched = True
        _, launch = await _cancel_while(
            self.scenario_id, lambda at: at <= self.old
        )
        self.next = launch["at"] if launch else None
        await self._save(_scenario_body(self.scenario))
        await _wait_for_nearest(self.scenario_id, lambda at: at <= self.old)
        dropped, _ = await _cancel_while(
            self.scenario_id, lambda at: self.next is None or at < self.next
        )
        if not any(launch["at"] == self.old for launch in dropped):
            raise YandexIotError("the old launch did not come back to the list")
        self.dropped = dropped
        kept = {launch["id"] for launch in dropped if launch["at"] == new}
        if any(launch["at"] > new and launch["id"] in kept for launch in dropped):
            raise YandexIotError(
                "a cancelled launch at the new time and a later one belong to "
                "the same trigger, and Yandex cannot cancel only the later one"
            )
        warnings = await self._save(body)
        first = min(new, dropped[0]["at"])
        await _wait_for_nearest(self.scenario_id, lambda at: at == first)
        for launch in dropped:
            if launch["at"] != new:
                await _cancel(str(launch["id"]), self.scenario_id)
        nearest = min(new, self.next or new)
        await _wait_for_nearest(self.scenario_id, lambda at: at == nearest)
        return warnings

    async def undo(self) -> str:
        """Put everything back; return what went wrong, if anything."""
        if not self.touched:
            return ""
        try:
            problems = await self._save(_scenario_body(self.scenario))
            await _wait_for_nearest(
                self.scenario_id, lambda at: at <= self.old
            )
            if self.dropped is None:
                await _cancel_while(
                    self.scenario_id, lambda at: at < self.old
                )
                problems.append(
                    "the old launch is planned again, but so is any later "
                    "launch that had been cancelled"
                )
            for launch in self.dropped or []:
                if launch["at"] != self.old:
                    await _cancel(str(launch["id"]), self.scenario_id)
            await _wait_for_nearest(
                self.scenario_id, lambda at: at == self.old
            )
        except YandexIotError as exc:
            problems = [
                f"{exc}. The old launch may be cancelled; any edit of the "
                "scenario brings all cancelled launches back"
            ]
        return "; ".join(problems)


def _household(scenario: dict, household_id: str) -> str:
    if household_id:
        return check_id("household_id", household_id)
    homes = scenario.get("household_ids") or []
    scoped = scenario.get("scoped_household_id")
    if scoped:
        return scoped
    if len(homes) != 1:
        raise YandexIotError(
            "the scenario is not tied to one home; give household_id "
            "(see list_households)"
        )
    return homes[0]


@mcp.tool(annotations=DESTRUCTIVE)
@_one_at_a_time
async def reschedule_scenario_once(
    scenario_id: str,
    time: LocalTime,
    date: Annotated[
        str, Field(description="YYYY-MM-DD; empty: the day of the launch")
    ] = "",
    launch_id: Annotated[
        str,
        Field(
            description="From list_scenario_launches, to be sure which launch "
            "is moved; empty: the nearest"
        ),
    ] = "",
    household_id: Annotated[
        str, Field(description="Only if the scenario has several homes")
    ] = "",
    timezone: Timezone = "",
) -> str:
    """Move the nearest planned launch to another time; the schedule stays.

    Adds a trigger for that date and cancels the planned launch. Yandex brings
    a cancelled launch back whenever the scenario is saved, so any edit before
    the old time makes the old launch run too; see "note" in the answer.
    The added trigger would fire again every year: once "cleanup_after" has
    passed (the old and the new time, for a launch moved twice also the first
    one), call remove_scenario_date_trigger with
    the arguments given in "cleanup".
    scenario_id: ID from list_scenarios.
    """
    zone = _zone(timezone)
    seconds = _parse_time(time)
    day = _parse_date(date) if date else None
    scenario = await _get(scenario_id)
    launch = await _nearest(scenario_id)
    if not launch or (launch_id and launch.get("id") != launch_id):
        raise YandexIotError(
            "no such planned launch; only the nearest one of a scenario can "
            "be moved, see list_scenario_launches (a scenario that is "
            "switched off has none)"
        )
    old = launch["at"]
    day = day or old.astimezone(zone).date()
    local = datetime(day.year, day.month, day.day) + timedelta(seconds=seconds)
    # A naive time is taken as the time of the computer, as zone=None means.
    # Launches are compared in UTC: a local time can be ambiguous.
    new_utc = _to_utc(local.replace(tzinfo=zone) if zone else local)
    new = new_utc.astimezone(zone)
    if new_utc <= _now():
        raise YandexIotError(f"{new.isoformat()} is in the past")
    if new_utc == old:
        raise YandexIotError(f"the launch is already at {new.isoformat()}")

    body = _scenario_body(scenario)
    cleanup = None
    # Moving back to a time the scenario has a trigger for: a save revives
    # that launch, and one more trigger would make it run twice.
    exists = any(_runs_at(t, new_utc, zone) for t in body["triggers"])
    if not exists:
        value = _date_value(new)
        value["household_id"] = _household(scenario, household_id)
        body["triggers"].append(_timetable("calendar_recurrence", value))
        cleanup = {
            "scenario_id": scenario_id,
            "month": new.month,
            "day": new.day,
            "time": f"{new:%H:%M}",
        }
    move = _Move(scenario_id, scenario, old)
    try:
        warnings = await move.run(body, new_utc)
    except YandexIotError as exc:
        problems = await move.undo()
        if not problems:
            raise YandexIotError(
                f"The launch was not moved to {new.isoformat()}: {exc}. The "
                "scenario is as it was, and the old launch is planned."
            ) from exc
        hint = (
            " If the trigger for the date is still there, "
            f"remove_scenario_date_trigger takes: {_dump(cleanup)}"
            if cleanup
            else ""
        )
        raise YandexIotError(
            f"The launch was not moved to {new.isoformat()}: {exc}. Putting "
            f"the scenario back was not a full success: {problems}. Check "
            f"get_scenario and list_scenario_launches.{hint}"
        ) from exc
    if exists:
        warnings.append(
            "the scenario already had a trigger for the new time, so none was "
            "added and there is nothing new to clean up"
        )
    # Not only the old launch: when it had been moved before, its original too.
    last = max(launch["at"] for launch in move.dropped or [{"at": old}])
    note = (
        f"Any edit of the scenario before {last.astimezone(zone).isoformat()} "
        "brings back the launch that was moved away."
    )
    if move.next:
        following = move.next.astimezone(zone).isoformat()
        note += (
            f" If a launch after {following} had been cancelled, it is "
            "planned again."
        )
        if move.next < new_utc:
            warnings.append(
                f"another launch comes before the new one, at {following}; "
                "Yandex lists only the nearest, so the new one could not be "
                "checked"
            )
    return _dump(
        {
            "moved_from": old.astimezone(zone).isoformat(),
            "moved_to": new.isoformat(),
            "cleanup": cleanup,
            "cleanup_after": max(last, new_utc).astimezone(zone).isoformat()
            if cleanup
            else None,
            "note": note,
            "warnings": warnings,
        }
    )


@mcp.tool(annotations=DESTRUCTIVE)
@_one_at_a_time
async def remove_scenario_date_trigger(
    scenario_id: str,
    month: Annotated[int, Field(ge=1, le=12)],
    day: Annotated[int, Field(ge=1, le=31)],
    time: LocalTime,
) -> str:
    """Remove the date trigger that reschedule_scenario_once added.

    Call it after "cleanup_after", when all the times are over: before the
    new time it drops the moved launch, before the old time it brings the old
    launch back. Other triggers stay.
    """
    seconds = _parse_time(time)
    wanted = {
        "hour": str(seconds // 3600),
        "minute": str(seconds % 3600 // 60),
        "day_of_month": str(day),
        "month": str(month),
    }
    scenario = await _get(scenario_id)
    body = _scenario_body(scenario)
    keep = []
    dates = []
    for trigger in body["triggers"]:
        kind, value = _condition(trigger)
        if kind == "calendar_recurrence":
            dates.append(value)
            if all(str(value.get(k)) == v for k, v in wanted.items()):
                continue
        keep.append(trigger)
    if len(keep) == len(body["triggers"]):
        raise YandexIotError(
            f"no such date trigger; the scenario has: {_dump(dates)}"
        )
    removed = len(body["triggers"]) - len(keep)
    body["triggers"] = keep
    _, warnings = await _save(scenario_id, scenario, body)
    return _dump({"removed": removed, "warnings": warnings})


@mcp.tool(annotations=DESTRUCTIVE)
@_one_at_a_time
async def set_scenario_active(scenario_id: str, active: bool) -> str:
    """Switch a scenario on or off without deleting it.

    Switching it on may bring back a launch that was cancelled.
    scenario_id: ID from list_scenarios.
    """
    check_id("scenario_id", scenario_id)
    await _set_active(scenario_id, active)
    return _dump({"scenario_id": scenario_id, "is_active": active})


def _checked_fields(fields: dict) -> dict:
    unknown = sorted(set(fields) - set(BODY_FIELDS))
    if unknown:
        raise YandexIotError(
            f"unknown scenario fields {unknown}; allowed: {list(BODY_FIELDS)}"
        )
    for key in ("triggers", "steps"):
        value = fields.get(key, [])
        if not isinstance(value, list) or not all(
            isinstance(item, dict) for item in value
        ):
            raise YandexIotError(f"{key} must be a list of objects")
    return fields


async def _validate(body: dict) -> str:
    await web.request(
        "POST", "/m/v3/user/scenarios/validate", {"scenario": body}
    )
    return _dump({"valid": True, "saved": False, "scenario": body})


@mcp.tool(annotations=DESTRUCTIVE)
async def create_scenario(
    scenario: dict[str, Any],
    dry_run: Annotated[
        bool, Field(description="Only validate, save nothing")
    ] = False,
) -> str:
    """Create a scenario. Copy the format from get_scenario of a similar one.

    scenario: name, icon, triggers, steps and optionally settings,
    effective_time. A trigger is {"trigger": {"type", "value"}}, e.g. type
    scenario.trigger.voice with the phrase as the value. For a schedule, set
    any specific_time here and then call set_scenario_schedule.
    """
    body = _scenario_body(_checked_fields(scenario))
    missing = [k for k in ("name", "triggers", "steps") if not body.get(k)]
    if missing:
        raise YandexIotError(f"the scenario needs {missing}")
    if dry_run:
        return await _validate(body)
    payload = await web.request("POST", "/m/v4/user/scenarios", body)
    return _dump({"scenario_id": payload.get("scenario_id")})


@mcp.tool(annotations=DESTRUCTIVE)
@_one_at_a_time
async def update_scenario(
    scenario_id: str,
    changes: dict[str, Any],
    dry_run: Annotated[
        bool, Field(description="Only validate, save nothing")
    ] = False,
) -> str:
    """Change fields of a scenario; fields that are not given stay.

    changes: any of name, icon, triggers, steps, settings, effective_time in
    the format of get_scenario. A list replaces the old one as a whole, so
    include the items to keep. To change the time, use set_scenario_schedule.
    scenario_id: ID from list_scenarios.
    """
    if not _checked_fields(changes):
        raise YandexIotError("changes is empty")
    before = await _get(scenario_id)
    body = _scenario_body({**before, **changes})
    if dry_run:
        return await _validate(body)
    _, warnings = await _save(scenario_id, before, body)
    return _dump(
        {
            "scenario_id": scenario_id,
            "changed": sorted(changes),
            "warnings": warnings,
        }
    )


@mcp.tool(annotations=DESTRUCTIVE)
@_one_at_a_time
async def delete_scenario(scenario_id: str) -> str:
    """Delete a scenario for good. To pause it, use set_scenario_active.

    scenario_id: ID from list_scenarios.
    """
    check_id("scenario_id", scenario_id)
    await web.request("DELETE", f"/m/user/scenarios/{scenario_id}")
    return _dump({"deleted": scenario_id})


@mcp.tool(annotations=READ_ONLY)
async def list_scenario_launches(
    scenario_id: Annotated[
        str, Field(description="Only this scenario; empty: all")
    ] = "",
    timezone: Timezone = "",
) -> str:
    """List planned launches in local time: only the nearest of each scenario.

    Later launches of the same scenario, even on the same day, are not shown.
    """
    zone = _zone(timezone)
    if scenario_id:
        check_id("scenario_id", scenario_id)
    result = []
    for launch in await _launches(scenario_id):
        at = launch.pop("at")
        if at:
            launch["local_time"] = at.astimezone(zone).isoformat()
        result.append(launch)
    return _dump(result)


@mcp.tool(annotations=DESTRUCTIVE)
@_one_at_a_time
async def cancel_scenario_launch(launch_id: str, scenario_id: str) -> str:
    """Cancel one planned launch; the schedule itself stays.

    Any edit of the scenario before that time brings the launch back.
    launch_id, scenario_id: from list_scenario_launches.
    """
    check_id("scenario_id", scenario_id)
    await _cancel(launch_id, scenario_id)
    return _dump({"cancelled": launch_id})


@mcp.tool(annotations=READ_ONLY)
async def get_scenario_history(
    scenario_id: Annotated[
        str, Field(description="Only this scenario; empty: all")
    ] = "",
    launch_id: Annotated[
        str, Field(description="Details of one launch from the history")
    ] = "",
    limit: Annotated[int, Field(ge=1, le=200)] = 20,
) -> str:
    """Past launches of scenarios: time (UTC), status and what started them."""
    if launch_id:
        check_id("launch_id", launch_id)
        path = f"/m/v4/user/scenarios/launches/{launch_id}"
    elif scenario_id:
        check_id("scenario_id", scenario_id)
        path = f"/m/v3/user/scenarios/{scenario_id}/history"
    else:
        path = "/m/user/scenarios/history"
    payload = await web.request("GET", path)
    return _dump(
        {
            key: value[:limit]
            if isinstance(value, list) and not launch_id
            else value
            for key, value in payload.items()
            if key not in ("status", "request_id")
        }
    )
