"""Coordinator for the Energy Locals integration."""

import asyncio
import datetime
import logging
import math
from collections import defaultdict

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
    CONF_REBUILD_PENDING,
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


class _IncompleteRebuild(UpdateFailed):
    """A rebuild stopped before replacing statistics."""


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


def _hour_start(start):
    """Use standard time when a wall-clock hour repeats."""
    return start.replace(minute=0, tzinfo=TZ_SYDNEY, fold=1).astimezone(datetime.UTC)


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
        self._rebuild_tasks = set()

    async def async_force_sync(self):
        _LOGGER.info("Manual statistics rebuild requested")
        # Home Assistant serialises refreshes in their calling tasks.
        task = asyncio.current_task()
        self._rebuild_tasks.add(task)
        try:
            await self.async_refresh()
        finally:
            self._rebuild_tasks.remove(task)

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

    async def _async_rewrite_baselines(self, statistic_ids, start):
        """Read the cumulative sums immediately before the recent rewrite window."""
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
        start = datetime.datetime.combine(first_day, datetime.time(), TZ_SYDNEY)
        end = datetime.datetime.combine(end_day, datetime.time(), TZ_SYDNEY)
        stats = await self._async_read_hourly_statistics(
            statistic_ids, start, end, {"sum"}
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
        (baseline,) = await self._async_rewrite_baselines(
            (statistic_id,),
            datetime.datetime.combine(first_day, datetime.time(), TZ_SYDNEY),
        )
        return total - baseline

    async def _async_update_data(self):
        entry = self.config_entry
        try:
            result = await self._perform_sync(
                force_rebuild=asyncio.current_task() in self._rebuild_tasks
            )
        except _IncompleteRebuild:
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                entry.entry_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="rebuild_incomplete",
                translation_placeholders={"entry_title": entry.title},
            )
            raise
        result["cost_last_30_days"] = await self._async_cost_last_30_days(
            statistic_ids(entry.data[CONF_ACCOUNT])[1]
        )
        return result

    async def _async_confirm_rebuild(self, statistic_ids, series):
        """Confirm that Recorder saved both rebuilt series."""
        await get_instance(self.hass).async_block_till_done()
        stats = await self._async_read_hourly_statistics(
            statistic_ids,
            series[0][0]["start"],
            None,
            {"sum"},
        )
        for statistic_id, rows in zip(statistic_ids, series, strict=True):
            expected = {row["start"].timestamp(): row["sum"] for row in rows}
            saved = {
                row["start"]: row.get("sum") for row in stats.get(statistic_id, [])
            }
            if saved != expected:
                raise UpdateFailed(
                    translation_domain=DOMAIN, translation_key="rebuild_failed"
                )

    async def _perform_sync(self, *, force_rebuild=False):
        entry = self.config_entry
        conf = entry.data
        start_date = datetime.date.fromisoformat(conf[CONF_START_DATE])
        tariffs = entry.options[CONF_TARIFFS]
        pending_rebuild = entry.options.get(CONF_REBUILD_PENDING, False)

        account_id = conf[CONF_ACCOUNT]
        id_e, id_c = statistic_ids(account_id)

        db_kwh, last_ts_e = await self.async_get_statistic_total(id_e)
        db_cost, last_ts_c = await self.async_get_statistic_total(id_c)

        g_kwh = db_kwh if db_kwh is not None else 0.0
        g_cost = db_cost if db_cost is not None else 0.0

        today_syd = datetime.datetime.now(TZ_SYDNEY).date()
        today_start = datetime.datetime.combine(today_syd, datetime.time(), TZ_SYDNEY)
        current_tariff = tariff_for_date(tariffs, today_syd)
        price_kwh = current_tariff[CONF_PRICE_USAGE_DOLLARS]
        last_day_syd = (
            datetime.datetime.fromtimestamp(last_ts_e, tz=datetime.UTC)
            .astimezone(TZ_SYDNEY)
            .date()
            if last_ts_e
            else None
        )
        series_out_of_sync = last_ts_e != last_ts_c
        latest_ts = max(
            (ts for ts in (last_ts_e, last_ts_c) if ts is not None), default=None
        )
        has_future_rows = latest_ts is not None and latest_ts >= today_start.timestamp()
        is_rebuilding = (
            force_rebuild or pending_rebuild or series_out_of_sync or has_future_rows
        )

        if series_out_of_sync:
            _LOGGER.warning(
                "Energy Locals usage and cost statistics are out of sync; staging a rebuild"
            )

        if is_rebuilding:
            curr = start_date
            g_kwh = 0.0
            g_cost = 0.0
        elif last_day_syd:
            curr = max(
                start_date,
                min(
                    last_day_syd + datetime.timedelta(days=1),
                    today_syd - datetime.timedelta(days=_DATA_GRACE_DAYS),
                ),
            )
            recovery_start = max(
                start_date, today_syd - datetime.timedelta(days=_GAP_RECOVERY_DAYS)
            )
            if recovery_start < curr:
                curr = await self._async_first_missing_day(
                    (id_e, id_c), recovery_start, curr
                )
            if curr <= last_day_syd:
                # Rows are keyed by hour, so the refetched days replace their rows.
                since = datetime.datetime.combine(curr, datetime.time(), TZ_SYDNEY)
                g_kwh, g_cost = await self._async_rewrite_baselines((id_e, id_c), since)
        else:
            curr = start_date

        if curr >= today_syd:
            if is_rebuilding:
                raise _IncompleteRebuild(
                    translation_domain=DOMAIN, translation_key="replacement_unavailable"
                )
            if last_ts_e is None:
                raise UpdateFailed(
                    translation_domain=DOMAIN, translation_key="no_valid_history"
                )
            return _result(price_kwh, g_cost, g_kwh)

        _LOGGER.info("Syncing Energy Locals statistics from %s", curr)

        st_e_all = []
        st_c_all = []
        replacement_start = (
            datetime.datetime(1970, 1, 1, tzinfo=datetime.UTC)
            if is_rebuilding
            else None
        )

        while curr < today_syd:
            intervals = _interval_starts(await self._async_fetch_day(curr))
            if not _is_day_complete([start for _point, start in intervals], curr):
                if is_rebuilding:
                    raise _IncompleteRebuild(
                        translation_domain=DOMAIN,
                        translation_key="replacement_incomplete_day",
                        translation_placeholders={"date": curr.isoformat()},
                    )
                if (today_syd - curr).days <= _DATA_GRACE_DAYS:
                    _LOGGER.debug("Day %s is not complete yet, stopping sync", curr)
                    # Rewriting only the earlier refetched days would leave later
                    # rows with stale sums, so keep everything until the next sync.
                    if last_day_syd and curr <= last_day_syd:
                        return _result(price_kwh, db_cost, db_kwh)
                    break
                _LOGGER.debug("Skipping incomplete historical day %s", curr)
                if last_day_syd and curr <= last_day_syd and replacement_start is None:
                    replacement_start = datetime.datetime.combine(
                        curr, datetime.time(), TZ_SYDNEY
                    )
                curr += datetime.timedelta(days=1)
                continue

            buckets = defaultdict(float)
            day_tariff = tariff_for_date(tariffs, curr)

            for p, start in intervals:
                t_utc = _hour_start(start)
                try:
                    buckets[t_utc] += _extract_value(p)
                except (KeyError, TypeError, ValueError) as err:
                    failure = _IncompleteRebuild if is_rebuilding else UpdateFailed
                    raise failure(
                        translation_domain=DOMAIN,
                        translation_key="invalid_interval",
                        translation_placeholders={"date": curr.isoformat()},
                    ) from err

            # The daily supply charge is added to the day's first hour.
            g_cost += day_tariff[CONF_PRICE_SUPPLY_DOLLARS]
            for t in sorted(buckets):
                g_kwh += buckets[t]
                g_cost += buckets[t] * day_tariff[CONF_PRICE_USAGE_DOLLARS]
                st_e_all.append(
                    StatisticData(start=t, state=round(g_kwh, 3), sum=round(g_kwh, 3))
                )
                st_c_all.append(
                    StatisticData(start=t, state=round(g_cost, 3), sum=round(g_cost, 3))
                )

            curr += datetime.timedelta(days=1)

        if not st_e_all and last_ts_e is None:
            raise UpdateFailed(
                translation_domain=DOMAIN, translation_key="no_valid_history"
            )

        if (
            replacement_start is not None
            and not await self._async_covers_recorded_hours(
                (id_e, id_c), st_e_all, replacement_start, today_start
            )
        ):
            failure = _IncompleteRebuild if is_rebuilding else UpdateFailed
            raise failure(
                translation_domain=DOMAIN, translation_key="replacement_incomplete"
            )

        if has_future_rows:
            _LOGGER.warning(
                "Removing future Energy Locals statistics: %s", [id_e, id_c]
            )
            get_instance(self.hass).async_clear_statistics(
                [id_e, id_c],
                start_time=today_start,
                end_time=datetime.datetime.fromtimestamp(latest_ts, datetime.UTC)
                + datetime.timedelta(hours=1),
            )

        if st_e_all:
            async_add_external_statistics(
                self.hass,
                _statistic_metadata(
                    name=f"{NAME} Usage ({account_id})",
                    statistic_id=id_e,
                    unit="kWh",
                    unit_class="energy",
                ),
                st_e_all,
            )
            async_add_external_statistics(
                self.hass,
                _statistic_metadata(
                    name=f"{NAME} Cost ({account_id})",
                    statistic_id=id_c,
                    unit="AUD",
                    unit_class=None,
                ),
                st_c_all,
            )

        if is_rebuilding:
            await self._async_confirm_rebuild((id_e, id_c), (st_e_all, st_c_all))
        if is_rebuilding and entry.data[CONF_START_DATE] == conf[CONF_START_DATE]:
            if pending_rebuild:
                options = dict(entry.options)
                options.pop(CONF_REBUILD_PENDING, None)
                self.hass.config_entries.async_update_entry(entry, options=options)
            ir.async_delete_issue(self.hass, DOMAIN, entry.entry_id)

        return _result(price_kwh, g_cost, g_kwh)
