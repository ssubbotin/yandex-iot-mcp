import asyncio
import copy
import json
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx
import pytest
from httpx import Response

from yandex_iot_mcp import scenarios, web
from yandex_iot_mcp._app import YandexIotError

EDIT = f"{web.QUASAR}/m/v4/user/scenarios/scn-1/edit"
SAVE = f"{web.QUASAR}/m/v4/user/scenarios/scn-1"
LIST = f"{web.QUASAR}/m/user/scenarios"
NOW = datetime(2030, 1, 7, 4, 0, tzinfo=timezone.utc)  # Monday, 07:00 Moscow


@pytest.fixture(autouse=True)
def _clock(monkeypatch):
    real_sleep = asyncio.sleep

    async def no_sleep(_seconds):
        await real_sleep(0)

    monkeypatch.setattr(scenarios, "_now", lambda: NOW)
    monkeypatch.setattr(scenarios.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(scenarios, "_editing", asyncio.Lock())


def _weekly(offset, days, **extra):
    """A timetable trigger the way the API returns it."""
    value = {
        "condition": {
            "type": "specific_time",
            "value": {"time_offset": offset, "days_of_week": days},
        },
        "time_offset": offset,
        "days_of_week": days,
    }
    trigger = {"type": scenarios.TIMETABLE, "value": value}
    return {"trigger": trigger, **trigger, **extra}


SENSOR_VALUE = {
    "device": {"id": "dev-1", "name": "Sensor", "room": "Hall"},
    "property_type": "devices.properties.event",
    "instance": "motion",
    "condition": {"values": ["detected"]},
}
SENSOR = {
    "trigger": {"type": "scenario.trigger.property", "value": SENSOR_VALUE},
    "type": "scenario.trigger.property",
    "value": SENSOR_VALUE,
    "filters": [{"type": "time", "value": {"from": 1, "to": 2}}],
}
SENSOR_BODY = {
    "trigger": {
        "type": "scenario.trigger.property",
        "value": {
            "device_id": "dev-1",
            "property_type": "devices.properties.event",
            "instance": "motion",
            "condition": {"values": ["detected"]},
        },
    },
    "filters": SENSOR["filters"],
}
SCENARIO = {
    "id": "scn-1",
    "name": "Morning",
    "icon": "home",
    # 09:00 in Moscow
    "triggers": [SENSOR, _weekly(6 * 3600, ["monday", "tuesday"])],
    "steps": [{"type": "scenarios.steps.delay", "parameters": {"delay_ms": 5}}],
    "settings": {"continue_execution_after_error": True},
    "effective_time": {"start": 0, "end": 3600},
    "is_active": True,
    "favorite": True,
    "household_ids": ["hh-1"],
}


class FakeScenario:
    """The scenario on the server, with launches that follow its triggers.

    As seen on a real account: only the nearest launch is listed, a launch ID
    belongs to the trigger and stays the same, a hidden launch can be
    cancelled, and any save brings the cancelled ones back.
    """

    def __init__(self, router, scenario=SCENARIO, zone="Europe/Moscow"):
        self.scenario = copy.deepcopy(scenario)
        self.zone = ZoneInfo(zone)
        self.saved = []
        self.cancelled = []  # (launch ID, time)
        self.on_save = None
        self.ids = {}
        router.get(EDIT).mock(side_effect=self._read)
        self.put = router.put(SAVE)
        self.put.mock(side_effect=self._save)
        router.get(LIST).mock(side_effect=self._list)
        self.cancel = router.delete(
            url__startswith=f"{web.QUASAR}/m/user/launches/"
        )
        self.cancel.mock(side_effect=self._cancel)
        self.activation = router.post(f"{LIST}/scn-1/activation").respond(
            json={"status": "ok"}
        )

    def _read(self, _request):
        return Response(200, json={"status": "ok", "scenario": self.scenario})

    def _save(self, request):
        body = json.loads(request.content)
        self.saved.append(copy.deepcopy(body))
        # A save replaces the scenario as a whole: what is not sent is lost.
        kept = {
            key: value
            for key, value in self.scenario.items()
            if key not in scenarios.BODY_FIELDS
        }
        triggers = [self._returned(t) for t in body["triggers"]]
        # The timetable comes first, whatever the order was.
        triggers.sort(key=lambda t: t["type"] != scenarios.TIMETABLE)
        self.scenario = {**kept, **body, "triggers": triggers}
        self.cancelled = []
        if self.on_save:
            self.on_save(self)
        return Response(200, json={"status": "ok"})

    @staticmethod
    def _returned(trigger):
        inner = copy.deepcopy(trigger["trigger"])
        if inner["type"] == scenarios.TIMETABLE:
            condition = inner["value"]["condition"]
            if condition["type"] == "specific_time":
                inner["value"].update(condition["value"])
        return {**trigger, "trigger": inner, **inner}

    def _times(self, trigger):
        condition = trigger["value"]["condition"]
        value = condition["value"]
        for day in range(14):
            if condition["type"] == "specific_time":
                at = NOW.replace(hour=0) + timedelta(
                    days=day, seconds=value["time_offset"]
                )
                if scenarios.WEEKDAYS[at.weekday()] in value["days_of_week"]:
                    yield at
        if condition["type"] == "calendar_recurrence":
            yield datetime(
                2030,
                *(
                    int(value[key])
                    for key in ("month", "day_of_month", "hour", "minute")
                ),
                tzinfo=self.zone,
            ).astimezone(timezone.utc)

    def launches(self):
        """All launches to come, also those the API does not show."""
        result = []
        for trigger in self.scenario["triggers"]:
            if trigger["type"] != scenarios.TIMETABLE:
                continue
            key = json.dumps(trigger["value"]["condition"], sort_keys=True)
            number = self.ids.setdefault(key, len(self.ids) + 1)
            launch_id = f"scn-1_timetable_{number}_cron"
            result += [
                (at, launch_id)
                for at in self._times(trigger)
                if at > scenarios._now()
                and (launch_id, at) not in self.cancelled
            ]
        return sorted(result)

    def local(self, count):
        return [
            f"{at.astimezone(self.zone):%a %H:%M}"
            for at, _ in self.launches()[:count]
        ]

    def _cancel(self, request):
        assert request.url.params["scenario_id"] == "scn-1"
        wanted = request.url.path.rsplit("/", 1)[1]
        at = next((a for a, i in self.launches() if i == wanted), None)
        if at is None:
            return Response(404, json={"status": "error", "code": "NO_LAUNCH"})
        self.cancelled.append((wanted, at))
        return Response(200, json={"status": "ok"})

    def _list(self, _request):
        launches = [
            {
                "id": launch_id,
                "scenario_id": "scn-1",
                "scheduled_time": f"{at:%Y-%m-%dT%H:%M:%SZ}",
                "status": "SCHEDULED",
            }
            for at, launch_id in self.launches()[:1]
        ]
        launches.append({"id": "other", "scenario_id": "scn-2"})
        return Response(
            200, json={"status": "ok", "onetime_scenarios": launches}
        )


def _condition(body, index):
    return body["triggers"][index]["trigger"]["value"]["condition"]["value"]


@pytest.mark.asyncio
async def test_get_scenario_shows_local_schedule(web_login, respx_mock):
    FakeScenario(respx_mock)
    result = json.loads(await scenarios.get_scenario("scn-1"))
    assert result["schedule"] == [
        {
            "trigger_index": 1,
            "type": "specific_time",
            "time": "09:00",
            "days": ["monday", "tuesday"],
        }
    ]
    assert result["steps"] == SCENARIO["steps"]


@pytest.mark.asyncio
async def test_schedule_change_keeps_everything_else(web_login, respx_mock):
    fake = FakeScenario(respx_mock)
    result = json.loads(
        await scenarios.set_scenario_schedule("scn-1", time="10:30")
    )
    # The other order of the triggers is no reason to warn, but it counts for
    # the index.
    assert result["warnings"] == []
    assert result["schedule"] == [
        {
            "trigger_index": 0,
            "type": "specific_time",
            "time": "10:30",
            "days": ["monday", "tuesday"],
        }
    ]
    (body,) = fake.saved
    assert body["triggers"][0] == SENSOR_BODY
    assert _condition(body, 1) == {
        "time_offset": 7 * 3600 + 1800,
        "days_of_week": ["monday", "tuesday"],
    }
    assert set(body["triggers"][1]) == {"trigger"}
    # Not the copies of the old time next to the condition.
    assert set(body["triggers"][1]["trigger"]["value"]) == {"condition"}
    for key in ("name", "icon", "steps", "settings", "effective_time"):
        assert body[key] == SCENARIO[key]
    assert not set(body) & {"id", "is_active", "favorite", "household_ids"}


@pytest.mark.parametrize(
    ("zone", "local", "days", "offset", "utc_days"),
    [
        # Early morning east of UTC is the day before in UTC.
        ("Europe/Moscow", "01:15", ["monday"], 22.25, ["sunday"]),
        ("Europe/Moscow", "03:00", ["monday"], 0, ["monday"]),
        # Late evening west of UTC is the day after in UTC.
        ("America/New_York", "20:00", ["sunday"], 1, ["monday"]),
        ("Asia/Kolkata", "05:00", ["monday", "friday"], 23.5, None),
    ],
)
@pytest.mark.asyncio
async def test_weekdays_move_with_the_time(
    web_login, respx_mock, zone, local, days, offset, utc_days
):
    fake = FakeScenario(respx_mock)
    result = json.loads(
        await scenarios.set_scenario_schedule(
            "scn-1", time=local, days=days, timezone=zone
        )
    )
    assert _condition(fake.saved[0], 1) == {
        "time_offset": offset * 3600,
        "days_of_week": utc_days or ["thursday", "sunday"],
    }
    assert result["schedule"][0]["time"] == local
    assert result["schedule"][0]["days"] == days


@pytest.mark.asyncio
async def test_time_change_across_midnight_keeps_local_days(
    web_login, respx_mock
):
    fake = FakeScenario(respx_mock)
    await scenarios.set_scenario_schedule("scn-1", time="02:00")
    assert _condition(fake.saved[0], 1) == {
        "time_offset": 23 * 3600,
        "days_of_week": ["monday", "sunday"],
    }


@pytest.mark.asyncio
async def test_several_schedules_need_an_index(web_login, respx_mock):
    scenario = copy.deepcopy(SCENARIO)
    scenario["triggers"].append(_weekly(0, ["friday"]))
    fake = FakeScenario(respx_mock, scenario)
    with pytest.raises(YandexIotError, match="trigger_index"):
        await scenarios.set_scenario_schedule("scn-1", time="10:00")
    with pytest.raises(YandexIotError, match="trigger_index"):
        await scenarios.set_scenario_schedule(
            "scn-1", time="10:00", trigger_index=0
        )
    assert not fake.saved
    await scenarios.set_scenario_schedule(
        "scn-1", time="10:00", trigger_index=2
    )
    assert _condition(fake.saved[0], 1)["time_offset"] == 6 * 3600
    assert _condition(fake.saved[0], 2)["time_offset"] == 7 * 3600


@pytest.mark.asyncio
async def test_add_a_schedule(web_login, respx_mock):
    fake = FakeScenario(respx_mock)
    await scenarios.set_scenario_schedule(
        "scn-1", time="12:00", days=["sunday"], add=True
    )
    assert len(fake.saved[0]["triggers"]) == 3
    assert _condition(fake.saved[0], 2) == {
        "time_offset": 9 * 3600,
        "days_of_week": ["sunday"],
    }


@pytest.mark.parametrize(
    "arguments",
    [
        {},
        {"time": "24:00"},
        {"time": "9"},
        {"days": []},
        {"time": "10:00", "add": True},
        {"time": "10:00", "timezone": "Mars/Base"},
        {"time": "10:00", "timezone": "../etc"},
    ],
)
@pytest.mark.asyncio
async def test_bad_schedule_arguments(web_login, respx_mock, arguments):
    fake = FakeScenario(respx_mock)
    with pytest.raises(YandexIotError):
        await scenarios.set_scenario_schedule("scn-1", **arguments)
    assert not fake.saved


@pytest.mark.asyncio
async def test_a_save_does_not_switch_the_scenario_on(web_login, respx_mock):
    fake = FakeScenario(respx_mock, {**SCENARIO, "is_active": False})
    fake.on_save = lambda f: f.scenario.update(is_active=True)
    await scenarios.set_scenario_schedule("scn-1", time="10:00")
    assert json.loads(fake.activation.calls[0].request.content) == {
        "is_active": False
    }


@pytest.mark.asyncio
async def test_a_field_lost_in_a_save_is_reported(web_login, respx_mock):
    fake = FakeScenario(respx_mock)
    fake.on_save = lambda f: f.scenario.update(household_ids=[])
    result = json.loads(
        await scenarios.set_scenario_schedule("scn-1", time="10:00")
    )
    assert result["warnings"] == ["household_ids differs after the save; check it"]
    fake.on_save = lambda f: f.scenario["triggers"].pop()
    result = json.loads(
        await scenarios.set_scenario_schedule("scn-1", time="11:00")
    )
    assert "triggers differ" in result["warnings"][-1]


def _with(*triggers):
    """The scenario with more triggers."""
    return {**SCENARIO, "triggers": [*SCENARIO["triggers"], *triggers]}


async def _reschedule(time, **arguments):
    return json.loads(
        await scenarios.reschedule_scenario_once("scn-1", time, **arguments)
    )


@pytest.mark.asyncio
async def test_reschedule_once_to_a_later_time(web_login, respx_mock):
    fake = FakeScenario(respx_mock)
    assert fake.local(2) == ["Mon 09:00", "Tue 09:00"]
    result = await _reschedule("10:00")
    assert "before 2030-01-07T09:00:00+03:00" in result.pop("note")
    assert result == {
        "moved_from": "2030-01-07T09:00:00+03:00",
        "moved_to": "2030-01-07T10:00:00+03:00",
        "cleanup": {
            "scenario_id": "scn-1",
            "month": 1,
            "day": 7,
            "time": "10:00",
        },
        "cleanup_after": "2030-01-07T10:00:00+03:00",
        "warnings": [],
    }
    assert fake.local(2) == ["Mon 10:00", "Tue 09:00"]
    body = fake.saved[-1]
    assert SENSOR_BODY in body["triggers"]
    assert _condition(body, -1) == {
        "second": "0",
        "minute": "0",
        "hour": "10",
        "day_of_month": "7",
        "month": "1",
        "day_of_week": "*",
        "household_id": "hh-1",
    }

    removed = json.loads(
        await scenarios.remove_scenario_date_trigger(**result["cleanup"])
    )
    assert removed == {"removed": 1, "warnings": []}
    assert len(fake.saved[-1]["triggers"]) == 2


@pytest.mark.asyncio
async def test_reschedule_once_to_an_earlier_time(web_login, respx_mock):
    fake = FakeScenario(respx_mock)
    result = await _reschedule("08:00")
    assert result["warnings"] == []
    # Removing the trigger before that time would bring the old launch back.
    assert result["cleanup_after"] == "2030-01-07T09:00:00+03:00"
    assert fake.local(2) == ["Mon 08:00", "Tue 09:00"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "times",
    [
        ("10:00", "11:00"),
        ("10:00", "08:00"),
        ("08:00", "07:30"),
        ("08:00", "08:30"),
        ("08:00", "10:00"),
        ("10:00", "11:00", "10:00"),
        ("10:00", "09:00"),
        ("08:00", "09:00"),
        ("10:00", "08:00", "11:00", "07:30"),
    ],
)
async def test_moving_again_leaves_one_launch(web_login, respx_mock, times):
    # Each save brings back the launches that earlier moves cancelled.
    fake = FakeScenario(respx_mock)
    for time in times:
        await _reschedule(time)
        assert fake.local(2) == [f"Mon {time}", "Tue 09:00"]


@pytest.mark.asyncio
async def test_cleanup_waits_for_the_original_of_a_launch_moved_twice(
    web_login, respx_mock, monkeypatch
):
    fake = FakeScenario(respx_mock)
    await _reschedule("08:00")
    result = await _reschedule("07:30")
    assert result["cleanup_after"] == "2030-01-07T09:00:00+03:00"
    assert "before 2030-01-07T09:00:00+03:00" in result["note"]
    later = datetime.fromisoformat(result["cleanup_after"])
    monkeypatch.setattr(scenarios, "_now", lambda: later)
    await scenarios.remove_scenario_date_trigger(**result["cleanup"])
    assert fake.local(1) == ["Tue 09:00"]


@pytest.mark.asyncio
async def test_a_move_ends_even_if_the_client_gives_up(web_login, respx_mock):
    fake = FakeScenario(respx_mock)
    call = asyncio.create_task(_reschedule("10:00"))
    while not fake.cancel.calls:
        await asyncio.sleep(0)
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
    # The next edit waits for the move to end.
    await scenarios.set_scenario_active("scn-1", True)
    assert fake.local(2) == ["Mon 10:00", "Tue 09:00"]


@pytest.mark.asyncio
async def test_moving_back_when_only_the_wrong_launch_can_be_cancelled(
    web_login, respx_mock
):
    fake = FakeScenario(respx_mock)
    ((_, launch_id),) = fake.launches()[:1]
    await scenarios.cancel_scenario_launch(launch_id, "scn-1")
    with pytest.raises(YandexIotError, match="same trigger.*is planned"):
        await _reschedule("09:00", date="2030-01-07")
    assert fake.local(1) == ["Tue 09:00"]
    assert fake.launches()[0][0].day == 8


@pytest.mark.asyncio
async def test_a_failure_before_the_state_is_known_is_not_called_undone(
    web_login, respx_mock
):
    fake = FakeScenario(respx_mock)

    def lost(request):
        fake._cancel(request)
        fake.cancel.mock(side_effect=fake._cancel)
        raise httpx.ReadTimeout("late")

    fake.cancel.mock(side_effect=lost)
    with pytest.raises(YandexIotError, match="any later launch that had been"):
        await _reschedule("10:00")
    assert fake.local(2) == ["Mon 09:00", "Tue 09:00"]


@pytest.mark.asyncio
async def test_moving_back_adds_no_trigger(web_login, respx_mock):
    fake = FakeScenario(respx_mock)
    await _reschedule("10:00")
    result = await _reschedule("09:00")
    assert result["cleanup"] is None
    assert "already had a trigger" in result["warnings"][0]
    assert len(fake.saved[-1]["triggers"]) == 3


@pytest.mark.asyncio
async def test_moving_to_before_a_cancelled_launch_of_the_same_trigger(
    web_login, respx_mock
):
    fake = FakeScenario(respx_mock)
    ((_, launch_id),) = fake.launches()[:1]
    await scenarios.cancel_scenario_launch(launch_id, "scn-1")
    await _reschedule("08:00", date="2030-01-07")  # Tuesday's launch
    assert fake.local(2) == ["Mon 08:00", "Mon 09:00"]
    assert fake.launches()[1][0].day == 14


@pytest.mark.asyncio
async def test_a_launch_between_the_old_and_the_new_time(web_login, respx_mock):
    other = _weekly(7 * 3600, ["monday"])  # 10:00
    fake = FakeScenario(respx_mock, _with(other))
    result = await _reschedule("11:00")
    assert fake.local(3) == ["Mon 10:00", "Mon 11:00", "Tue 09:00"]
    (warning,) = result["warnings"]
    assert "2030-01-07T10:00:00+03:00" in warning


@pytest.mark.asyncio
@pytest.mark.parametrize("time", ["08:00", "10:00"])
async def test_the_old_launch_is_kept_without_a_new_one(
    web_login, respx_mock, time
):
    fake = FakeScenario(respx_mock, zone="Asia/Tokyo")  # plans another time
    with pytest.raises(YandexIotError, match="the old launch is planned"):
        await _reschedule(time)
    assert len(fake.saved[-1]["triggers"]) == 2
    assert [at.hour for at, _ in fake.launches()[:2]] == [6, 6]


@pytest.mark.asyncio
@pytest.mark.parametrize("first", ["08:00", "10:00"])
async def test_undoing_a_move_cancels_again_what_was_cancelled(
    web_login, respx_mock, first
):
    fake = FakeScenario(respx_mock)
    await _reschedule(first)
    fake.on_save = lambda f: f.scenario["triggers"].__setitem__(
        slice(None),
        [
            t
            for t in f.scenario["triggers"]
            if '"hour": "11"' not in json.dumps(t)
        ],
    )
    with pytest.raises(YandexIotError, match="the old launch is planned"):
        await _reschedule("11:00")
    assert fake.local(2) == [f"Mon {first}", "Tue 09:00"]


@pytest.mark.asyncio
async def test_a_list_that_lags_behind(web_login, respx_mock):
    # Every change shows up only in the second list after it.
    fake = FakeScenario(respx_mock)
    ((_, launch_id),) = fake.launches()[:1]
    await scenarios.cancel_scenario_launch(launch_id, "scn-1")
    shown = [fake.launches()[0]]

    def lagging_list(request):
        now = fake.launches()
        real, fake.launches = fake.launches, lambda: [shown[0]]
        answer = fake._list(request)
        fake.launches = real
        shown[0] = now[0]
        return answer

    respx_mock.get(LIST).mock(side_effect=lagging_list)
    await _reschedule("08:00", date="2030-01-07")  # Tuesday's launch
    assert fake.local(1) == ["Mon 08:00"]
    assert fake.launches()[1][0].day == 14


@pytest.mark.asyncio
async def test_reschedule_into_the_repeated_hour(
    web_login, respx_mock, monkeypatch
):
    now = datetime(2030, 10, 26, 20, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(scenarios, "_now", lambda: now)
    old = scenarios._timetable(
        "calendar_recurrence",
        {"hour": "9", "minute": "0", "day_of_month": "27", "month": "10"},
    )
    scenario = {**SCENARIO, "triggers": [FakeScenario._returned(old)]}
    fake = FakeScenario(respx_mock, scenario, zone="Europe/Berlin")
    await _reschedule("02:30", timezone="Europe/Berlin")
    assert fake.local(2) == ["Sun 02:30"]


@pytest.mark.asyncio
async def test_lost_answer_to_the_save_tells_how_to_clean_up(
    web_login, respx_mock
):
    fake = FakeScenario(respx_mock)
    fake.put.mock(side_effect=httpx.ReadTimeout("late"))
    with pytest.raises(YandexIotError) as error:
        await _reschedule("10:00")
    assert "The old launch may be cancelled" in str(error.value)
    assert "remove_scenario_date_trigger takes" in str(error.value)


@pytest.mark.asyncio
async def test_parallel_edits_do_not_undo_each_other(web_login, respx_mock):
    # In the order of the server, so that the indexes stay the same.
    triggers = [SCENARIO["triggers"][1], _weekly(0, ["friday"]), SENSOR]
    fake = FakeScenario(respx_mock, {**SCENARIO, "triggers": triggers})
    results = await asyncio.gather(
        scenarios.set_scenario_schedule("scn-1", "10:00", trigger_index=0),
        scenarios.set_scenario_schedule("scn-1", "11:00", trigger_index=1),
    )
    assert [json.loads(r)["warnings"] for r in results] == [[], []]
    assert _condition(fake.saved[-1], 0)["time_offset"] == 7 * 3600
    assert _condition(fake.saved[-1], 1)["time_offset"] == 8 * 3600


@pytest.mark.asyncio
async def test_failed_cancel_puts_the_scenario_back(web_login, respx_mock):
    fake = FakeScenario(respx_mock)
    fake.cancel.mock(
        return_value=Response(400, json={"status": "error", "code": "GONE"})
    )
    with pytest.raises(YandexIotError, match="GONE.*old launch is planned"):
        await _reschedule("10:00")
    assert len(fake.saved[-1]["triggers"]) == 2
    assert fake.local(2) == ["Mon 09:00", "Tue 09:00"]


@pytest.mark.parametrize(
    "arguments",
    [
        {"time": "06:00"},  # in the past
        {"time": "09:00"},  # the same time
        {"time": "10:00", "launch_id": "nope"},
        {"time": "10:00", "date": "tomorrow"},
    ],
)
@pytest.mark.asyncio
async def test_bad_reschedule_changes_nothing(web_login, respx_mock, arguments):
    fake = FakeScenario(respx_mock)
    with pytest.raises(YandexIotError):
        await scenarios.reschedule_scenario_once("scn-1", **arguments)
    assert not fake.saved
    assert not fake.cancel.calls


@pytest.mark.asyncio
async def test_two_launches_at_the_same_time_move_as_one(
    web_login, respx_mock
):
    fake = FakeScenario(respx_mock, _with(_weekly(6 * 3600, ["monday"])))
    await _reschedule("10:00")
    assert fake.local(2) == ["Mon 10:00", "Tue 09:00"]


@pytest.mark.asyncio
async def test_reschedule_needs_one_home(web_login, respx_mock):
    fake = FakeScenario(respx_mock, {**SCENARIO, "household_ids": ["a", "b"]})
    with pytest.raises(YandexIotError, match="household_id"):
        await scenarios.reschedule_scenario_once("scn-1", "10:00")
    await scenarios.reschedule_scenario_once(
        "scn-1", "10:00", household_id="b"
    )
    assert _condition(fake.saved[-1], -1)["household_id"] == "b"


@pytest.mark.asyncio
async def test_remove_date_trigger_keeps_other_dates(web_login, respx_mock):
    scenario = copy.deepcopy(SCENARIO)
    birthday = scenarios._timetable(
        "calendar_recurrence",
        {"hour": "10", "minute": "0", "day_of_month": "9", "month": "5"},
    )
    scenario["triggers"].append(birthday)
    fake = FakeScenario(respx_mock, scenario)
    with pytest.raises(YandexIotError, match="no such date trigger"):
        await scenarios.remove_scenario_date_trigger("scn-1", 1, 7, "10:00")
    assert not fake.saved


@pytest.mark.asyncio
async def test_update_scenario_merges(web_login, respx_mock):
    fake = FakeScenario(respx_mock)
    result = json.loads(
        await scenarios.update_scenario(
            "scn-1", {"name": "Evening", "effective_time": None}
        )
    )
    assert result["warnings"] == []
    (body,) = fake.saved
    assert body["name"] == "Evening"
    assert "effective_time" not in body
    assert body["triggers"][0] == SENSOR_BODY
    with pytest.raises(YandexIotError, match="unknown scenario fields"):
        await scenarios.update_scenario("scn-1", {"is_active": False})
    with pytest.raises(YandexIotError, match="list of objects"):
        await scenarios.update_scenario("scn-1", {"steps": "none"})


@pytest.mark.asyncio
async def test_dry_run_saves_nothing(web_login, respx_mock):
    fake = FakeScenario(respx_mock)
    validate = respx_mock.post(
        f"{web.QUASAR}/m/v3/user/scenarios/validate"
    ).respond(json={"status": "ok"})
    await scenarios.update_scenario("scn-1", {"name": "New"}, dry_run=True)
    sent = json.loads(validate.calls[0].request.content)
    assert sent["scenario"]["name"] == "New"
    validate.respond(json={"status": "error", "code": "BAD_NAME"})
    with pytest.raises(YandexIotError, match="BAD_NAME"):
        await scenarios.create_scenario(
            {k: SCENARIO[k] for k in ("name", "triggers", "steps")},
            dry_run=True,
        )
    assert not fake.saved


@pytest.mark.asyncio
async def test_create_and_delete(web_login, respx_mock):
    create = respx_mock.post(f"{web.QUASAR}/m/v4/user/scenarios").respond(
        json={"status": "ok", "scenario_id": "scn-9"}
    )
    delete = respx_mock.delete(f"{LIST}/scn-9").respond(json={"status": "ok"})
    fields = {k: SCENARIO[k] for k in ("name", "icon", "triggers", "steps")}
    result = json.loads(await scenarios.create_scenario(fields))
    assert result == {"scenario_id": "scn-9"}
    sent = json.loads(create.calls[0].request.content)
    assert sent["triggers"][0] == SENSOR_BODY
    with pytest.raises(YandexIotError, match="steps"):
        await scenarios.create_scenario({"name": "x", "triggers": [SENSOR]})
    await scenarios.delete_scenario("scn-9")
    assert delete.called
    with pytest.raises(YandexIotError, match="invalid scenario_id"):
        await scenarios.delete_scenario("..")


@pytest.mark.asyncio
async def test_launches_and_cancel(web_login, respx_mock):
    fake = FakeScenario(respx_mock)
    result = json.loads(await scenarios.list_scenario_launches("scn-1"))
    assert [i["local_time"] for i in result] == ["2030-01-07T09:00:00+03:00"]
    assert len(json.loads(await scenarios.list_scenario_launches())) == 2
    await scenarios.cancel_scenario_launch(result[0]["id"], "scn-1")
    assert fake.local(1) == ["Tue 09:00"]


@pytest.mark.asyncio
async def test_history(web_login, respx_mock):
    respx_mock.get(f"{LIST}/history").respond(
        json={"status": "ok", "scenarios": [{"id": str(i)} for i in range(5)]}
    )
    result = json.loads(await scenarios.get_scenario_history(limit=2))
    assert result == {"scenarios": [{"id": "0"}, {"id": "1"}]}
    one = respx_mock.get(
        f"{web.QUASAR}/m/v4/user/scenarios/launches/l-1"
    ).respond(json={"status": "ok", "launch": {"steps": [1, 2, 3]}})
    result = json.loads(
        await scenarios.get_scenario_history(launch_id="l-1", limit=1)
    )
    assert result == {"launch": {"steps": [1, 2, 3]}}
    assert one.called
