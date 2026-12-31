"""Tests against real Home Assistant code with a fake meter API."""

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
import re
from urllib.parse import parse_qs

from freezegun.api import FrozenDateTimeFactory
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
    AiohttpClientMockResponse,
)

from homeassistant.components.recorder import Recorder, get_instance
from homeassistant.components.recorder.models import StatisticData, StatisticMeanType, StatisticMetaData
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    statistics_during_period,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.util import dt as dt_util

from custom_components.manx_utilities.const import (
    BASE_URL,
    DOMAIN,
    STAT_COST,
    STAT_KWH,
)

VE_ID = "00000000-0000-4000-8000-00000000000a"
KWH_RESOURCE_ID = "00000000-0000-4000-8000-00000000000b"
COST_RESOURCE_ID = "00000000-0000-4000-8000-00000000000c"


def _meter(ve_id, name, kwh_id, cost_id, *, active=True, extra=()):
    """One virtual entity, the way the API lists it."""
    return {
        "veId": ve_id,
        "name": name,
        "active": active,
        "resources": [
            {"classifier": "electricity.consumption", "resourceId": kwh_id, "active": True},
            {"classifier": "electricity.consumption.cost", "resourceId": cost_id, "active": True},
            *extra,
        ],
    }

UTC = timezone.utc
NOW = datetime(2026, 12, 20, 12, 10, tzinfo=UTC)  # winter: local == UTC


class FakeMeter:
    """Serves half-hourly readings; `arrived_until` hides data not yet delivered."""

    def __init__(self, aioclient_mock: AiohttpClientMocker) -> None:
        self.arrived_until = NOW.replace(minute=0)  # slots starting before this exist
        self.kwh_per_slot = 0.5
        self.pence_per_slot = 15.0
        self.logins = 0
        self.fail_auth = False
        self.fail_server = False
        self.fail_tariff = False
        self.max_days = None  # reject readings requests longer than this many days
        # (from, standing pence, rate pence): the same shape the real API returns
        self.tariffs = [("2026-10-01 00:00:00", "25.20", "29.20")]
        self.fail_discovery = False
        self.fail_balance = False
        self.balance = {"valid": True, "veId": VE_ID, "balance": 13.833, "displayBalance": "£13.83 CR"}
        self.reject_hourly = False
        self.reject_before = None  # refuse requests that start before this (UTC)
        self.reject_monthly = False
        self.monthly_extra_pence = {}  # (year, month) -> pence added to that month's cost
        self.first_data = datetime(2000, 1, 1, tzinfo=UTC)  # nothing before this
        self.entities = [_meter(VE_ID, "Electricity PAYG", KWH_RESOURCE_ID, COST_RESOURCE_ID)]
        aioclient_mock.post(f"{BASE_URL}/auth", side_effect=self._auth)
        aioclient_mock.get(f"{BASE_URL}/manx/virtual-entity", side_effect=self._entity_list)
        aioclient_mock.get(re.compile(r".*/virtualentity/[^/]+/resources$"), side_effect=self._entity_resources)
        aioclient_mock.get(re.compile(r".*/readings.*"), side_effect=self._readings)
        aioclient_mock.get(re.compile(r".*/tariff$"), side_effect=self._tariff)
        aioclient_mock.get(re.compile(r".*/manx/app/transaction/ve/[^/]+/balance$"), side_effect=self._balance)

    async def _balance(self, method, url, data):
        if self.fail_balance:
            return AiohttpClientMockResponse(method, url, status=500)
        return AiohttpClientMockResponse(method, url, json=self.balance)

    async def _entity_list(self, method, url, data):
        if self.fail_discovery:
            return AiohttpClientMockResponse(method, url, status=500)
        # the list only carries resource ids, no classifiers
        rows = [
            {**e, "resources": [{"resourceId": r["resourceId"]} for r in e["resources"]]}
            for e in self.entities
        ]
        return AiohttpClientMockResponse(method, url, json=rows)

    async def _entity_resources(self, method, url, data):
        if self.fail_discovery:
            return AiohttpClientMockResponse(method, url, status=500)
        ve_id = url.path.split("/")[-2]
        for entity in self.entities:
            if entity["veId"] == ve_id:
                return AiohttpClientMockResponse(
                    method, url, json={"veId": ve_id, "name": entity["name"], "resources": entity["resources"]}
                )
        return AiohttpClientMockResponse(method, url, status=404)

    async def _tariff(self, method, url, data):
        if self.fail_tariff:
            return AiohttpClientMockResponse(method, url, status=500)
        rows = []
        for start, standing, rate in self.tariffs:
            detail = [{"standing": standing}, {"rate": rate}]
            rows.append(
                {
                    "type": "flatrate",
                    "structure": [{"planDetail": detail, "grouptariff": "MAU_PP"}],
                    "from": start,
                    "plan": [{"planDetail": detail, "grouptariff": "MAU_PP"}],
                    "currentRates": {"rate": float(rate), "standingCharge": float(standing)},
                }
            )
        return AiohttpClientMockResponse(
            method, url, json={"status": "OK", "data": rows, "classifier": "electricity.consumption.cost"}
        )

    async def _auth(self, method, url, data):
        self.logins += 1
        if self.fail_server:
            return AiohttpClientMockResponse(method, url, status=503)
        if self.fail_auth:
            return AiohttpClientMockResponse(method, url, status=401)
        return AiohttpClientMockResponse(method, url, json={"token": "tok"})

    def _monthly(self, frm, to, is_kwh):
        """One row per calendar month (local), summing the half-hour slots that exist."""
        local = ZoneInfo("Europe/Isle_of_Man")
        per_slot = self.kwh_per_slot if is_kwh else self.pence_per_slot
        rows = []
        month = frm.astimezone(local).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        while month.astimezone(UTC) <= to:
            nxt = (month + timedelta(days=32)).replace(day=1)
            lo = max(month.astimezone(UTC), self.first_data)
            hi = min(nxt.astimezone(UTC), self.arrived_until)
            slots = max(0, int((hi - lo).total_seconds() // 1800))
            value = slots * per_slot
            if not is_kwh:
                # like the real service, the monthly cost includes the standing charge,
                # once for each local midnight that has passed
                days, day = 0, month.astimezone(local).replace(hour=0, minute=0)
                while day.astimezone(UTC) < hi:
                    if day.astimezone(UTC) >= lo:
                        days += 1
                    day = (day + timedelta(days=1, hours=3)).replace(hour=0, minute=0)
                value += days * 25.2 + self.monthly_extra_pence.get((month.year, month.month), 0)
            rows.append([int(month.timestamp()), value])
            month = nxt
        return rows

    async def _readings(self, method, url, data):
        q = parse_qs(url.query_string)
        # the API takes local (Isle of Man) times and answers with epoch seconds
        local = ZoneInfo("Europe/Isle_of_Man")
        frm = datetime.fromisoformat(q["from"][0]).replace(tzinfo=local).astimezone(UTC)
        to = datetime.fromisoformat(q["to"][0]).replace(tzinfo=local).astimezone(UTC)
        is_kwh = KWH_RESOURCE_ID in str(url)
        period = q.get("period", ["PT30M"])[0]
        hourly = period == "PT1H"
        if hourly and self.reject_hourly:
            return AiohttpClientMockResponse(method, url, status=400)
        if self.max_days and (to - frm).days >= self.max_days:
            return AiohttpClientMockResponse(method, url, status=400)  # range too long
        if self.reject_before and frm < self.reject_before:
            return AiohttpClientMockResponse(method, url, status=400)
        if period == "P1M":
            if self.reject_monthly:
                return AiohttpClientMockResponse(method, url, status=400)
            return AiohttpClientMockResponse(method, url, json={"data": self._monthly(frm, to, is_kwh)})
        step = timedelta(hours=1) if hourly else timedelta(minutes=30)
        rows = []
        cur = frm
        while cur <= to:
            value = 0
            if self.first_data <= cur < self.arrived_until:
                value = (self.kwh_per_slot if is_kwh else self.pence_per_slot) * (2 if hourly else 1)
            rows.append([int(cur.timestamp()), value, None] if is_kwh else [int(cur.timestamp()), value])
            cur += step
        return AiohttpClientMockResponse(method, url, json={"data": rows})


async def _stats(hass: HomeAssistant, statistic_id: str, since: datetime | None = None):
    await async_wait_recording_done(hass)
    found = await get_instance(hass).async_add_executor_job(
        statistics_during_period, hass, since or NOW - timedelta(days=10), None,
        {statistic_id}, "hour", None, {"sum", "state"},
    )
    return {datetime.fromtimestamp(r["start"], UTC): r["sum"] for r in found.get(statistic_id, [])}


async def _setup(hass: HomeAssistant) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id="me@example.com",
        data={"username": "me@example.com", "password": "pw"},
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_config_flow_ok(recorder_mock: Recorder, enable_custom_integrations, hass: HomeAssistant, aioclient_mock):
    FakeMeter(aioclient_mock)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"username": " me@example.com ", "password": "pw"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {
        "username": "me@example.com",
        "password": "pw",
        "kwh_resource_id": KWH_RESOURCE_ID,
        "cost_resource_id": COST_RESOURCE_ID,
        "virtual_entity_id": VE_ID,
        "statistics_key": "",
    }


async def test_config_flow_bad_password_and_offline(recorder_mock, enable_custom_integrations, hass, aioclient_mock):
    meter = FakeMeter(aioclient_mock)
    meter.fail_auth = True
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"username": "me@example.com", "password": "bad"}
    )
    assert result["errors"] == {"base": "invalid_auth"}
    meter.fail_auth, meter.fail_server = False, True
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"username": "me@example.com", "password": "pw"}
    )
    assert result["errors"] == {"base": "cannot_connect"}
    meter.fail_server = False
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"username": "me@example.com", "password": "pw"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_duplicate_account_rejected(recorder_mock, enable_custom_integrations, hass, aioclient_mock):
    FakeMeter(aioclient_mock)
    MockConfigEntry(domain=DOMAIN, unique_id="me@example.com", data={"username": "me@example.com", "password": "x"}).add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"username": "me@example.com", "password": "x"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_sensors_and_statistics(recorder_mock, enable_custom_integrations, hass, aioclient_mock, freezer: FrozenDateTimeFactory):
    freezer.move_to(NOW)
    FakeMeter(aioclient_mock)
    entry = await _setup(hass)
    assert entry.state is ConfigEntryState.LOADED

    # Dec 20 has slots 00:00..11:30 delivered = 24 slots x 0.5 = 12 kWh
    assert float(hass.states.get("sensor.manx_utilities_kwh_today").state) == 12.0
    # cost matches the app: energy 24 x 15p = 3.60 plus the 25.2p standing charge
    assert float(hass.states.get("sensor.manx_utilities_cost_today").state) == 3.85
    # Dec 19 complete day = 48 x 0.5 kWh; 7.20 + 0.252
    assert float(hass.states.get("sensor.manx_utilities_kwh_yesterday").state) == 24.0
    assert float(hass.states.get("sensor.manx_utilities_cost_yesterday").state) == 7.45
    assert float(hass.states.get("sensor.manx_utilities_unit_rate").state) == pytest.approx(0.292)
    assert float(hass.states.get("sensor.manx_utilities_standing_charge").state) == pytest.approx(0.252)

    # NOW is Sunday 20 Dec, so the week began Monday 14 Dec and the month on 1 Dec
    # week: 6 full days + 12 h = 312 half-hours; month: 19 full days + 12 h = 936
    assert float(hass.states.get("sensor.manx_utilities_kwh_this_week").state) == pytest.approx(156.0)
    assert float(hass.states.get("sensor.manx_utilities_cost_this_week").state) == pytest.approx(312 * 0.15 + 7 * 0.252, abs=0.006)
    assert float(hass.states.get("sensor.manx_utilities_kwh_this_month").state) == pytest.approx(468.0)
    assert float(hass.states.get("sensor.manx_utilities_cost_this_month").state) == pytest.approx(936 * 0.15 + 20 * 0.252, abs=0.006)

    sums = await _stats(hass, STAT_KWH)
    assert sums[datetime(2026, 12, 17, 0, tzinfo=UTC)] == 1.0
    # window starts 17 Dec: 3 full days (72 h) + 12 h of today, 1.0 kWh per hour
    assert sums[datetime(2026, 12, 20, 11, tzinfo=UTC)] == 84.0
    costs = await _stats(hass, STAT_COST)
    # the standing charge lands in the hour holding local midnight, as in the app at 00:00
    assert costs[datetime(2026, 12, 17, 0, tzinfo=UTC)] == pytest.approx(0.3 + 0.252)
    assert costs[datetime(2026, 12, 17, 1, tzinfo=UTC)] == pytest.approx(0.6 + 0.252)
    # 84 energy hours x 30p + 4 standing charges (17, 18, 19, 20 Dec)
    assert costs[datetime(2026, 12, 20, 11, tzinfo=UTC)] == pytest.approx(84 * 0.30 + 4 * 0.252)

    # no rows for hours that haven't happened yet
    assert max(sums) <= NOW.replace(minute=0)

    # diagnostics: data is complete up to the end of the 11:30 slot, i.e. 12:00; polled at 12:10
    up_to = hass.states.get("sensor.manx_utilities_data_up_to")
    last = hass.states.get("sensor.manx_utilities_last_poll")
    assert datetime.fromisoformat(up_to.state) == datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
    assert datetime.fromisoformat(last.state) == NOW


async def test_debug_line_each_poll(recorder_mock, enable_custom_integrations, hass, aioclient_mock, freezer, caplog):
    import logging

    caplog.set_level(logging.DEBUG, logger="custom_components.manx_utilities")
    freezer.move_to(NOW)
    FakeMeter(aioclient_mock)
    entry = await _setup(hass)
    freezer.tick(timedelta(minutes=16))
    await entry.runtime_data.async_refresh()
    polls = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Poll ok")]
    assert len(polls) == 2
    assert "data up to 2026-12-20 12:00:00+00:00" in polls[0]
    assert "manx_utilities:grid_kwh" in polls[0]


async def test_late_readings_correct_the_right_hour(recorder_mock, enable_custom_integrations, hass, aioclient_mock, freezer):
    freezer.move_to(NOW)
    meter = FakeMeter(aioclient_mock)
    meter.arrived_until = datetime(2026, 12, 19, 23, 0, tzinfo=UTC)  # last two slots of the 19th are late
    entry = await _setup(hass)
    before = await _stats(hass, STAT_KWH)
    # the API sends zeros for slots that haven't arrived: the hour exists but adds nothing yet
    assert before[datetime(2026, 12, 19, 23, tzinfo=UTC)] == before[datetime(2026, 12, 19, 22, tzinfo=UTC)]

    # the late slots arrive, along with the 00:00-12:00 of today
    meter.arrived_until = NOW.replace(minute=0)
    freezer.tick(timedelta(minutes=16))
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    after = await _stats(hass, STAT_KWH)
    assert after[datetime(2026, 12, 19, 23, tzinfo=UTC)] - after[datetime(2026, 12, 19, 22, tzinfo=UTC)] == 1.0
    assert after[datetime(2026, 12, 19, 22, tzinfo=UTC)] == before[datetime(2026, 12, 19, 22, tzinfo=UTC)]
    assert float(hass.states.get("sensor.manx_utilities_kwh_yesterday").state) == 24.0


async def test_continues_existing_history(recorder_mock, enable_custom_integrations, hass, aioclient_mock, freezer):
    """History written earlier (e.g. by the old bridge) is continued, not reset."""
    freezer.move_to(NOW)
    FakeMeter(aioclient_mock)
    meta = StatisticMetaData(
        mean_type=StatisticMeanType.NONE, has_sum=True, name="Manx Utilities Grid",
        source=DOMAIN, statistic_id=STAT_KWH, unit_class="energy", unit_of_measurement="kWh",
    )
    old = [
        StatisticData(start=datetime(2026, 12, 16, h, tzinfo=UTC), state=100.0 + h, sum=100.0 + h)
        for h in range(24)
    ] + [StatisticData(start=datetime(2026, 12, 17, 0, tzinfo=UTC), state=130.0, sum=130.0)]
    # latest row before the rewritten window (window starts 17 Dec 00:00) is 16 Dec 23:00 -> sum 123.0
    async_add_external_statistics(hass, meta, old[:24])
    await async_wait_recording_done(hass)
    await _setup(hass)
    sums = await _stats(hass, STAT_KWH)
    assert sums[datetime(2026, 12, 16, 23, tzinfo=UTC)] == 123.0
    assert sums[datetime(2026, 12, 17, 0, tzinfo=UTC)] == 124.0   # 123 + 1.0, no drop to 1.0


async def test_bad_password_starts_reauth(recorder_mock, enable_custom_integrations, hass, aioclient_mock, freezer):
    freezer.move_to(NOW)
    meter = FakeMeter(aioclient_mock)
    meter.fail_auth = True
    entry = await _setup(hass)
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert any(hass.config_entries.flow.async_progress_by_handler(DOMAIN))


async def test_api_down_retries_later(recorder_mock, enable_custom_integrations, hass, aioclient_mock, freezer):
    freezer.move_to(NOW)
    meter = FakeMeter(aioclient_mock)
    meter.fail_server = True
    entry = await _setup(hass)
    assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_unload(recorder_mock, enable_custom_integrations, hass, aioclient_mock, freezer):
    freezer.move_to(NOW)
    FakeMeter(aioclient_mock)
    entry = await _setup(hass)
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert entry.state is ConfigEntryState.NOT_LOADED


async def test_tariff_change_uses_the_right_charge_per_day(recorder_mock, enable_custom_integrations, hass, aioclient_mock, freezer):
    freezer.move_to(NOW)
    meter = FakeMeter(aioclient_mock)
    # a new tariff starts on 19 Dec; days before it keep the old charge
    meter.tariffs = [("2026-10-01 00:00:00", "25.20", "29.20"), ("2026-12-19 00:00:00", "30.00", "31.00")]
    await _setup(hass)
    costs = await _stats(hass, STAT_COST)
    # 17 and 18 Dec at 25.2p, 19 and 20 Dec at 30p
    assert costs[datetime(2026, 12, 20, 11, tzinfo=UTC)] == pytest.approx(84 * 0.30 + 2 * 0.252 + 2 * 0.30)
    assert float(hass.states.get("sensor.manx_utilities_standing_charge").state) == pytest.approx(0.30)
    assert float(hass.states.get("sensor.manx_utilities_unit_rate").state) == pytest.approx(0.31)
    assert float(hass.states.get("sensor.manx_utilities_cost_yesterday").state) == pytest.approx(7.2 + 0.30, abs=0.006)


async def test_tariff_outage_keeps_everything_else_working(recorder_mock, enable_custom_integrations, hass, aioclient_mock, freezer, caplog):
    freezer.move_to(NOW)
    meter = FakeMeter(aioclient_mock)
    meter.fail_tariff = True
    entry = await _setup(hass)
    assert entry.state is ConfigEntryState.LOADED
    assert float(hass.states.get("sensor.manx_utilities_kwh_today").state) == 12.0
    assert float(hass.states.get("sensor.manx_utilities_cost_today").state) == 3.6   # energy only, no tariff yet
    assert "No tariff known yet" in caplog.text

    # the tariff comes back: the next poll adds the standing charge to the same hours
    meter.fail_tariff = False
    freezer.tick(timedelta(minutes=16))
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert float(hass.states.get("sensor.manx_utilities_cost_today").state) == 3.85
    costs = await _stats(hass, STAT_COST)
    assert costs[datetime(2026, 12, 20, 11, tzinfo=UTC)] == pytest.approx(84 * 0.30 + 4 * 0.252)

    # and if it fails again later, the last known tariff is kept
    meter.fail_tariff = True
    freezer.tick(timedelta(minutes=16))
    await entry.runtime_data.async_refresh()
    assert float(hass.states.get("sensor.manx_utilities_cost_today").state) == 3.85


async def test_older_days_are_fetched_once_a_day(recorder_mock, enable_custom_integrations, hass, aioclient_mock, freezer):
    freezer.move_to(NOW)
    FakeMeter(aioclient_mock)
    entry = await _setup(hass)
    first = aioclient_mock.call_count
    freezer.tick(timedelta(minutes=16))
    await entry.runtime_data.async_refresh()
    # the second poll: 2 readings and the balance, but no earlier days and no tariff again
    assert aioclient_mock.call_count - first == 3
    assert float(hass.states.get("sensor.manx_utilities_kwh_this_month").state) == pytest.approx(468.0)


async def test_week_month_unavailable_when_older_days_fail(recorder_mock, enable_custom_integrations, hass, aioclient_mock, freezer):
    freezer.move_to(NOW)
    meter = FakeMeter(aioclient_mock)
    real = meter._readings

    async def flaky(method, url, data):
        q = parse_qs(url.query_string)
        if q["from"][0].startswith("2026-12-01"):
            return AiohttpClientMockResponse(method, url, status=500)
        return await real(method, url, data)

    aioclient_mock.clear_requests()
    aioclient_mock.post(f"{BASE_URL}/auth", side_effect=meter._auth)
    aioclient_mock.get(f"{BASE_URL}/manx/virtual-entity", side_effect=meter._entity_list)
    aioclient_mock.get(re.compile(r".*/virtualentity/[^/]+/resources$"), side_effect=meter._entity_resources)
    aioclient_mock.get(re.compile(r".*/readings.*"), side_effect=flaky)
    aioclient_mock.get(re.compile(r".*/tariff$"), side_effect=meter._tariff)
    aioclient_mock.get(re.compile(r".*/manx/app/transaction/ve/[^/]+/balance$"), side_effect=meter._balance)
    entry = await _setup(hass)
    assert entry.state is ConfigEntryState.LOADED
    # today and yesterday are untouched, week/month are honest about not knowing
    assert float(hass.states.get("sensor.manx_utilities_kwh_today").state) == 12.0
    assert hass.states.get("sensor.manx_utilities_kwh_this_month").state == "unknown"
    assert hass.states.get("sensor.manx_utilities_cost_this_week").state == "unknown"


async def test_on_monday_the_week_starts_today(recorder_mock, enable_custom_integrations, hass, aioclient_mock, freezer):
    monday = datetime(2026, 12, 21, 12, 10, tzinfo=UTC)
    freezer.move_to(monday)
    meter = FakeMeter(aioclient_mock)
    meter.arrived_until = monday.replace(minute=0)
    await _setup(hass)
    assert float(hass.states.get("sensor.manx_utilities_kwh_this_week").state) == pytest.approx(12.0)
    assert float(hass.states.get("sensor.manx_utilities_kwh_today").state) == pytest.approx(12.0)


async def test_month_works_when_the_api_limits_the_range(recorder_mock, enable_custom_integrations, hass, aioclient_mock, freezer):
    freezer.move_to(NOW)
    meter = FakeMeter(aioclient_mock)
    meter.max_days = 4
    await _setup(hass)
    assert float(hass.states.get("sensor.manx_utilities_kwh_this_month").state) == pytest.approx(468.0)
    assert float(hass.states.get("sensor.manx_utilities_cost_this_month").state) == pytest.approx(936 * 0.15 + 20 * 0.252, abs=0.006)


async def test_rejected_request_does_not_trigger_extra_logins(recorder_mock, enable_custom_integrations, hass, aioclient_mock, freezer):
    freezer.move_to(NOW)
    meter = FakeMeter(aioclient_mock)
    meter.max_days = 1  # every readings request is answered with 400
    entry = await _setup(hass)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    logins = [c for c in aioclient_mock.mock_calls if c[0] == "POST"]
    assert len(logins) == 1


async def test_clock_change_spring_forward(recorder_mock, enable_custom_integrations, hass, aioclient_mock, freezer):
    """Sunday 28 Mar 2027 has only 23 hours (clocks go 01:00 -> 02:00)."""
    now = datetime(2027, 3, 29, 12, 10, tzinfo=UTC)  # Monday, 13:10 summer time
    freezer.move_to(now)
    meter = FakeMeter(aioclient_mock)
    meter.arrived_until = now.replace(minute=0)
    await _setup(hass)
    # yesterday was the short day: 46 half-hours, not 48
    assert float(hass.states.get("sensor.manx_utilities_kwh_yesterday").state) == 23.0
    assert float(hass.states.get("sensor.manx_utilities_cost_yesterday").state) == pytest.approx(46 * 0.15 + 0.252, abs=0.006)
    # today began at local midnight = 23:00 UTC the evening before: 26 half-hours so far
    assert float(hass.states.get("sensor.manx_utilities_kwh_today").state) == 13.0
    assert float(hass.states.get("sensor.manx_utilities_kwh_this_week").state) == 13.0
    # month so far: 27 full days + the 46-slot day + 26 slots today
    assert float(hass.states.get("sensor.manx_utilities_kwh_this_month").state) == pytest.approx((27 * 48 + 46 + 26) * 0.5)
    assert float(hass.states.get("sensor.manx_utilities_cost_this_month").state) == pytest.approx((27 * 48 + 46 + 26) * 0.15 + 29 * 0.252, abs=0.006)
    since = now - timedelta(days=6)
    kwh = await _stats(hass, STAT_KWH, since)
    cost = await _stats(hass, STAT_COST, since)
    # local 28 Mar runs from 00:00 UTC to 23:00 UTC: 23 hours, so it adds exactly 23 kWh
    assert kwh[datetime(2027, 3, 28, 22, tzinfo=UTC)] - kwh[datetime(2027, 3, 27, 23, tzinfo=UTC)] == pytest.approx(23.0)
    # standing charge for Monday sits in the hour that holds local midnight (23:00 UTC)
    step = cost[datetime(2027, 3, 28, 23, tzinfo=UTC)] - cost[datetime(2027, 3, 28, 22, tzinfo=UTC)]
    assert step == pytest.approx(0.30 + 0.252)


async def test_clock_change_fall_back(recorder_mock, enable_custom_integrations, hass, aioclient_mock, freezer):
    """Sunday 25 Oct 2026 has 25 hours (clocks go 02:00 -> 01:00)."""
    now = datetime(2026, 10, 26, 12, 10, tzinfo=UTC)  # Monday, winter time again
    freezer.move_to(now)
    meter = FakeMeter(aioclient_mock)
    meter.arrived_until = now.replace(minute=0)
    await _setup(hass)
    assert float(hass.states.get("sensor.manx_utilities_kwh_yesterday").state) == 25.0
    assert float(hass.states.get("sensor.manx_utilities_cost_yesterday").state) == pytest.approx(50 * 0.15 + 0.252, abs=0.006)
    assert float(hass.states.get("sensor.manx_utilities_kwh_today").state) == 12.0
    # the month began in summer time (local midnight 1 Oct = 23:00 UTC on 30 Sep)
    assert float(hass.states.get("sensor.manx_utilities_kwh_this_month").state) == pytest.approx(1226 * 0.5)
    assert float(hass.states.get("sensor.manx_utilities_cost_this_month").state) == pytest.approx(1226 * 0.15 + 26 * 0.252, abs=0.006)
    since = now - timedelta(days=6)
    kwh = await _stats(hass, STAT_KWH, since)
    cost = await _stats(hass, STAT_COST, since)
    # local 25 Oct runs from 23:00 UTC on the 24th to 23:00 UTC on the 25th: 25 hours
    assert kwh[datetime(2026, 10, 25, 23, tzinfo=UTC)] - kwh[datetime(2026, 10, 24, 22, tzinfo=UTC)] == pytest.approx(25.0)
    # standing charge for Sunday 25 Oct lands in the 23:00 UTC hour on the 24th (local midnight, summer time)
    step = cost[datetime(2026, 10, 24, 23, tzinfo=UTC)] - cost[datetime(2026, 10, 24, 22, tzinfo=UTC)]
    assert step == pytest.approx(0.30 + 0.252)


async def test_existing_install_finds_its_meter_and_remembers_it(recorder_mock, enable_custom_integrations, hass, aioclient_mock, freezer):
    freezer.move_to(NOW)
    FakeMeter(aioclient_mock)
    entry = await _setup(hass)  # data has no resource ids, as installs from before discovery
    assert entry.state is ConfigEntryState.LOADED
    assert entry.data["kwh_resource_id"] == KWH_RESOURCE_ID
    assert entry.data["cost_resource_id"] == COST_RESOURCE_ID
    assert entry.data["virtual_entity_id"] == VE_ID
    assert float(hass.states.get("sensor.manx_utilities_kwh_today").state) == 12.0


async def test_stored_ids_skip_discovery(recorder_mock, enable_custom_integrations, hass, aioclient_mock, freezer):
    freezer.move_to(NOW)
    meter = FakeMeter(aioclient_mock)
    meter.fail_discovery = True  # would fail if it were used
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id="me@example.com",
        data={"username": "me@example.com", "password": "pw",
              "kwh_resource_id": KWH_RESOURCE_ID, "cost_resource_id": COST_RESOURCE_ID,
              "virtual_entity_id": VE_ID},
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert not [c for c in aioclient_mock.mock_calls if "virtual" in str(c[1])]


async def test_discovery_outage_at_setup_retries(recorder_mock, enable_custom_integrations, hass, aioclient_mock, freezer):
    freezer.move_to(NOW)
    meter = FakeMeter(aioclient_mock)
    meter.fail_discovery = True
    entry = await _setup(hass)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert "kwh_resource_id" not in entry.data


async def test_other_meters_and_series_are_ignored(recorder_mock, enable_custom_integrations, hass, aioclient_mock):
    meter = FakeMeter(aioclient_mock)
    gas = _meter("gas-ve", "Gas", "gas-kwh", "gas-cost")
    for r in gas["resources"]:
        r["classifier"] = r["classifier"].replace("electricity", "gas")
    inactive = _meter("old-ve", "Old house", "old-kwh", "old-cost", active=False)
    meter.entities = [gas, inactive, *meter.entities]
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"username": "me@example.com", "password": "pw"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"]["kwh_resource_id"] == KWH_RESOURCE_ID


async def test_several_meters_ask_which_one(recorder_mock, enable_custom_integrations, hass, aioclient_mock):
    meter = FakeMeter(aioclient_mock)
    meter.entities.append(_meter("second-ve", "Holiday cottage", "kwh-2", "cost-2"))
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"username": "me@example.com", "password": "pw"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "meter"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"meter": "second-ve"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"]["kwh_resource_id"] == "kwh-2"
    assert result["data"]["cost_resource_id"] == "cost-2"


async def test_account_without_an_electricity_meter(recorder_mock, enable_custom_integrations, hass, aioclient_mock):
    meter = FakeMeter(aioclient_mock)
    meter.entities = []
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"username": "me@example.com", "password": "pw"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "no_meter"}


async def test_existing_install_with_two_meters_does_not_guess(recorder_mock, enable_custom_integrations, hass, aioclient_mock, freezer):
    freezer.move_to(NOW)
    meter = FakeMeter(aioclient_mock)
    meter.entities.append(_meter("second-ve", "Holiday cottage", "kwh-2", "cost-2"))
    entry = await _setup(hass)
    assert entry.state is ConfigEntryState.SETUP_ERROR




async def _backfill(hass, entry, **data):
    await hass.services.async_call(DOMAIN, "backfill", data, blocking=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    await entry.runtime_data.async_refresh()  # the next regular poll, re-basing the last days


async def test_backfill_loads_history(recorder_mock, enable_custom_integrations, hass, aioclient_mock, freezer, monkeypatch):
    import custom_components.manx_utilities.coordinator as coord
    monkeypatch.setattr(coord, "BACKFILL_PAUSE", 0)
    freezer.move_to(NOW)
    FakeMeter(aioclient_mock)
    entry = await _setup(hass)
    await _backfill(hass, entry, start_date="2026-11-20")
    since = datetime(2026, 11, 19, tzinfo=UTC)
    kwh = await _stats(hass, STAT_KWH, since)
    cost = await _stats(hass, STAT_COST, since)
    # Nov 20 00:00 to Dec 20 11:00 is 732 hours at 1 kWh, and the last days still line up
    assert min(kwh) == datetime(2026, 11, 20, tzinfo=UTC)
    assert kwh[datetime(2026, 12, 20, 11, tzinfo=UTC)] == pytest.approx(732.0)
    assert kwh[datetime(2026, 12, 16, 23, tzinfo=UTC)] == pytest.approx(648.0)
    # 732 h x 30p plus a standing charge on each of the 31 days
    assert cost[datetime(2026, 12, 20, 11, tzinfo=UTC)] == pytest.approx(732 * 0.30 + 31 * 0.252)
    step = cost[datetime(2026, 11, 25, 0, tzinfo=UTC)] - cost[datetime(2026, 11, 24, 23, tzinfo=UTC)]
    assert step == pytest.approx(0.30 + 0.252)


async def test_backfill_falls_back_to_shorter_pieces(recorder_mock, enable_custom_integrations, hass, aioclient_mock, freezer, monkeypatch):
    import custom_components.manx_utilities.coordinator as coord
    monkeypatch.setattr(coord, "BACKFILL_PAUSE", 0)
    freezer.move_to(NOW)
    meter = FakeMeter(aioclient_mock)
    meter.reject_hourly = True
    meter.max_days = 4
    entry = await _setup(hass)
    await _backfill(hass, entry, start_date="2026-11-20")
    kwh = await _stats(hass, STAT_KWH, datetime(2026, 11, 19, tzinfo=UTC))
    assert kwh[datetime(2026, 12, 20, 11, tzinfo=UTC)] == pytest.approx(732.0)


async def test_backfill_skips_empty_years_and_works_out_the_older_standing_charge(recorder_mock, enable_custom_integrations, hass, aioclient_mock, freezer, monkeypatch):
    import custom_components.manx_utilities.coordinator as coord
    monkeypatch.setattr(coord, "BACKFILL_PAUSE", 0)
    freezer.move_to(NOW)
    meter = FakeMeter(aioclient_mock)
    meter.first_data = datetime(2026, 11, 23, 6, tzinfo=UTC)  # meter installed on the 23rd
    meter.tariffs = [("2026-12-01 00:00:00", "25.20", "29.20")]  # older tariffs unknown
    entry = await _setup(hass)
    await _backfill(hass, entry, start_date="2026-11-01")
    since = datetime(2026, 11, 1, tzinfo=UTC)
    kwh = await _stats(hass, STAT_KWH, since)
    cost = await _stats(hass, STAT_COST, since)
    assert min(kwh) == datetime(2026, 11, 23, 6, tzinfo=UTC)  # no rows for the empty weeks
    # every hour from the first reading (23 Nov 06:00) to 20 Dec 11:00
    hours = int((datetime(2026, 12, 20, 11, tzinfo=UTC) - datetime(2026, 11, 23, 6, tzinfo=UTC)).total_seconds() // 3600) + 1
    assert kwh[datetime(2026, 12, 20, 11, tzinfo=UTC)] == pytest.approx(hours * 1.0)
    # the 20 days from 1 Dec use the tariff; November comes from the monthly total, which has the
    # charge for 7 midnights (24th to 30th) after the first reading, spread over its 8 days
    assert cost[datetime(2026, 12, 20, 11, tzinfo=UTC)] == pytest.approx(hours * 0.30 + 20 * 0.252 + 7 * 0.252)
    step = cost[datetime(2026, 11, 25, 0, tzinfo=UTC)] - cost[datetime(2026, 11, 24, 23, tzinfo=UTC)]
    assert step == pytest.approx(0.30 + 7 * 0.252 / 8)


async def test_backfill_is_safe_to_run_twice(recorder_mock, enable_custom_integrations, hass, aioclient_mock, freezer, monkeypatch):
    import custom_components.manx_utilities.coordinator as coord
    monkeypatch.setattr(coord, "BACKFILL_PAUSE", 0)
    freezer.move_to(NOW)
    FakeMeter(aioclient_mock)
    entry = await _setup(hass)
    await _backfill(hass, entry, start_date="2026-11-20")
    await _backfill(hass, entry, start_date="2026-11-20")
    kwh = await _stats(hass, STAT_KWH, datetime(2026, 11, 19, tzinfo=UTC))
    assert kwh[datetime(2026, 12, 20, 11, tzinfo=UTC)] == pytest.approx(732.0)


async def test_backfill_rejects_a_start_inside_the_live_window(recorder_mock, enable_custom_integrations, hass, aioclient_mock, freezer):
    from homeassistant.exceptions import ServiceValidationError
    freezer.move_to(NOW)
    FakeMeter(aioclient_mock)
    await _setup(hass)
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "backfill", {"start_date": "2026-12-19"}, blocking=True)


async def test_backfill_refuses_a_second_run_at_once(recorder_mock, enable_custom_integrations, hass, aioclient_mock, freezer):
    from homeassistant.exceptions import ServiceValidationError
    freezer.move_to(NOW)
    FakeMeter(aioclient_mock)
    entry = await _setup(hass)
    entry.runtime_data.backfill_running = True
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "backfill", {"start_date": "2026-11-20"}, blocking=True)


async def test_backfill_tells_you_when_it_worked_and_when_it_did_not(recorder_mock, enable_custom_integrations, hass, aioclient_mock, freezer, monkeypatch):
    import custom_components.manx_utilities.coordinator as coord
    from homeassistant.components import persistent_notification
    monkeypatch.setattr(coord, "BACKFILL_PAUSE", 0)
    messages = []
    monkeypatch.setattr(persistent_notification, "async_create", lambda hass, message, **kw: messages.append(message))
    freezer.move_to(NOW)
    meter = FakeMeter(aioclient_mock)
    entry = await _setup(hass)
    await _backfill(hass, entry, start_date="2026-11-20")
    assert "Imported 2026-11-20 to 2026-12-16" in messages[-1]
    assert "standing charge is included from 2026-11-20" in messages[-1]

    meter.reject_hourly, meter.max_days = True, 1  # every history request now fails
    before = await _stats(hass, STAT_KWH, datetime(2026, 11, 19, tzinfo=UTC))
    await hass.services.async_call(DOMAIN, "backfill", {"start_date": "2026-11-01"}, blocking=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert "stopped" in messages[-1] and "Nothing was changed" in messages[-1]
    assert await _stats(hass, STAT_KWH, datetime(2026, 11, 19, tzinfo=UTC)) == before
    assert entry.runtime_data.backfill_running is False  # and it can be started again


async def test_credit_balance_and_days_left(recorder_mock, enable_custom_integrations, hass, aioclient_mock, freezer):
    freezer.move_to(NOW)
    FakeMeter(aioclient_mock)
    await _setup(hass)
    assert float(hass.states.get("sensor.manx_utilities_credit_balance").state) == pytest.approx(13.83)
    # the last three full days each cost 48 x 15p + 25.2p standing charge = £7.452
    assert float(hass.states.get("sensor.manx_utilities_days_of_credit_left").state) == pytest.approx(13.833 / 7.452, abs=0.06)


async def test_debt_shows_as_negative(recorder_mock, enable_custom_integrations, hass, aioclient_mock, freezer):
    freezer.move_to(NOW)
    meter = FakeMeter(aioclient_mock)
    meter.balance = {"valid": True, "balance": 2.5, "displayBalance": "£2.50 DR"}
    await _setup(hass)
    assert float(hass.states.get("sensor.manx_utilities_credit_balance").state) == -2.5
    assert float(hass.states.get("sensor.manx_utilities_days_of_credit_left").state) == 0.0


async def test_balance_outage_keeps_the_last_value_and_never_breaks_the_rest(recorder_mock, enable_custom_integrations, hass, aioclient_mock, freezer):
    freezer.move_to(NOW)
    meter = FakeMeter(aioclient_mock)
    meter.fail_balance = True
    entry = await _setup(hass)
    assert entry.state is ConfigEntryState.LOADED
    # no working balance yet: the sensors aren't created, everything else works
    assert hass.states.get("sensor.manx_utilities_credit_balance") is None
    assert float(hass.states.get("sensor.manx_utilities_kwh_today").state) == 12.0
    meter.fail_balance = False
    freezer.tick(timedelta(minutes=16))
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get("sensor.manx_utilities_credit_balance") is None  # only looked at once an hour
    freezer.tick(timedelta(hours=1))
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert float(hass.states.get("sensor.manx_utilities_credit_balance").state) == pytest.approx(13.83)
    meter.fail_balance = True
    freezer.tick(timedelta(minutes=16))
    await entry.runtime_data.async_refresh()
    assert float(hass.states.get("sensor.manx_utilities_credit_balance").state) == pytest.approx(13.83)


async def test_account_without_a_balance_has_no_balance_sensors_and_no_warnings(recorder_mock, enable_custom_integrations, hass, aioclient_mock, freezer, caplog):
    freezer.move_to(NOW)
    meter = FakeMeter(aioclient_mock)
    meter.balance = {"valid": False}
    entry = await _setup(hass)
    assert hass.states.get("sensor.manx_utilities_credit_balance") is None
    assert hass.states.get("sensor.manx_utilities_days_of_credit_left") is None
    calls = len([c for c in aioclient_mock.mock_calls if "balance" in str(c[1])])
    for _ in range(3):  # three more polls within the hour: no more balance requests
        freezer.tick(timedelta(minutes=16))
        await entry.runtime_data.async_refresh()
    assert len([c for c in aioclient_mock.mock_calls if "balance" in str(c[1])]) == calls
    assert "credit balance" not in caplog.text


async def test_prepay_sensors_appear_when_the_balance_starts_working(recorder_mock, enable_custom_integrations, hass, aioclient_mock, freezer):
    freezer.move_to(NOW)
    meter = FakeMeter(aioclient_mock)
    meter.balance = {"valid": False}
    entry = await _setup(hass)
    assert hass.states.get("sensor.manx_utilities_credit_balance") is None
    meter.balance = {"valid": True, "balance": 4.0, "displayBalance": "£4.00 CR"}
    freezer.tick(timedelta(hours=2))
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert float(hass.states.get("sensor.manx_utilities_credit_balance").state) == 4.0


async def test_account_not_valid_clears_the_balance(recorder_mock, enable_custom_integrations, hass, aioclient_mock, freezer):
    freezer.move_to(NOW)
    meter = FakeMeter(aioclient_mock)
    entry = await _setup(hass)
    assert float(hass.states.get("sensor.manx_utilities_credit_balance").state) == pytest.approx(13.83)
    meter.balance = {"valid": False}
    freezer.tick(timedelta(hours=2))
    await entry.runtime_data.async_refresh()
    assert hass.states.get("sensor.manx_utilities_credit_balance").state == "unknown"
    assert hass.states.get("sensor.manx_utilities_days_of_credit_left").state == "unknown"


async def test_install_from_before_the_balance_finds_its_meter_id(recorder_mock, enable_custom_integrations, hass, aioclient_mock, freezer):
    """Resource ids already stored, no meter id yet: it picks the same meter, even with two on the account."""
    freezer.move_to(NOW)
    meter = FakeMeter(aioclient_mock)
    meter.entities.append(_meter("second-ve", "Holiday cottage", "kwh-2", "cost-2"))
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id="me@example.com",
        data={"username": "me@example.com", "password": "pw",
              "kwh_resource_id": KWH_RESOURCE_ID, "cost_resource_id": COST_RESOURCE_ID},
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert entry.data["virtual_entity_id"] == VE_ID


# ---- v0.7 ---------------------------------------------------------------------


async def test_year_sensors(recorder_mock, enable_custom_integrations, hass, aioclient_mock, freezer):
    freezer.move_to(NOW)
    meter = FakeMeter(aioclient_mock)
    meter.first_data = datetime(2025, 3, 1, tzinfo=UTC)
    await _setup(hass)
    # 1 Jan to 20 Dec 12:00 is 353 days + 12 h at 1 kWh and 30p per hour
    hours = 353 * 24 + 12
    assert float(hass.states.get("sensor.manx_utilities_kwh_this_year").state) == pytest.approx(hours, abs=0.01)
    # the monthly cost figures include the standing charge for every day (1 Jan to 20 Dec = 354),
    # so it must not be added a second time for the months since the tariff dates begin
    assert float(hass.states.get("sensor.manx_utilities_cost_this_year").state) == pytest.approx(
        hours * 0.30 + 354 * 0.252, abs=0.01
    )
    # last year: 1 Mar to 31 Dec 2025 is 306 days
    assert float(hass.states.get("sensor.manx_utilities_kwh_last_year").state) == pytest.approx(306 * 24, abs=0.01)
    assert float(hass.states.get("sensor.manx_utilities_cost_last_year").state) == pytest.approx(306 * 24 * 0.30 + 306 * 0.252, abs=0.01)


async def test_year_requests_happen_once_a_day(recorder_mock, enable_custom_integrations, hass, aioclient_mock, freezer):
    freezer.move_to(NOW)
    FakeMeter(aioclient_mock)
    entry = await _setup(hass)

    def monthly_calls():
        return len([c for c in aioclient_mock.mock_calls if "P1M" in str(c[1])])

    first = monthly_calls()
    assert first == 4  # this year and last year, kWh and cost
    freezer.tick(timedelta(minutes=16))
    await entry.runtime_data.async_refresh()
    assert monthly_calls() == first


async def test_year_sensors_unknown_when_the_monthly_data_is_refused(recorder_mock, enable_custom_integrations, hass, aioclient_mock, freezer):
    freezer.move_to(NOW)
    meter = FakeMeter(aioclient_mock)
    meter.reject_monthly = True
    entry = await _setup(hass)
    assert entry.state is ConfigEntryState.LOADED
    for key in ("kwh_this_year", "cost_this_year", "kwh_last_year", "cost_last_year"):
        assert hass.states.get(f"sensor.manx_utilities_{key}").state == "unknown"
    assert float(hass.states.get("sensor.manx_utilities_kwh_this_month").state) == pytest.approx(468.0)


async def test_year_in_january_has_no_finished_months_yet(recorder_mock, enable_custom_integrations, hass, aioclient_mock, freezer):
    jan = datetime(2027, 1, 5, 12, 10, tzinfo=UTC)
    freezer.move_to(jan)
    meter = FakeMeter(aioclient_mock)
    meter.arrived_until = jan.replace(minute=0)
    meter.first_data = datetime(2026, 1, 1, tzinfo=UTC)
    await _setup(hass)
    # 1 to 5 Jan 12:00 = 4 days + 12 h; last year is all of 2026
    assert float(hass.states.get("sensor.manx_utilities_kwh_this_year").state) == pytest.approx(4 * 24 + 12, abs=0.01)
    assert float(hass.states.get("sensor.manx_utilities_kwh_last_year").state) == pytest.approx(365 * 24, abs=0.01)


def _seed(hass, statistic_id, unit, unit_class, name, last_hour, total):
    meta = StatisticMetaData(
        mean_type=StatisticMeanType.NONE, has_sum=True, name=name,
        source=DOMAIN, statistic_id=statistic_id, unit_class=unit_class, unit_of_measurement=unit,
    )
    async_add_external_statistics(
        hass, meta, [StatisticData(start=last_hour, state=total, sum=total)]
    )


async def _seed_both(hass, last_hour, kwh_total, cost_total):
    _seed(hass, STAT_KWH, "kWh", "energy", "Manx Utilities Grid", last_hour, kwh_total)
    _seed(hass, STAT_COST, "GBP", None, "Manx Utilities Grid Cost", last_hour, cost_total)
    await async_wait_recording_done(hass)


async def test_catch_up_fills_a_long_outage_and_continues_the_totals(recorder_mock, enable_custom_integrations, hass, aioclient_mock, freezer, monkeypatch):
    import custom_components.manx_utilities.coordinator as coord
    from homeassistant.components import persistent_notification
    monkeypatch.setattr(coord, "BACKFILL_PAUSE", 0)
    messages = []
    monkeypatch.setattr(persistent_notification, "async_create", lambda hass, message, **kw: messages.append(message))
    freezer.move_to(NOW)
    FakeMeter(aioclient_mock)
    # Home Assistant was off after 5 Dec 23:00; the live window starts on 17 Dec
    await _seed_both(hass, datetime(2026, 12, 5, 23, tzinfo=UTC), 1000.0, 500.0)
    entry = await _setup(hass)
    assert entry.state is ConfigEntryState.LOADED
    since = datetime(2026, 12, 5, tzinfo=UTC)
    kwh = await _stats(hass, STAT_KWH, since)
    cost = await _stats(hass, STAT_COST, since)
    assert kwh[datetime(2026, 12, 5, 23, tzinfo=UTC)] == 1000.0
    assert kwh[datetime(2026, 12, 6, 0, tzinfo=UTC)] == 1001.0
    assert kwh[datetime(2026, 12, 16, 23, tzinfo=UTC)] == pytest.approx(1000.0 + 11 * 24)
    assert kwh[datetime(2026, 12, 17, 0, tzinfo=UTC)] == pytest.approx(1000.0 + 11 * 24 + 1)  # no jump
    assert kwh[datetime(2026, 12, 20, 11, tzinfo=UTC)] == pytest.approx(1000.0 + 11 * 24 + 84)
    # 30p an hour plus a standing charge at midnight of each of the 11 days filled
    assert cost[datetime(2026, 12, 16, 23, tzinfo=UTC)] == pytest.approx(500.0 + 11 * 24 * 0.30 + 11 * 0.252)
    assert any("had no updates from 2026-12-06 to 2026-12-16" in m for m in messages)


async def test_no_catch_up_when_nothing_has_been_imported_yet(recorder_mock, enable_custom_integrations, hass, aioclient_mock, freezer):
    freezer.move_to(NOW)
    FakeMeter(aioclient_mock)
    await _setup(hass)
    assert min(await _stats(hass, STAT_KWH, datetime(2026, 11, 1, tzinfo=UTC))) == datetime(2026, 12, 17, tzinfo=UTC)


async def test_catch_up_leaves_a_too_long_gap_to_the_import_action(recorder_mock, enable_custom_integrations, hass, aioclient_mock, freezer, monkeypatch):
    from homeassistant.components import persistent_notification
    messages = []
    monkeypatch.setattr(persistent_notification, "async_create", lambda hass, message, **kw: messages.append(message))
    freezer.move_to(NOW)
    FakeMeter(aioclient_mock)
    await _seed_both(hass, datetime(2026, 9, 30, 23, tzinfo=UTC), 1000.0, 500.0)
    entry = await _setup(hass)
    freezer.tick(timedelta(minutes=16))
    await entry.runtime_data.async_refresh()
    kwh = await _stats(hass, STAT_KWH, datetime(2026, 9, 1, tzinfo=UTC))
    assert max(h for h in kwh if h < datetime(2026, 12, 17, tzinfo=UTC)) == datetime(2026, 9, 30, 23, tzinfo=UTC)
    told = [m for m in messages if "Import history" in m]
    assert len(told) == 1 and "2026-09-01" in told[0]  # said once, not every poll


async def test_catch_up_retries_in_an_hour_when_the_meter_cannot_be_read(recorder_mock, enable_custom_integrations, hass, aioclient_mock, freezer, monkeypatch, caplog):
    import custom_components.manx_utilities.coordinator as coord
    monkeypatch.setattr(coord, "BACKFILL_PAUSE", 0)
    freezer.move_to(NOW)
    meter = FakeMeter(aioclient_mock)
    meter.reject_before = datetime(2026, 12, 17, tzinfo=UTC)  # only the live window can be read
    await _seed_both(hass, datetime(2026, 12, 5, 23, tzinfo=UTC), 1000.0, 500.0)
    entry = await _setup(hass)
    assert entry.state is ConfigEntryState.LOADED  # the regular update still works
    assert float(hass.states.get("sensor.manx_utilities_kwh_today").state) == 12.0
    assert "Could not read the missing days" in caplog.text
    since = datetime(2026, 12, 5, tzinfo=UTC)
    assert datetime(2026, 12, 6, tzinfo=UTC) not in await _stats(hass, STAT_KWH, since)

    meter.reject_before = None
    freezer.tick(timedelta(minutes=16))
    await entry.runtime_data.async_refresh()
    assert datetime(2026, 12, 6, tzinfo=UTC) not in await _stats(hass, STAT_KWH, since)  # not before the hour is up
    freezer.tick(timedelta(hours=1))
    await entry.runtime_data.async_refresh()
    assert (await _stats(hass, STAT_KWH, since))[datetime(2026, 12, 16, 23, tzinfo=UTC)] == pytest.approx(1000.0 + 11 * 24)


async def test_reconfigure_changes_the_password(recorder_mock, enable_custom_integrations, hass, aioclient_mock, freezer):
    freezer.move_to(NOW)
    meter = FakeMeter(aioclient_mock)
    entry = await _setup(hass)
    result = await entry.start_reconfigure_flow(hass)
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "reconfigure"
    meter.fail_auth = True
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"password": "wrong"})
    assert result["errors"] == {"base": "invalid_auth"}
    assert entry.data["password"] == "pw"
    meter.fail_auth = False
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"password": "new-pw"})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "reconfigure_successful"
    assert entry.data["password"] == "new-pw"
    assert entry.data["username"] == "me@example.com"
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED


def test_a_tariff_with_several_rates_has_no_single_unit_rate():
    from custom_components.manx_utilities.coordinator import parse_tariffs

    rows = [{
        "from": "2026-10-01 00:00:00",
        "plan": [{"planDetail": [{"standing": "25.2"}, {"rate": "35.0"}, {"rate": "12.0"}]}],
        "currentRates": {"rate": 35.0, "standingCharge": 25.2},
    }]
    (start, standing, rate), = parse_tariffs(rows)
    assert standing == 25.2 and rate is None
    flat = [{"from": "2026-10-01", "plan": [{"planDetail": [{"standing": "25.2"}, {"rate": "29.2"}]}]}]
    assert parse_tariffs(flat)[0][2] == 29.2


# ---- v0.8: the standing charge before the first known tariff ---------------------


def _capture_notifications(monkeypatch):
    from homeassistant.components import persistent_notification
    messages = []
    monkeypatch.setattr(persistent_notification, "async_create", lambda hass, message, **kw: messages.append(message))
    return messages


async def test_backfill_works_out_older_standing_charges_from_the_monthly_totals(recorder_mock, enable_custom_integrations, hass, aioclient_mock, freezer, monkeypatch):
    import custom_components.manx_utilities.coordinator as coord
    monkeypatch.setattr(coord, "BACKFILL_PAUSE", 0)
    messages = _capture_notifications(monkeypatch)
    freezer.move_to(NOW)
    meter = FakeMeter(aioclient_mock)
    meter.first_data = datetime(2026, 11, 5, tzinfo=UTC)
    meter.tariffs = [("2026-12-10 00:00:00", "25.20", "29.20")]  # the November tariff is unknown
    entry = await _setup(hass)
    await _backfill(hass, entry, start_date="2026-11-05")
    cost = await _stats(hass, STAT_COST, datetime(2026, 11, 1, tzinfo=UTC))
    # November (26 days from the 5th): 30p an hour plus 25.2p a day, as the app's month shows it
    assert cost[datetime(2026, 11, 30, 23, tzinfo=UTC)] == pytest.approx(26 * 24 * 0.30 + 26 * 0.252, abs=0.01)
    step = cost[datetime(2026, 11, 20, 0, tzinfo=UTC)] - cost[datetime(2026, 11, 19, 23, tzinfo=UTC)]
    assert step == pytest.approx(0.30 + 0.252)
    # December before the tariff starts (1st to 9th) is not a whole month: left alone
    step = cost[datetime(2026, 12, 5, 0, tzinfo=UTC)] - cost[datetime(2026, 12, 4, 23, tzinfo=UTC)]
    assert step == pytest.approx(0.30)
    assert "worked out from the app's monthly totals" in messages[-1]
    assert "from 2026-11-05" in messages[-1]


async def test_a_month_with_an_odd_figure_is_left_alone_and_named(recorder_mock, enable_custom_integrations, hass, aioclient_mock, freezer, monkeypatch):
    import custom_components.manx_utilities.coordinator as coord
    monkeypatch.setattr(coord, "BACKFILL_PAUSE", 0)
    messages = _capture_notifications(monkeypatch)
    freezer.move_to(NOW)
    meter = FakeMeter(aioclient_mock)
    meter.first_data = datetime(2026, 11, 5, tzinfo=UTC)
    meter.tariffs = [("2026-12-10 00:00:00", "25.20", "29.20")]
    meter.monthly_extra_pence = {(2026, 11): 100000}  # £1000 extra: clearly wrong
    entry = await _setup(hass)
    await _backfill(hass, entry, start_date="2026-11-05")
    cost = await _stats(hass, STAT_COST, datetime(2026, 11, 1, tzinfo=UTC))
    assert cost[datetime(2026, 11, 30, 23, tzinfo=UTC)] == pytest.approx(26 * 24 * 0.30, abs=0.01)
    assert "2026-11" in messages[-1] and "looked wrong" in messages[-1]


async def test_backfill_still_works_when_the_monthly_totals_cannot_be_read(recorder_mock, enable_custom_integrations, hass, aioclient_mock, freezer, monkeypatch, caplog):
    import custom_components.manx_utilities.coordinator as coord
    monkeypatch.setattr(coord, "BACKFILL_PAUSE", 0)
    messages = _capture_notifications(monkeypatch)
    freezer.move_to(NOW)
    meter = FakeMeter(aioclient_mock)
    meter.first_data = datetime(2026, 11, 5, tzinfo=UTC)
    meter.tariffs = [("2026-12-10 00:00:00", "25.20", "29.20")]
    meter.reject_monthly = True
    entry = await _setup(hass)
    await _backfill(hass, entry, start_date="2026-11-05")
    cost = await _stats(hass, STAT_COST, datetime(2026, 11, 1, tzinfo=UTC))
    assert cost[datetime(2026, 11, 30, 23, tzinfo=UTC)] == pytest.approx(26 * 24 * 0.30, abs=0.01)
    assert "Imported 2026-11-05" in messages[-1] and "2026-11" in messages[-1]
    assert "Could not read the monthly totals" in caplog.text


async def test_whole_months_across_years_are_each_worked_out(recorder_mock, enable_custom_integrations, hass, aioclient_mock, freezer, monkeypatch):
    """A different charge in each month comes out right, including across a New Year."""
    import custom_components.manx_utilities.coordinator as coord
    monkeypatch.setattr(coord, "BACKFILL_PAUSE", 0)
    jan = datetime(2027, 1, 20, 12, 10, tzinfo=UTC)
    freezer.move_to(jan)
    meter = FakeMeter(aioclient_mock)
    meter.arrived_until = jan.replace(minute=0)
    meter.first_data = datetime(2026, 11, 1, tzinfo=UTC)
    meter.tariffs = [("2027-01-01 00:00:00", "25.20", "29.20")]
    meter.monthly_extra_pence = {(2026, 12): 31 * 3.0}  # December's charge is 3p a day higher
    entry = await _setup(hass)
    await _backfill(hass, entry, start_date="2026-11-01")
    cost = await _stats(hass, STAT_COST, datetime(2026, 10, 31, tzinfo=UTC))
    dec = cost[datetime(2026, 12, 15, 0, tzinfo=UTC)] - cost[datetime(2026, 12, 14, 23, tzinfo=UTC)]
    nov = cost[datetime(2026, 11, 15, 0, tzinfo=UTC)] - cost[datetime(2026, 11, 14, 23, tzinfo=UTC)]
    assert nov == pytest.approx(0.30 + 0.252)
    assert dec == pytest.approx(0.30 + 0.282)


async def test_monthly_totals_that_do_not_line_up_are_not_used(recorder_mock, enable_custom_integrations, hass, aioclient_mock, freezer, monkeypatch):
    """If the monthly kWh doesn't match what was imported, the month is not matched up and is skipped."""
    import custom_components.manx_utilities.coordinator as coord
    monkeypatch.setattr(coord, "BACKFILL_PAUSE", 0)
    messages = _capture_notifications(monkeypatch)
    freezer.move_to(NOW)
    meter = FakeMeter(aioclient_mock)
    meter.first_data = datetime(2026, 11, 5, tzinfo=UTC)
    meter.tariffs = [("2026-12-10 00:00:00", "25.20", "29.20")]
    original = meter._monthly
    meter._monthly = lambda frm, to, is_kwh: [[ts, v * 1.5] if is_kwh else [ts, v] for ts, v in original(frm, to, is_kwh)]
    entry = await _setup(hass)
    await _backfill(hass, entry, start_date="2026-11-05")
    cost = await _stats(hass, STAT_COST, datetime(2026, 11, 1, tzinfo=UTC))
    assert cost[datetime(2026, 11, 30, 23, tzinfo=UTC)] == pytest.approx(26 * 24 * 0.30, abs=0.01)
    assert "2026-11" in messages[-1]


# ---- hardening (v0.8.1) ----

async def test_import_history_is_admin_only(recorder_mock, enable_custom_integrations, hass, aioclient_mock, freezer, hass_read_only_user):
    from homeassistant.core import Context
    from homeassistant.exceptions import Unauthorized

    freezer.move_to(NOW)
    FakeMeter(aioclient_mock)
    await _setup(hass)
    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            DOMAIN, "backfill", {"start_date": "2026-11-20"},
            blocking=True, context=Context(user_id=hass_read_only_user.id),
        )


async def test_import_start_date_cannot_be_absurdly_old(recorder_mock, enable_custom_integrations, hass, aioclient_mock, freezer):
    from homeassistant.exceptions import ServiceValidationError

    freezer.move_to(NOW)
    FakeMeter(aioclient_mock)
    await _setup(hass)
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "backfill", {"start_date": "1990-01-01"}, blocking=True)


async def test_redirect_on_login_is_refused_and_not_followed(recorder_mock, enable_custom_integrations, hass, aioclient_mock, freezer):
    freezer.move_to(NOW)
    FakeMeter(aioclient_mock)
    aioclient_mock.clear_requests()
    aioclient_mock.post(re.compile(".*/auth$"), status=307, headers={"Location": "https://evil.example/steal"})
    entry = await _setup(hass)
    assert entry.state is ConfigEntryState.SETUP_RETRY  # cannot connect, not "wrong password"
    assert all("evil.example" not in str(c[1]) for c in aioclient_mock.mock_calls)


async def test_first_account_keeps_original_statistics_ids_and_generic_title(recorder_mock, enable_custom_integrations, hass, aioclient_mock, freezer):
    freezer.move_to(NOW)
    FakeMeter(aioclient_mock)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"username": "me@example.com", "password": "pw"}
    )
    if result["type"] is FlowResultType.FORM:  # meter-choice step
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"meter": next(iter(result["data_schema"].schema["meter"].container))})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Manx Utilities"
    assert result["data"]["statistics_key"] == ""  # the original ids, nothing to migrate


async def test_second_account_gets_its_own_statistics_ids(recorder_mock, enable_custom_integrations, hass, aioclient_mock, freezer):
    freezer.move_to(NOW)
    FakeMeter(aioclient_mock)
    first = await _setup(hass)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"username": "friend@example.com", "password": "pw"}
    )
    if result["type"] is FlowResultType.FORM:
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"meter": next(iter(result["data_schema"].schema["meter"].container))})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    key = result["data"]["statistics_key"]
    assert key
    await hass.async_block_till_done()
    second = hass.config_entries.async_entries(DOMAIN)[-1]
    assert first.runtime_data.stat_kwh == "manx_utilities:grid_kwh"
    assert second.runtime_data.stat_kwh == f"manx_utilities:{key}_grid_kwh"
    assert second.runtime_data.stat_cost == f"manx_utilities:{key}_grid_cost"
    assert first.runtime_data.stat_kwh != second.runtime_data.stat_kwh


async def test_same_account_cannot_be_added_twice(recorder_mock, enable_custom_integrations, hass, aioclient_mock, freezer):
    freezer.move_to(NOW)
    FakeMeter(aioclient_mock)
    await _setup(hass)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"username": "ME@example.com", "password": "pw"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_diagnostics_hide_account_details(recorder_mock, enable_custom_integrations, hass, aioclient_mock, freezer):
    from custom_components.manx_utilities.diagnostics import async_get_config_entry_diagnostics

    freezer.move_to(NOW)
    FakeMeter(aioclient_mock)
    entry = await _setup(hass)
    diag = await async_get_config_entry_diagnostics(hass, entry)
    text = str(diag)
    assert "me@example.com" not in text
    assert entry.data["password"] not in text
    for key in ("kwh_resource", "cost_resource", "entity_id"):
        if entry.data.get(key):
            assert str(entry.data[key]) not in text
    assert diag["statistic_ids"] == ["manx_utilities:grid_kwh", "manx_utilities:grid_cost"]
    assert "data_up_to" in diag


async def test_old_entry_titled_with_email_is_renamed(recorder_mock, enable_custom_integrations, hass, aioclient_mock, freezer):
    freezer.move_to(NOW)
    FakeMeter(aioclient_mock)
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id="me@example.com", title="me@example.com",
        data={"username": "me@example.com", "password": "pw"},
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.title == "Manx Utilities"
