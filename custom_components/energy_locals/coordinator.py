"""Coordinator for the Energy Locals integration."""

import asyncio
import datetime
import logging
import math
from collections import Counter, defaultdict

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    get_last_statistics,
    statistics_during_period,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import (
    EnergyLocalsAccountError,
    EnergyLocalsAPI,
    EnergyLocalsAPIError,
    EnergyLocalsAuthError,
    EnergyLocalsRateLimitError,
)
from .const import (
    CONF_ACCOUNT,
    CONF_PRICE_SUPPLY_DOLLARS,
    CONF_PRICE_USAGE_DOLLARS,
    CONF_START_DATE,
    CONF_TARIFFS,
    DOMAIN,
    NAME,
    TZ_SYDNEY,
)
from .tariffs import tariff_for_date

_LOGGER = logging.getLogger(__name__)

# Energy Locals reports readings it has not published yet as zero, so recent days
# are fetched again on every sync. Older incomplete days are skipped unless
# rebuilding, and normal syncs refetch from the first day missing from the
# recorder within the recovery window, so late readings fill the gap.
_DATA_GRACE_DAYS = 3
_GAP_RECOVERY_DAYS = 30
_INTERVAL = datetime.timedelta(minutes=30)
# Retry transient failures for each day with doubling delays.
_RETRY_ATTEMPTS = 3
_RETRY_DELAY = 2


type EnergyLocalsConfigEntry = ConfigEntry[EnergyLocalsCoordinator]


def _interval_starts(usage_data: list) -> list[tuple[dict, datetime.datetime]]:
    """Return each interval with its local wall-clock start, skipping malformed points."""
    intervals = []
    for point in usage_data:
        try:
            start = datetime.datetime.fromisoformat(point["dateValue"])
        except KeyError, ValueError, TypeError:
            _LOGGER.debug("Skipping malformed data point: %s", point)
            continue
        intervals.append((point, start))
    return intervals


def _extract_value(point):
    """Return an interval's usage, rejecting non-numeric values."""
    value = float(point["y"])
    if not math.isfinite(value):
        raise ValueError("Usage interval did not contain a finite numeric value")
    return max(0.0, value)


def _is_day_complete(starts: list[datetime.datetime], day: datetime.date) -> bool:
    """Require each of the day's 48 wall-clock half-hours exactly once.

    Energy Locals reports 48 every day: the hour skipped when daylight saving
    starts reads zero, and the hour repeated when it ends appears once.
    """
    midnight = datetime.datetime.combine(day, datetime.time())
    expected = {midnight + index * _INTERVAL for index in range(48)}
    return len(starts) == len(expected) and set(starts) == expected


def _skip_reason(points, starts, day):
    """Return why a day cannot be imported, or None when it is complete."""
    if _is_day_complete(starts, day):
        return None
    if not points:
        return "no_data"
    if len(starts) < len(points):
        return "malformed_timestamps"
    if len(starts) != 48:
        return "unexpected_interval_count"
    return "unexpected_interval_times"


def _describe_counts(counts):
    return ", ".join(f"{key} ({days})" for key, days in counts.items()) or "none"


def _sydney_midnight(day: datetime.date) -> datetime.datetime:
    return datetime.datetime.combine(day, datetime.time(), TZ_SYDNEY)


def _hour_start(start):
    """Use standard time when a wall-clock hour repeats."""
    return start.replace(minute=0, tzinfo=TZ_SYDNEY, fold=1).astimezone(datetime.UTC)


def _hourly_usage(intervals):
    buckets = defaultdict(float)
    for point, start in intervals:
        buckets[_hour_start(start)] += _extract_value(point)
    return buckets


def _day_statistics(buckets, tariff, total_kwh, total_cost):
    """Return a day's usage and cost rows, then both totals including that day."""
    usage_stats = []
    cost_stats = []
    # The daily supply charge is added to the day's first hour.
    total_cost += tariff[CONF_PRICE_SUPPLY_DOLLARS]
    for hour in sorted(buckets):
        total_kwh += buckets[hour]
        total_cost += buckets[hour] * tariff[CONF_PRICE_USAGE_DOLLARS]
        rounded_kwh = round(total_kwh, 3)
        rounded_cost = round(total_cost, 3)
        usage_stats.append(
            StatisticData(start=hour, state=rounded_kwh, sum=rounded_kwh)
        )
        cost_stats.append(
            StatisticData(start=hour, state=rounded_cost, sum=rounded_cost)
        )
    return usage_stats, cost_stats, total_kwh, total_cost


def _result(price_kwh, total_cost, total_kwh):
    return {
        "last_synced": dt_util.now(),
        "price": price_kwh,
        "total_cost": total_cost,
        "total_kwh": total_kwh,
    }


def statistic_ids(account_id):
    statistic_base = f"{DOMAIN}:account_{account_id}"
    return f"{statistic_base}_usage", f"{statistic_base}_cost"


def rebuild_issue_id(entry):
    return f"rebuild_failed_{entry.entry_id}"


def async_create_rebuild_issue(hass, entry):
    """Report that statistics may be missing until a rebuild succeeds."""
    ir.async_create_issue(
        hass,
        DOMAIN,
        rebuild_issue_id(entry),
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="rebuild_failed",
        translation_placeholders={
            "start_date": entry.data[CONF_START_DATE],
            "title": entry.title,
        },
    )


def _statistic_metadata(
    *, name: str, statistic_id: str, unit: str, unit_class: str | None
) -> StatisticMetaData:
    """Build recorder metadata for external cumulative statistics."""
    return StatisticMetaData(
        has_sum=True,
        mean_type=StatisticMeanType.NONE,
        name=name,
        source=DOMAIN,
        statistic_id=statistic_id,
        unit_class=unit_class,
        unit_of_measurement=unit,
    )


class EnergyLocalsCoordinator(DataUpdateCoordinator[dict]):
    def __init__(
        self, hass: HomeAssistant, api: EnergyLocalsAPI, entry: EnergyLocalsConfigEntry
    ):
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=datetime.timedelta(hours=6),
        )
        self.api = api
        self.sync_summary = None
        self._rebuild_tasks = set()
        self._warned_days = set()

    async def async_force_sync(self):
        _LOGGER.info("Manual statistics rebuild requested")
        # Home Assistant serialises refreshes in their calling tasks.
        task = asyncio.current_task()
        self._rebuild_tasks.add(task)
        try:
            await self.async_refresh()
        finally:
            self._rebuild_tasks.remove(task)
        if self.last_update_success:
            ir.async_delete_issue(
                self.hass, DOMAIN, rebuild_issue_id(self.config_entry)
            )
        else:
            async_create_rebuild_issue(self.hass, self.config_entry)

    async def async_get_statistic_total(self, statistic_id):
        """Read the latest sum and start timestamp for a recorder series."""
        try:
            recorder = get_instance(self.hass)
            stats = await recorder.async_add_executor_job(
                get_last_statistics, self.hass, 1, statistic_id, True, {"sum", "start"}
            )
            if rows := stats.get(statistic_id):
                return rows[0].get("sum"), rows[0].get("start")
        except Exception as err:
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="statistic_read_failed",
                translation_placeholders={"statistic_id": statistic_id},
            ) from err
        return None, None

    async def _async_read_hourly_statistics(self, statistic_ids, start, end, columns):
        try:
            return await get_instance(self.hass).async_add_executor_job(
                statistics_during_period,
                self.hass,
                start,
                end,
                set(statistic_ids),
                "hour",
                None,
                columns,
            )
        except Exception as err:
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="statistic_read_failed",
                translation_placeholders={"statistic_id": ", ".join(statistic_ids)},
            ) from err

    async def _async_sums_before(self, statistic_ids, start):
        """Read each series' cumulative sum immediately before `start`."""
        stats = await self._async_read_hourly_statistics(
            statistic_ids, start, None, {"sum", "change"}
        )
        baselines = []
        for statistic_id in statistic_ids:
            for row in stats.get(statistic_id, []):
                if row.get("sum") is not None and row.get("change") is not None:
                    baselines.append(row["sum"] - row["change"])
                    break
            else:
                raise UpdateFailed(
                    translation_domain=DOMAIN,
                    translation_key="statistic_read_failed",
                    translation_placeholders={"statistic_id": statistic_id},
                )
        return baselines

    async def _async_first_missing_day(self, statistic_ids, first_day, end_day):
        """Return the first day before `end_day` with missing hours in either series."""
        stats = await self._async_read_hourly_statistics(
            statistic_ids,
            _sydney_midnight(first_day),
            _sydney_midnight(end_day),
            {"sum"},
        )
        recorded = set.intersection(
            *(
                {
                    row["start"]
                    for row in stats.get(statistic_id, [])
                    if row.get("sum") is not None
                }
                for statistic_id in statistic_ids
            )
        )
        day = first_day
        while day < end_day:
            expected = {
                _hour_start(
                    datetime.datetime.combine(day, datetime.time(hour))
                ).timestamp()
                for hour in range(24)
            }
            if not expected <= recorded:
                break
            day += datetime.timedelta(days=1)
        return day

    async def _async_resume_day(self, statistic_ids, start_date, last_day, today):
        """Return the first day a normal sync fetches, including any recent gap."""
        day = max(
            start_date,
            min(
                last_day + datetime.timedelta(days=1),
                today - datetime.timedelta(days=_DATA_GRACE_DAYS),
            ),
        )
        recovery_start = max(
            start_date, today - datetime.timedelta(days=_GAP_RECOVERY_DAYS)
        )
        if recovery_start < day:
            day = await self._async_first_missing_day(
                statistic_ids, recovery_start, day
            )
        return day

    async def _async_fetch_day(self, day):
        """Fetch one day's intervals, retrying transient API failures."""
        for attempt in range(_RETRY_ATTEMPTS):
            try:
                return await self.api.get_data(day)
            except EnergyLocalsAuthError as err:
                raise ConfigEntryAuthFailed(
                    translation_domain=DOMAIN, translation_key="invalid_auth"
                ) from err
            except EnergyLocalsAccountError as err:
                raise UpdateFailed(
                    translation_domain=DOMAIN, translation_key="account_access_denied"
                ) from err
            except EnergyLocalsRateLimitError as err:
                raise UpdateFailed(
                    translation_domain=DOMAIN,
                    translation_key="fetch_failed",
                    translation_placeholders={"date": day.isoformat()},
                    retry_after=math.ceil(err.retry_after) if err.retry_after else None,
                ) from err
            except EnergyLocalsAPIError as err:
                if attempt == _RETRY_ATTEMPTS - 1:
                    raise UpdateFailed(
                        translation_domain=DOMAIN,
                        translation_key="fetch_failed",
                        translation_placeholders={"date": day.isoformat()},
                    ) from err
                await asyncio.sleep(_RETRY_DELAY * 2**attempt)

    async def _async_covers_recorded_hours(self, statistic_ids, statistics, start, end):
        """Check for replacement rows for every recorded hour in the window."""
        existing = await self._async_read_hourly_statistics(
            statistic_ids, start, end, {"sum"}
        )
        replacement_starts = {row["start"].timestamp() for row in statistics}
        return all(
            row["start"] in replacement_starts
            for rows in existing.values()
            for row in rows
        )

    async def _async_cost_last_30_days(self, statistic_id):
        """Sum cost over the 30 days ending with the latest imported day.

        Return None unless every hour in the window is recorded.
        """
        await get_instance(self.hass).async_block_till_done()
        total, last_start = await self.async_get_statistic_total(statistic_id)
        if total is None:
            return None
        last_day = datetime.datetime.fromtimestamp(last_start, TZ_SYDNEY).date()
        first_day = last_day - datetime.timedelta(days=29)
        end_day = last_day + datetime.timedelta(days=1)
        if (
            await self._async_first_missing_day((statistic_id,), first_day, end_day)
            != end_day
        ):
            return None
        (baseline,) = await self._async_sums_before(
            (statistic_id,), _sydney_midnight(first_day)
        )
        return total - baseline

    def _no_valid_history(self):
        """Build the error for a first import that found nothing to write."""
        return UpdateFailed(
            translation_domain=DOMAIN,
            translation_key="no_valid_history",
            translation_placeholders={
                "days_fetched": str(self.sync_summary["days_fetched"]),
                "days_skipped": _describe_counts(self.sync_summary["days_skipped"]),
                "interval_counts": _describe_counts(
                    self.sync_summary["interval_counts"]
                ),
            },
        )

    def _warn_skipped_days(self, skipped_days):
        """Log one warning per sync, only when it skipped days not yet reported."""
        if skipped_days <= self._warned_days:
            return
        self._warned_days |= skipped_days
        _LOGGER.warning(
            "Skipped incomplete Energy Locals history. Days fetched: %s. "
            "Days skipped by reason: %s. Days by interval count: %s",
            self.sync_summary["days_fetched"],
            _describe_counts(self.sync_summary["days_skipped"]),
            _describe_counts(self.sync_summary["interval_counts"]),
        )

    def _write_statistics(self, account_id, usage_stats, cost_stats):
        """Queue imported rows for both series."""
        usage_id, cost_id = statistic_ids(account_id)
        if usage_stats:
            async_add_external_statistics(
                self.hass,
                _statistic_metadata(
                    name=f"{NAME} Usage ({account_id})",
                    statistic_id=usage_id,
                    unit="kWh",
                    unit_class="energy",
                ),
                usage_stats,
            )
            async_add_external_statistics(
                self.hass,
                _statistic_metadata(
                    name=f"{NAME} Cost ({account_id})",
                    statistic_id=cost_id,
                    unit="AUD",
                    unit_class=None,
                ),
                cost_stats,
            )

    async def _async_update_data(self):
        result = await self._perform_sync(
            force_rebuild=asyncio.current_task() in self._rebuild_tasks
        )
        result["cost_last_30_days"] = await self._async_cost_last_30_days(
            statistic_ids(self.config_entry.data[CONF_ACCOUNT])[1]
        )
        return result

    async def _perform_sync(self, *, force_rebuild=False):
        # Diagnostics publish this summary, so it holds only counts and reasons.
        summary = self.sync_summary = {
            "days_fetched": 0,
            "days_skipped": Counter(),
            "interval_counts": Counter(),
        }
        entry = self.config_entry
        conf = entry.data
        start_date = datetime.date.fromisoformat(conf[CONF_START_DATE])
        tariffs = entry.options[CONF_TARIFFS]

        account_id = conf[CONF_ACCOUNT]
        usage_id, cost_id = statistic_ids(account_id)

        db_kwh, last_usage_ts = await self.async_get_statistic_total(usage_id)
        db_cost, last_cost_ts = await self.async_get_statistic_total(cost_id)

        total_kwh = db_kwh if db_kwh is not None else 0.0
        total_cost = db_cost if db_cost is not None else 0.0

        today = datetime.datetime.now(TZ_SYDNEY).date()
        today_start = _sydney_midnight(today)
        price_kwh = tariff_for_date(tariffs, today)[CONF_PRICE_USAGE_DOLLARS]
        last_day = (
            datetime.datetime.fromtimestamp(last_usage_ts, TZ_SYDNEY).date()
            if last_usage_ts and last_cost_ts
            else None
        )

        if last_day and not force_rebuild:
            day = await self._async_resume_day(
                (usage_id, cost_id), start_date, last_day, today
            )
            if day <= last_day:
                # Rows are keyed by hour, so the refetched days replace their rows.
                total_kwh, total_cost = await self._async_sums_before(
                    (usage_id, cost_id), _sydney_midnight(day)
                )
        else:
            # Both series restart from the start date, even if only one is missing.
            day = start_date
            total_kwh = 0.0
            total_cost = 0.0

        if day >= today:
            if force_rebuild:
                raise UpdateFailed(
                    translation_domain=DOMAIN, translation_key="replacement_unavailable"
                )
            if last_usage_ts is None and last_cost_ts is None:
                raise self._no_valid_history()
            if last_usage_ts is None or last_cost_ts is None:
                raise UpdateFailed(
                    translation_domain=DOMAIN, translation_key="replacement_incomplete"
                )
            return _result(price_kwh, total_cost, total_kwh)

        _LOGGER.info("Syncing Energy Locals statistics from %s", day)

        usage_stats = []
        cost_stats = []
        skipped_days = set()
        replacement_start = (
            datetime.datetime(1970, 1, 1, tzinfo=datetime.UTC)
            if force_rebuild or (last_usage_ts is None) != (last_cost_ts is None)
            else None
        )

        def keep_progress():
            """Write the days completed before `day` failed, if they only append."""
            self._warn_skipped_days(skipped_days)
            # Stopping before the last recorded row would leave it with a stale sum.
            if replacement_start is None and _sydney_midnight(day).timestamp() > max(
                last_usage_ts or 0, last_cost_ts or 0
            ):
                self._write_statistics(account_id, usage_stats, cost_stats)

        while day < today:
            try:
                points = await self._async_fetch_day(day)
            except ConfigEntryAuthFailed, UpdateFailed:
                keep_progress()
                raise
            intervals = _interval_starts(points)
            summary["days_fetched"] += 1
            summary["interval_counts"][len(points)] += 1
            if reason := _skip_reason(
                points, [start for _point, start in intervals], day
            ):
                summary["days_skipped"][reason] += 1
                if force_rebuild:
                    raise UpdateFailed(
                        translation_domain=DOMAIN,
                        translation_key="replacement_incomplete_day",
                        translation_placeholders={"date": day.isoformat()},
                    )
                if (today - day).days <= _DATA_GRACE_DAYS:
                    _LOGGER.debug("Day %s is not complete yet, stopping sync", day)
                    # Rewriting only the earlier refetched days would leave later
                    # rows with stale sums, so keep everything until the next sync.
                    if last_day and day <= last_day:
                        return _result(price_kwh, db_cost, db_kwh)
                    break
                _LOGGER.debug("Skipping incomplete historical day %s: %s", day, reason)
                skipped_days.add(day)
                if last_day and day <= last_day and replacement_start is None:
                    replacement_start = _sydney_midnight(day)
                day += datetime.timedelta(days=1)
                continue

            try:
                buckets = _hourly_usage(intervals)
            except (KeyError, TypeError, ValueError) as err:
                keep_progress()
                raise UpdateFailed(
                    translation_domain=DOMAIN,
                    translation_key="invalid_interval",
                    translation_placeholders={"date": day.isoformat()},
                ) from err

            day_usage, day_cost, total_kwh, total_cost = _day_statistics(
                buckets, tariff_for_date(tariffs, day), total_kwh, total_cost
            )
            usage_stats.extend(day_usage)
            cost_stats.extend(day_cost)
            day += datetime.timedelta(days=1)

        self._warn_skipped_days(skipped_days)

        if not usage_stats and last_usage_ts is None:
            raise self._no_valid_history()

        if (
            replacement_start is not None
            and not await self._async_covers_recorded_hours(
                (usage_id, cost_id), usage_stats, replacement_start, today_start
            )
        ):
            raise UpdateFailed(
                translation_domain=DOMAIN, translation_key="replacement_incomplete"
            )

        self._write_statistics(account_id, usage_stats, cost_stats)

        return _result(price_kwh, total_cost, total_kwh)
