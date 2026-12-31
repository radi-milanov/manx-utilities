"""Polls the meter and keeps Home Assistant's statistics in step with it."""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, time, timedelta
import logging
from typing import Any

from homeassistant.components import persistent_notification
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import StatisticData, StatisticMetaData
from homeassistant.components.recorder.statistics import (
    StatisticMeanType,
    async_add_external_statistics,
    statistics_during_period,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError, ServiceValidationError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import CannotConnect, InvalidAuth, ManxUtilitiesApi
from .const import (
    BACKFILL_DEFAULT_START,
    BACKFILL_MIN_START,
    BACKFILL_PLANS,
    CATCHUP_MAX_DAYS,
    DOMAIN,
    LOOKBACK_DAYS,
    METER_TIMEZONE,
    CONF_STATS_KEY,
    UPDATE_INTERVAL,
    statistic_ids,
)

_LOGGER = logging.getLogger(__name__)

TIME_FMT = "%Y-%m-%dT%H:%M:%S"
HISTORY_DAYS = 45  # how far back to look for the running total before the window
SLOT = timedelta(minutes=30)
BACKFILL_PAUSE = 0.2  # seconds between history requests, to be gentle with the API

# name, unit and unit class of the two long-term statistics
def stat_info(key: str | None) -> dict[str, tuple[str, str, str | None]]:
    """Name, unit and unit class of the two long-term statistics of one entry."""
    kwh_id, cost_id = statistic_ids(key)
    suffix = f" ({key})" if key else ""
    return {
        kwh_id: (f"Manx Utilities Grid{suffix}", "kWh", "energy"),
        cost_id: (f"Manx Utilities Grid Cost{suffix}", "GBP", None),
    }

# (first day it applies, standing charge in pence per day, unit rate in pence per kWh)
Tariff = tuple[date, float | None, float | None]


def parse_ts(value: Any) -> datetime | None:
    """Reading timestamp (epoch seconds/ms, or ISO text) -> aware UTC datetime."""
    try:
        if isinstance(value, (int, float)) or (
            isinstance(value, str) and value.replace(".", "", 1).isdigit()
        ):
            number = float(value)
            if number > 1e11:
                number /= 1000.0
            return datetime.fromtimestamp(number, UTC)
        parsed = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except (ValueError, OverflowError, OSError):
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(UTC)


def hourly_sums(readings: list[list[Any]], scale: float, until: datetime) -> dict[datetime, float]:
    """Add half-hour readings into UTC hours; hours that haven't started are dropped."""
    out: dict[datetime, float] = {}
    for row in readings:
        if len(row) < 2 or row[1] is None:
            continue
        stamp = parse_ts(row[0])
        if stamp is None or stamp > until:
            continue
        hour = stamp.replace(minute=0, second=0, microsecond=0)
        out[hour] = out.get(hour, 0.0) + float(row[1]) * scale
    return out


def total_between(
    readings: list[list[Any]], scale: float, start: datetime, end: datetime
) -> float:
    """Sum readings whose time is in [start, end)."""
    total = 0.0
    for row in readings:
        if len(row) < 2 or row[1] is None:
            continue
        stamp = parse_ts(row[0])
        if stamp is not None and start <= stamp < end:
            total += float(row[1]) * scale
    return total


def data_up_to(readings: list[list[Any]]) -> datetime | None:
    """End of the latest half hour that has real data (the API pads the rest with zeros)."""
    latest = None
    for row in readings:
        if len(row) < 2 or not row[1]:
            continue
        stamp = parse_ts(row[0])
        if stamp is not None and (latest is None or stamp > latest):
            latest = stamp
    return latest + SLOT if latest else None


def _to_float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def parse_tariffs(rows: list[dict[str, Any]]) -> list[Tariff]:
    """Tariff periods from the API, oldest first. Rates are pence."""
    out: list[Tariff] = []
    for item in rows:
        standing = rate = None
        rates: set[float] = set()
        for plan in item.get("plan") or []:
            for detail in plan.get("planDetail") or []:
                if "standing" in detail:
                    standing = _to_float(detail["standing"])
                if "rate" in detail and (value := _to_float(detail["rate"])) is not None:
                    rates.add(value)
        current = item.get("currentRates") or {}
        if standing is None:
            standing = _to_float(current.get("standingCharge"))
        if len(rates) == 1:
            rate = rates.pop()
        elif not rates:
            rate = _to_float(current.get("rate"))
        # several different rates (e.g. day/night): there is no single unit rate to show
        if standing is None and rate is None:
            continue
        try:
            start = date.fromisoformat(str(item.get("from", ""))[:10])
        except ValueError:
            start = date.min
        out.append((start, standing, rate))
    return sorted(out, key=lambda t: t[0])


def tariff_on(tariffs: list[Tariff], day: date) -> tuple[float | None, float | None]:
    """(standing pence/day, rate pence/kWh) in force on a day."""
    if not tariffs:
        return None, None
    applicable = [t for t in tariffs if t[0] <= day]
    chosen = applicable[-1] if applicable else tariffs[0]
    return chosen[1], chosen[2]


def standing_on(tariffs: list[Tariff], day: date) -> float | None:
    """Standing charge (pence/day) on a day, only from the first known tariff onwards."""
    if not tariffs or day < tariffs[0][0]:
        return None
    return tariff_on(tariffs, day)[0]


class ManxUtilitiesCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Fetches readings and rewrites recent statistics each time."""

    config_entry: ConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        api: ManxUtilitiesApi,
        kwh_id: str,
        cost_id: str,
        entity_id: str,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=UPDATE_INTERVAL,
        )
        self.api = api
        self._kwh_id = kwh_id
        self._cost_id = cost_id
        self._entity_id = entity_id
        key = entry.data.get(CONF_STATS_KEY)
        self.stat_kwh, self.stat_cost = statistic_ids(key)
        self._stat_info = stat_info(key)
        self._balance: float | None = None
        self._balance_ok: bool | None = None  # None = not tried yet
        self._balance_tried: datetime | None = None  # last look while it wasn't working
        self._years: dict[str, Any] | None = None
        self._catchup_retry: datetime | None = None
        self._catchup_told = False
        self._tz = None
        self._tariffs: list[Tariff] = []
        # Readings from the start of the week/month up to the rewritten window. They
        # don't change once delivered, so they are fetched once a day, not every poll.
        self._older: dict[str, Any] | None = None
        self._tariff_day: date | None = None  # the day the tariff was last read
        self._stats_lock = asyncio.Lock()  # one writer of the running totals at a time
        self.backfill_running = False

    @property
    def has_balance(self) -> bool:
        """True once this account has shown a working prepayment balance."""
        return bool(self._balance_ok)

    async def _read_balance(self, now_utc: datetime) -> float | None:
        """Prepayment credit in pounds (negative if in debt); the last known value on a hiccup.

        Accounts without a prepayment balance are only asked once an hour, quietly.
        """
        if (
            not self._balance_ok
            and self._balance_tried
            and now_utc - self._balance_tried < timedelta(hours=1)
        ):
            return None
        try:
            data = await self.api.balance(self._entity_id)
        except InvalidAuth as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except CannotConnect as err:
            if self._balance_ok:
                _LOGGER.warning(
                    "Could not read the credit balance (%s); keeping the last value", err
                )
                return self._balance
            _LOGGER.debug("No prepayment balance available (%s)", err)
            self._balance_tried = now_utc
            return None
        if not data.get("valid", True):
            self._balance = None
            self._balance_tried = now_utc
            return None
        value = _to_float(data.get("balance"))
        if value is None:
            self._balance_tried = now_utc
            return self._balance
        self._balance_ok = True
        if str(data.get("displayBalance", "")).strip().upper().endswith("DR"):
            value = -abs(value)
        self._balance = value
        return value

    async def _local_tz(self):
        if self._tz is None:
            self._tz = await dt_util.async_get_time_zone(METER_TIMEZONE)
        return self._tz or dt_util.get_default_time_zone()

    async def _async_update_data(self) -> dict[str, Any]:
        tz = await self._local_tz()
        utc = UTC

        now_utc = dt_util.utcnow()
        today = now_utc.astimezone(tz).date()
        window_start = datetime.combine(today - timedelta(days=LOOKBACK_DAYS), time(), tz)
        today_start = datetime.combine(today, time(), tz)
        yesterday_start = datetime.combine(today - timedelta(days=1), time(), tz)
        tomorrow_start = datetime.combine(today + timedelta(days=1), time(), tz)

        start = window_start.strftime(TIME_FMT)
        end = today.strftime("%Y-%m-%d") + "T23:59:59"
        try:
            kwh = await self.api.readings(self._kwh_id, start, end)
            cost = await self.api.readings(self._cost_id, start, end)
        except InvalidAuth as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except CannotConnect as err:
            raise UpdateFailed(f"Meter API unavailable: {err}") from err

        # This week (Monday first, as in the app) and this month so far
        week_start = today - timedelta(days=today.weekday())
        month_start = today.replace(day=1)
        period_start = min(week_start, month_start)
        window_day = window_start.date()
        older_kwh, older_cost = await self._older_readings(period_start, window_day, today)

        # The tariff hardly ever changes: read it once a day (or until we have one).
        # It is secondary, so if it can't be read the last known one is kept.
        if not self._tariffs or self._tariff_day != today:
            try:
                tariffs = parse_tariffs(await self.api.tariff(self._cost_id))
                if tariffs:
                    self._tariffs = tariffs
                    self._tariff_day = today
            except InvalidAuth as err:
                raise ConfigEntryAuthFailed(str(err)) from err
            except CannotConnect as err:
                _LOGGER.warning("Could not read the tariff (%s); using the last known one", err)
        if not self._tariffs:
            _LOGGER.warning("No tariff known yet, so the standing charge is left out")

        balance = await self._read_balance(now_utc)

        # Standing charge in pounds, per local day, from the earliest day needed to today
        standing_by_day: dict[date, float] = {}
        first_day = min(period_start, window_day)
        for offset in range((today - first_day).days + 1):
            day = first_day + timedelta(days=offset)
            standing_pence = standing_on(self._tariffs, day)
            if standing_pence:
                standing_by_day[day] = standing_pence / 100.0

        try:
            await self._catch_up(now_utc, window_start.astimezone(utc), tz, window_day)
        except ConfigEntryAuthFailed:
            raise
        except Exception as err:  # noqa: BLE001 - the regular update goes on regardless
            _LOGGER.warning("Could not fill the gap in the history: %s", err)
            self._catchup_retry = now_utc + timedelta(hours=1)

        imported: dict[str, int] = {}
        try:
            standing_hours: dict[datetime, float] = {}
            for day, pounds in standing_by_day.items():
                if day < window_day:
                    continue  # only the rewritten window gets the standing charge
                midnight = datetime.combine(day, time(), tz).astimezone(utc)
                hour = midnight.replace(minute=0, second=0, microsecond=0)
                standing_hours[hour] = standing_hours.get(hour, 0.0) + pounds
            async with self._stats_lock:
                imported = await self._import(kwh, cost, standing_hours, now_utc)
        except Exception as err:  # noqa: BLE001 - sensors should still update
            _LOGGER.warning("Could not update statistics: %s", err)

        up_to = data_up_to(kwh)
        standing_today, rate_today = tariff_on(self._tariffs, today)
        _LOGGER.debug(
            "Poll ok: %d kWh and %d cost half-hours fetched from %s, data up to %s, "
            "tariff %s p/day + %s p/kWh, hourly statistics rewritten: %s",
            len(kwh),
            len(cost),
            start,
            up_to,
            standing_today,
            rate_today,
            imported or "none",
        )

        t0, t1, y0 = (
            today_start.astimezone(utc),
            tomorrow_start.astimezone(utc),
            yesterday_start.astimezone(utc),
        )
        def period(first: date) -> tuple[float | None, float | None]:
            """(kWh, £) from a local day up to now; None if the older days are unavailable."""
            if first < window_day and older_kwh is None:
                return None, None
            p0 = datetime.combine(first, time(), tz).astimezone(utc)
            rows_kwh = (older_kwh or []) + kwh
            rows_cost = (older_cost or []) + cost
            standing = sum(v for d, v in standing_by_day.items() if d >= first)
            return (
                round(total_between(rows_kwh, 1.0, p0, t1), 3),
                round(total_between(rows_cost, 0.01, p0, t1) + standing, 2),
            )

        days_left = None
        if balance is not None:
            daily = []
            for back in range(LOOKBACK_DAYS, 0, -1):  # the last full days, standing charge included
                day = today - timedelta(days=back)
                d0 = datetime.combine(day, time(), tz).astimezone(utc)
                d1 = datetime.combine(day + timedelta(days=1), time(), tz).astimezone(utc)
                daily.append(total_between(cost, 0.01, d0, d1) + standing_by_day.get(day, 0.0))
            average = sum(daily) / len(daily)
            if balance <= 0:
                days_left = 0.0
            elif average > 0:
                days_left = round(balance / average, 1)

        kwh_week, cost_week = period(week_start)
        kwh_month, cost_month = period(month_start)
        years = await self._year_totals(today, month_start)
        kwh_year = cost_year = None
        if years and kwh_month is not None and cost_month is not None:
            kwh_year = round(years["done_kwh"] + kwh_month, 3)
            cost_year = round(years["done_cost"] + cost_month, 2)
        kwh_last_year = cost_last_year = None
        if years and years["last_kwh"] is not None:
            kwh_last_year = round(years["last_kwh"], 3)
            cost_last_year = round(years["last_cost"], 2)

        return {
            "credit_balance": round(balance, 2) if balance is not None else None,
            "credit_days_left": days_left,
            "kwh_week": kwh_week,
            "cost_week": cost_week,
            "kwh_month": kwh_month,
            "cost_month": cost_month,
            "kwh_year": kwh_year,
            "cost_year": cost_year,
            "kwh_last_year": kwh_last_year,
            "cost_last_year": cost_last_year,
            "last_poll": now_utc,
            "data_up_to": up_to,
            "unit_rate": round(rate_today / 100.0, 4) if rate_today else None,
            "standing_charge": round(standing_today / 100.0, 4) if standing_today else None,
            "kwh_today": round(total_between(kwh, 1.0, t0, t1), 3),
            "cost_today": round(
                total_between(cost, 0.01, t0, t1) + standing_by_day.get(today, 0.0), 2
            ),
            "kwh_yesterday": round(total_between(kwh, 1.0, y0, t0), 3),
            "cost_yesterday": round(
                total_between(cost, 0.01, y0, t0)
                + standing_by_day.get(today - timedelta(days=1), 0.0),
                2,
            ),
        }

    async def _older_readings(
        self, period_start: date, window_day: date, today: date
    ) -> tuple[list[list[Any]] | None, list[list[Any]] | None]:
        """Readings from period_start up to (not including) the rewritten window."""
        if period_start >= window_day:
            return [], []  # the window already covers the whole week and month
        cached = self._older
        if cached and cached["from"] == period_start and cached["built_on"] == today:
            return cached["kwh"], cached["cost"]
        # Small pieces, the same size as the recent window the API is known to accept
        kwh: list[list[Any]] = []
        cost: list[list[Any]] = []
        last_day = window_day - timedelta(days=1)
        try:
            first = period_start
            while first <= last_day:
                piece_last = min(first + timedelta(days=LOOKBACK_DAYS), last_day)
                start = first.strftime("%Y-%m-%d") + "T00:00:00"
                end = piece_last.strftime("%Y-%m-%d") + "T23:59:59"
                kwh += await self.api.readings(self._kwh_id, start, end)
                cost += await self.api.readings(self._cost_id, start, end)
                first = piece_last + timedelta(days=1)
        except InvalidAuth as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except CannotConnect as err:
            _LOGGER.warning("Could not read earlier days for the week/month totals: %s", err)
            if cached and cached["from"] == period_start:
                return cached["kwh"], cached["cost"]  # yesterday's copy is still right
            return None, None
        self._older = {
            "from": period_start,
            "built_on": today,
            "kwh": kwh,
            "cost": cost,
        }
        return kwh, cost

    async def _prior_sum(self, statistic_id: str, first_hour: datetime) -> float:
        """Running total just before the rewritten window (0 on a first import)."""
        found = await get_instance(self.hass).async_add_executor_job(
            statistics_during_period,
            self.hass,
            first_hour - timedelta(days=HISTORY_DAYS),
            first_hour,
            {statistic_id},
            "hour",
            None,
            {"sum"},
        )
        rows = [r for r in found.get(statistic_id, []) if r.get("sum") is not None]
        if not rows:
            return 0.0
        return float(max(rows, key=lambda r: r["start"])["sum"])

    async def _import(
        self,
        kwh: list[list[Any]],
        cost: list[list[Any]],
        standing_hours: dict[datetime, float],
        now_utc: datetime,
    ) -> dict[str, int]:
        cost_hours = hourly_sums(cost, 0.01, now_utc)
        for hour, pounds in standing_hours.items():
            if hour <= now_utc:
                cost_hours[hour] = cost_hours.get(hour, 0.0) + pounds
        written: dict[str, int] = {}
        for statistic_id, hours in (
            (self.stat_kwh, hourly_sums(kwh, 1.0, now_utc)),
            (self.stat_cost, cost_hours),
        ):
            if not hours:
                continue
            running = await self._prior_sum(statistic_id, min(hours))
            self._store(statistic_id, hours, running)
            written[statistic_id] = len(hours)
        return written

    def _store(self, statistic_id: str, hours: dict[datetime, float], running: float) -> float:
        """Write one row per hour as a running total starting from `running`; returns the end total."""
        name, unit, unit_class = self._stat_info[statistic_id]
        rows: list[StatisticData] = []
        for hour in sorted(hours):
            running += hours[hour]
            value = round(running, 4)
            rows.append(StatisticData(start=hour, state=value, sum=value))
        metadata = StatisticMetaData(
            mean_type=StatisticMeanType.NONE,
            has_sum=True,
            name=name,
            source=DOMAIN,
            statistic_id=statistic_id,
            unit_class=unit_class,
            unit_of_measurement=unit,
        )
        async_add_external_statistics(self.hass, metadata, rows)
        return running

    async def _year_totals(self, today: date, month_start: date) -> dict[str, Any] | None:
        """kWh and cost for the finished months of this year and for last year.

        The monthly cost figures already include the standing charge (unlike the half-hourly
        cost series), so nothing is added. One monthly request per series, once a day.
        """
        cached = self._years
        if cached and cached["day"] == today:
            return cached
        year = today.year
        out: dict[str, Any] = {
            "day": today,
            "year": year,
            "month_start": month_start,
            "done_kwh": 0.0,
            "done_cost": 0.0,
            "last_kwh": None,
            "last_cost": None,
        }

        def total(rows: list[list[Any]], scale: float) -> float:
            return sum(float(r[1]) * scale for r in rows if len(r) > 1 and r[1] is not None)

        try:
            if month_start > date(year, 1, 1):
                first, last = date(year, 1, 1), month_start - timedelta(days=1)
                start, end = f"{first}T00:00:00", f"{last}T23:59:59"
                out["done_kwh"] = total(await self.api.readings(self._kwh_id, start, end, "P1M"), 1.0)
                out["done_cost"] = total(await self.api.readings(self._cost_id, start, end, "P1M"), 0.01)
            start, end = f"{year - 1}-01-01T00:00:00", f"{year - 1}-12-31T23:59:59"
            out["last_kwh"] = total(await self.api.readings(self._kwh_id, start, end, "P1M"), 1.0)
            out["last_cost"] = total(await self.api.readings(self._cost_id, start, end, "P1M"), 0.01)
        except InvalidAuth as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except CannotConnect as err:
            _LOGGER.warning("Could not read the yearly totals (%s)", err)
            if cached and cached["year"] == year and cached["month_start"] == month_start:
                return cached  # yesterday's copy is still right
            return None
        self._years = out
        return out

    async def _last_stat_before(self, before: datetime) -> tuple[datetime | None, bool]:
        """Start of the last hourly row before `before`; True if it is further back than we fill."""

        def read(period: str, start: datetime) -> list[Any]:
            found = statistics_during_period(
                self.hass, start, before, {self.stat_kwh}, period, None, {"sum"}
            )
            return found.get(self.stat_kwh, [])

        def latest(rows: list[Any]) -> datetime:
            raw = max(r["start"] for r in rows)
            return raw if isinstance(raw, datetime) else dt_util.utc_from_timestamp(raw)

        instance = get_instance(self.hass)
        recent = await instance.async_add_executor_job(
            read, "hour", before - timedelta(days=CATCHUP_MAX_DAYS + 1)
        )
        if recent:
            return latest(recent).astimezone(UTC), False
        older = await instance.async_add_executor_job(read, "month", datetime(2000, 1, 1, tzinfo=UTC))
        if older:
            return latest(older).astimezone(UTC), True
        return None, False

    async def _catch_up(
        self, now_utc: datetime, window_start: datetime, tz, window_day: date
    ) -> None:
        """Fill the history if Home Assistant was off for longer than the rewritten window covers."""
        if self._catchup_retry and now_utc < self._catchup_retry:
            return
        last_start, too_long = await self._last_stat_before(window_start)
        if last_start is None:
            return  # nothing imported before the window: "Import history" does the first load
        begin = last_start + timedelta(hours=1)
        if not too_long and begin >= window_start:
            return  # no gap: the regular window covers everything
        first_day = begin.astimezone(tz).date()
        last_day = window_day - timedelta(days=1)
        if too_long or (window_start - begin).days + 1 > CATCHUP_MAX_DAYS:
            if not self._catchup_told:
                self._catchup_told = True
                persistent_notification.async_create(
                    self.hass,
                    f"There is a gap in the Energy history since about {first_day}, which is too "
                    "long to fill automatically. Run the action Manx Utilities: Import history "
                    f"(Developer tools > Actions) with start date {first_day}.",
                    title="Manx Utilities history",
                    notification_id=f"{DOMAIN}_catchup",
                )
            return

        try:
            kwh_rows, cost_rows = await self._fetch_history(first_day, last_day)
        except CannotConnect as err:
            _LOGGER.warning("Could not read the missing days yet (%s); will try again", err)
            self._catchup_retry = now_utc + timedelta(hours=1)
            return

        kwh_hours = {
            h: v for h, v in hourly_sums(kwh_rows, 1.0, now_utc).items() if begin <= h < window_start
        }
        cost_hours = {
            h: v for h, v in hourly_sums(cost_rows, 0.01, now_utc).items() if begin <= h < window_start
        }
        for offset in range((last_day - first_day).days + 1):
            day = first_day + timedelta(days=offset)
            pence = standing_on(self._tariffs, day)
            hour = datetime.combine(day, time(), tz).astimezone(UTC).replace(
                minute=0, second=0, microsecond=0
            )
            if pence and begin <= hour < window_start:
                cost_hours[hour] = cost_hours.get(hour, 0.0) + pence / 100.0

        def complete(hours: dict[datetime, float]) -> dict[datetime, float]:
            out: dict[datetime, float] = {}
            current = begin
            while current < window_start:
                out[current] = hours.get(current, 0.0)
                current += timedelta(hours=1)
            return out

        async with self._stats_lock:
            for statistic_id, hours in (
                (self.stat_kwh, complete(kwh_hours)),
                (self.stat_cost, complete(cost_hours)),
            ):
                self._store(statistic_id, hours, await self._prior_sum(statistic_id, begin))
            await get_instance(self.hass).async_block_till_done()
        self._catchup_retry = None
        self._catchup_told = False
        _LOGGER.info("Filled the history gap from %s to %s", first_day, last_day)
        persistent_notification.async_create(
            self.hass,
            f"Home Assistant had no updates from {first_day} to {last_day}. "
            "Those days have now been filled in from your meter.",
            title="Manx Utilities history",
            notification_id=f"{DOMAIN}_catchup",
        )

    # ---- one-off history import -------------------------------------------------

    async def backfill_range(self, start: date | None) -> tuple[date, date]:
        """First and last local day a backfill would cover (raises if there is nothing to do)."""
        tz = await self._local_tz()
        today = dt_util.utcnow().astimezone(tz).date()
        window_day = today - timedelta(days=LOOKBACK_DAYS)
        first = start or date(*BACKFILL_DEFAULT_START)
        if first < date(*BACKFILL_MIN_START):
            raise ServiceValidationError(
                f"Start date must be {date(*BACKFILL_MIN_START)} or later."
            )
        if first >= window_day:
            raise ServiceValidationError(
                f"Nothing to import: the last {LOOKBACK_DAYS + 1} days are already "
                "kept up to date automatically. Choose an earlier start date."
            )
        return first, window_day - timedelta(days=1)

    async def async_backfill(self, start: date | None) -> dict[str, Any]:
        """Load the whole history from `start` into the long-term statistics."""
        first_day, last_day = await self.backfill_range(start)
        if self.backfill_running:
            raise ServiceValidationError("A history import is already running")
        self.backfill_running = True
        try:
            return await self._backfill(first_day, last_day)
        finally:
            self.backfill_running = False

    async def _fetch_history(self, first: date, last: date) -> tuple[list, list]:
        """Hourly (or, if refused, half-hourly) readings in small pieces."""
        plan_index = 0
        kwh: list[list[Any]] = []
        cost: list[list[Any]] = []
        chunk_start, requests = first, 0
        while chunk_start <= last:
            period, days = BACKFILL_PLANS[plan_index]
            chunk_last = min(chunk_start + timedelta(days=days - 1), last)
            start = chunk_start.strftime("%Y-%m-%d") + "T00:00:00"
            end = chunk_last.strftime("%Y-%m-%d") + "T23:59:59"
            try:
                piece_kwh = await self.api.readings(self._kwh_id, start, end, period)
                piece_cost = await self.api.readings(self._cost_id, start, end, period)
            except InvalidAuth as err:
                raise ConfigEntryAuthFailed(str(err)) from err
            except CannotConnect:
                if requests == 0 and plan_index + 1 < len(BACKFILL_PLANS):
                    _LOGGER.info("The meter API refused %s readings, trying shorter pieces", period)
                    plan_index += 1
                    continue
                raise
            kwh += piece_kwh
            cost += piece_cost
            chunk_start = chunk_last + timedelta(days=1)
            requests += 1
            if requests % 20 == 0:
                _LOGGER.info("History import: read up to %s", chunk_last)
            await asyncio.sleep(BACKFILL_PAUSE)
        return kwh, cost

    async def _derive_old_standing(
        self,
        energy_cost: dict[datetime, float],
        kwh_hours: dict[datetime, float],
        tariffs: list[Tariff],
        tz,
        local_first: date,
        last_day: date,
    ) -> tuple[dict[date, float], list[str]]:
        """Standing charge (pounds per local day) for whole months before the first known tariff.

        The app's monthly cost includes the standing charge; the half-hourly cost does not.
        Each month's difference is spread evenly over its days. A month is only used if the
        monthly kWh agrees with the half-hourly kWh we imported (so the right month is
        matched). Months that are missing, don't agree or look wrong are left alone and
        returned by name.
        """
        tariff_start = tariffs[0][0] if tariffs else None

        def month_end(day: date) -> date:
            return (day.replace(day=1) + timedelta(days=32)).replace(day=1) - timedelta(days=1)

        months: list[date] = []  # first day of each month that qualifies
        cursor = local_first.replace(day=1)
        while cursor <= last_day:
            end = month_end(cursor)
            if end <= last_day and (tariff_start is None or end < tariff_start):
                months.append(cursor)
            cursor = end + timedelta(days=1)
        if not months:
            return {}, []

        monthly: dict[tuple[int, int], float] = {}
        monthly_kwh: dict[tuple[int, int], float] = {}

        def add_months(rows: list[list[Any]], scale: float, into: dict[tuple[int, int], float]) -> None:
            for row in rows:
                stamp = parse_ts(row[0]) if len(row) > 1 and row[1] is not None else None
                if stamp is None:
                    continue
                day = stamp.astimezone(tz).date()
                if day.day > 15:  # a month's start can fall in the previous local day
                    day = month_end(day) + timedelta(days=1)
                key = (day.year, day.month)
                into[key] = into.get(key, 0.0) + float(row[1]) * scale

        try:
            for year in sorted({m.year for m in months}):
                start, end = f"{year}-01-01T00:00:00", f"{year}-12-31T23:59:59"
                add_months(await self.api.readings(self._cost_id, start, end, "P1M"), 0.01, monthly)
                add_months(await self.api.readings(self._kwh_id, start, end, "P1M"), 1.0, monthly_kwh)
        except InvalidAuth as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except CannotConnect as err:
            _LOGGER.warning("Could not read the monthly totals (%s); old standing charge left out", err)
            return {}, [m.strftime("%Y-%m") for m in months]

        energy_by_month: dict[tuple[int, int], float] = {}
        for hour, pounds in energy_cost.items():
            local = hour.astimezone(tz).date()
            key = (local.year, local.month)
            energy_by_month[key] = energy_by_month.get(key, 0.0) + pounds

        kwh_by_month: dict[tuple[int, int], float] = {}
        for hour, value in kwh_hours.items():
            local = hour.astimezone(tz).date()
            key = (local.year, local.month)
            kwh_by_month[key] = kwh_by_month.get(key, 0.0) + value

        derived: dict[date, float] = {}
        skipped: list[str] = []
        for month in months:
            key = (month.year, month.month)
            first = max(month, local_first)
            days = (month_end(month) - first).days + 1
            per_day = None
            if key in monthly and key in monthly_kwh:
                ours = kwh_by_month.get(key, 0.0)
                if abs(monthly_kwh[key] - ours) <= max(0.5, 0.005 * ours):  # same month, same data
                    per_day = (monthly[key] - energy_by_month.get(key, 0.0)) / days
            if per_day is None or not 0.05 <= per_day <= 1.0:
                skipped.append(month.strftime("%Y-%m"))
                continue
            for offset in range(days):
                derived[first + timedelta(days=offset)] = per_day
        return derived, skipped

    async def _backfill(self, first_day: date, last_day: date) -> dict[str, Any]:
        tz = await self._local_tz()
        now_utc = dt_util.utcnow()
        _LOGGER.info("History import started: %s to %s", first_day, last_day)
        kwh_rows, cost_rows = await self._fetch_history(first_day, last_day)

        try:
            tariffs = parse_tariffs(await self.api.tariff(self._cost_id)) or self._tariffs
        except CannotConnect:
            tariffs = self._tariffs

        kwh_hours = hourly_sums(kwh_rows, 1.0, now_utc)
        cost_hours = hourly_sums(cost_rows, 0.01, now_utc)
        with_data = [h for h, v in kwh_hours.items() if v > 0]
        if not with_data:
            raise HomeAssistantError("The meter returned no readings for that period")
        first_hour, last_hour = min(with_data), max(kwh_hours)

        energy_cost = dict(cost_hours)  # before any standing charge is added
        # standing charge at local midnight, only from the first tariff we know about
        standing_from: date | None = None
        local_first = first_hour.astimezone(tz).date()
        for offset in range((last_day - local_first).days + 1):
            day = local_first + timedelta(days=offset)
            pence = standing_on(tariffs, day)
            if not pence:
                continue
            standing_from = standing_from or day
            midnight = datetime.combine(day, time(), tz).astimezone(UTC)
            hour = midnight.replace(minute=0, second=0, microsecond=0)
            cost_hours[hour] = cost_hours.get(hour, 0.0) + pence / 100.0

        # Months before the first known tariff: work the standing charge out from the app's
        # monthly cost, which includes it (the half-hourly cost series does not)
        derived, skipped = await self._derive_old_standing(
            energy_cost, kwh_hours, tariffs, tz, local_first, last_day
        )
        for day, pounds in derived.items():
            hour = datetime.combine(day, time(), tz).astimezone(UTC).replace(
                minute=0, second=0, microsecond=0
            )
            cost_hours[hour] = cost_hours.get(hour, 0.0) + pounds
        if derived:
            standing_from = min(min(derived), standing_from or date.max)

        # every hour gets a row, so no older value is left behind with a stale running total
        def complete(hours: dict[datetime, float], begin: datetime) -> dict[datetime, float]:
            out: dict[datetime, float] = {}
            current = begin
            while current <= last_hour:
                out[current] = hours.get(current, 0.0)
                current += timedelta(hours=1)
            return out

        near = [h for h in cost_hours if first_hour - timedelta(days=1) <= h < first_hour]
        cost_begin = min(near + [first_hour])  # the first day's standing charge may come earlier
        jobs = (
            (self.stat_kwh, complete(kwh_hours, first_hour)),
            (self.stat_cost, complete(cost_hours, cost_begin)),
        )
        totals: dict[str, float] = {}
        async with self._stats_lock:
            for statistic_id, hours in jobs:
                totals[statistic_id] = round(self._store(statistic_id, hours, 0.0), 2)
            # make sure it is stored before the next regular update reads the running total
            await get_instance(self.hass).async_block_till_done()

        _LOGGER.info("History import finished: %s", totals)
        return {
            "from": first_hour.astimezone(tz).date(),
            "to": last_day,
            "kwh": totals[self.stat_kwh],
            "cost": totals[self.stat_cost],
            "standing_from": standing_from,
            "derived_months": len({(d.year, d.month) for d in derived}),
            "skipped_months": skipped,
        }
