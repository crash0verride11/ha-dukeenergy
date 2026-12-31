"""Coordinator to handle Duke Energy connections."""

import asyncio
import hashlib
import itertools
import logging
from bisect import bisect_right
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from functools import partial
from http import HTTPStatus
from math import isfinite
from typing import TYPE_CHECKING, Any, Literal, cast
from zoneinfo import ZoneInfo

from aiodukeenergy_co import DukeEnergy, DukeEnergyAuthError, DukeEnergyBlockedError
from aiohttp import ClientError, ClientResponseError
from homeassistant.components.recorder import (
    get_instance,  # pyright: ignore[reportPrivateImportUsage]
)
from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import (
    StatisticsRow,
    async_add_external_statistics,
    get_last_statistics,
    statistics_during_period,
)
from homeassistant.components.recorder.tasks import SynchronizeTask
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    UnitOfTemperature,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers.event import async_track_point_in_time
from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    UpdateFailed,
    UpdateFailedUnreachable,
)
from homeassistant.util import dt as dt_util

from .const import (
    DEFAULT_POLL_TIMES,
    DOMAIN,
    FINAL_POLL_TIME,
    POLL_TIME_CHOICES,
    SERVICE_TYPES,
    STATUS_COMPLETE,
    STATUS_FAILED,
    STATUS_FETCHING,
    STATUS_RECORDING,
    GraphPeriod,
    ReadingInterval,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Mapping

_LOGGER = logging.getLogger(__name__)


# A meter type is supported exactly when SERVICE_TYPES describes it.
_SUPPORTED_METER_TYPES = tuple(SERVICE_TYPES)


def _describe_request_error(err: BaseException) -> str:
    """
    Name the cause of a failed request for a log line.

    The coordinator logs only an UpdateFailed's message, not its chained
    cause, and a bare TimeoutError has no text at all.
    """
    if isinstance(err, DukeEnergyBlockedError):
        # The library's message already names the path, status and type.
        return str(err)
    if isinstance(err, ClientResponseError):
        return f"HTTP {err.status}"
    if isinstance(err, TimeoutError):
        return "timed out"
    text = str(err)
    return f"{type(err).__name__}: {text}" if text else type(err).__name__


def _request_failed(msg: str, err: BaseException) -> UpdateFailed:
    """
    Build the poll failure for a failed request.

    A timeout, network error or 5xx is an outage on Duke's side, which HA logs
    at info level. Any other response is unexpected and stays an error.
    """
    if isinstance(err, ClientResponseError):
        unreachable = (
            err.status == HTTPStatus.REQUEST_TIMEOUT
            or err.status >= HTTPStatus.INTERNAL_SERVER_ERROR
        )
    else:
        unreachable = isinstance(err, (TimeoutError, ClientError))
    return UpdateFailedUnreachable(msg) if unreachable else UpdateFailed(msg)


# Duke Energy data is typically available by 8am ET.
# Check at three daily slots in ET: two chosen in the options (9am and 2pm by
# default), then FINAL_POLL_TIME (10pm). Each is shifted by a per-user per-day
# random offset in [-1hr, +1hr] derived from the config entry ID and date.
# Using the same offset for all three slots keeps their spacing intact while
# distributing load across users.
# All of Duke Energy Service Areas are currently in America/New_York timezone
# May need to re-think this if that ever changes and determine timezone based
# on the service address somehow.
# Built at import, which HA runs in an executor: constructing a ZoneInfo
# reads the time zone database from disk, which must not happen in the
# event loop (the reason dt_util.async_get_time_zone exists).
_DUKE_TZ = ZoneInfo("America/New_York")
_OFFSET_WINDOW = timedelta(hours=1)
# Poll times the user chooses; FINAL_POLL_TIME follows them.
_CHOSEN_POLL_COUNT = 2
# Slots closer than this would make a retry little more than a repeat.
_POLL_TIME_MIN_GAP = timedelta(hours=2)


def parse_poll_times(values: Iterable[str]) -> tuple[time, ...]:
    """
    Return the chosen poll times for "HH:MM" choices, sorted.

    Raises ValueError unless there are exactly two, each one of
    POLL_TIME_CHOICES, at least _POLL_TIME_MIN_GAP apart. The choices end
    _POLL_TIME_MIN_GAP before FINAL_POLL_TIME, so it needs no check.
    """
    values = list(values)
    if len(values) != _CHOSEN_POLL_COUNT or not set(values) <= set(POLL_TIME_CHOICES):
        msg = f"poll times must be two of {POLL_TIME_CHOICES}: {values}"
        raise ValueError(msg)
    slots = sorted(time.fromisoformat(value) for value in values)
    day = date.min
    for earlier, later in itertools.pairwise(slots):
        gap = datetime.combine(day, later) - datetime.combine(day, earlier)
        if gap < _POLL_TIME_MIN_GAP:
            msg = f"poll times must be at least {_POLL_TIME_MIN_GAP} apart: {values}"
            raise ValueError(msg)
    return tuple(slots)


def poll_times_option(options: Mapping[str, Any]) -> tuple[str, ...]:
    """
    Return an entry's chosen poll times, sorted, or the default.

    The default applies when they are unset or invalid. FINAL_POLL_TIME is
    not included.
    """
    stored = options.get("poll_times")
    if stored is None:
        return DEFAULT_POLL_TIMES
    try:
        parse_poll_times(stored)
    except TypeError, ValueError:
        # Only a hand-edited entry can get here: the options flow validates
        # what it saves.
        _LOGGER.warning(
            "Ignoring invalid Duke Energy poll times %s; using %s",
            stored,
            ", ".join(DEFAULT_POLL_TIMES),
        )
        return DEFAULT_POLL_TIMES
    return tuple(sorted(stored))


# 4xx statuses that say nothing about where Duke's history ends: a rejected
# token, a CDN refusal, or a busy server. Any other 4xx ends the backward walk.
_NOT_END_OF_HISTORY = (
    HTTPStatus.UNAUTHORIZED,
    HTTPStatus.FORBIDDEN,
    HTTPStatus.REQUEST_TIMEOUT,
    HTTPStatus.TOO_MANY_REQUESTS,
)

# A cached bill-cycle start older than this is likely from an already-closed
# cycle (cycles run ~30 days); reusing it would window this-cycle usage
# across two cycles.
_CYCLE_START_MAX_AGE_DAYS = 28

# A flat-rate cost series (static, or an entity without price history) that is
# new or turned back on starts at the current bill cycle, but never further
# back than this from the meter's newest consumption: the span a single
# poll's fetch used to cover. Older usage is priced only by a backfill.
_COST_FRESH_START_LIMIT = timedelta(days=30)

# How long to wait for the recorder to commit queued statistics. Generous: an
# initial 3-year import queued behind HA's startup work can take many minutes.
_RECORDER_FLUSH_TIMEOUT = timedelta(minutes=30)

type DukeEnergyConfigEntry = ConfigEntry[DukeEnergyCoordinator]

# A meter's readings keyed by read start, oldest first: energy, temperature.
type _Usage = dict[datetime, dict[str, float | int]]

# Columns get_last_statistics can return beyond a row's start and end.
type _StatisticColumn = Literal["last_reset", "max", "mean", "min", "state", "sum"]


@dataclass(slots=True, frozen=True)
class MeterInfo:
    """A supported meter's identity, for device creation at platform setup."""

    service_type: str
    src_acct_id: str


# Statistic ID suffixes. The IDs key stored history, so they are built only
# by _MeterSeries and _temperature_statistic_id; diagnostics counts by these.
CONSUMPTION_SUFFIX = "_energy_consumption"
COST_SUFFIX = "_energy_cost"
TEMPERATURE_SUFFIX = "_temperature"


@dataclass(slots=True, frozen=True)
class _MeterSeries:
    """
    A meter's statistic IDs and the display-name prefix of its statistics.

    Build it with for_meter only: a second copy of the ID format that drifted
    would silently start a new series instead of extending the stored one.
    """

    consumption_id: str
    cost_id: str
    name_prefix: str

    @classmethod
    def for_meter(cls, service_type: str, serial_number: str) -> _MeterSeries:
        """Return the series names for a meter of the given service type."""
        base = f"{DOMAIN}:{service_type.lower()}_{serial_number}"
        return cls(
            consumption_id=base + CONSUMPTION_SUFFIX,
            cost_id=base + COST_SUFFIX,
            name_prefix=f"Duke Energy {service_type.capitalize()} {serial_number}",
        )


def _temperature_statistic_id(src_acct_id: str) -> str:
    """Return an account's temperature statistic ID."""
    return f"{DOMAIN}:account_{src_acct_id}{TEMPERATURE_SUFFIX}"


# Device registry identifiers. Existing devices are keyed by these, so a copy
# that drifted would orphan them, or let the device-removal hook approve
# deleting a device that is still in use.
def meter_device_identifier(serial_number: str) -> tuple[str, str]:
    """Return the device registry identifier of a meter's device."""
    return (DOMAIN, serial_number)


def account_device_identifier(src_acct_id: str) -> tuple[str, str]:
    """Return the device registry identifier of an account's device."""
    return (DOMAIN, f"account_{src_acct_id}")


@contextmanager
def _translate_auth_errors() -> Iterator[None]:
    """
    Translate library auth errors for the coordinator.

    A rejected token is an auth failure and triggers reauth. A request the
    CDN refused before it reached Duke's API is not — so it is reported as
    a failed poll and retried on the next schedule.
    """
    try:
        yield
    except DukeEnergyBlockedError as err:
        msg = f"Duke Energy refused the request: {err}"
        raise UpdateFailed(msg) from err
    except DukeEnergyAuthError as err:
        raise ConfigEntryAuthFailed from err


def _summary_value(summary: dict[str, Any], period: str, key: str) -> float | None:
    """Pull a numeric field out of a monthly usage summary, or None."""
    value = (summary.get(period) or {}).get(key)
    try:
        return float(value)
    except TypeError, ValueError:
        return None


@dataclass(slots=True)
class _PriceMap:
    """
    Per-interval price lookup from a price sensor's long-term statistics.

    ``keys`` are epoch timestamps for HOURLY meters and Eastern calendar dates
    for DAILY meters, kept sorted (ascending) alongside their ``prices`` so a
    lookup is a single bisect. An empty map is falsy.
    """

    interval: str
    keys: list[float | date]
    prices: list[float]

    def __bool__(self) -> bool:
        return bool(self.keys)

    @property
    def earliest(self) -> float | None:
        """The oldest known price, or None when the map is empty."""
        return self.prices[0] if self.prices else None

    def price_at(self, start: datetime) -> float | None:
        """
        Return the most recent price at or before ``start``, carried forward.

        Utility rates change irregularly, so the last known price stays correct
        across recording gaps (e.g. HA downtime while Duke kept metering).
        Returns None when no price precedes the interval — pricing never reaches
        backward in time (and so an empty map always returns None).
        """
        key: float | date = (
            start.timestamp() if self.interval == "HOURLY" else start.date()
        )
        index = bisect_right(self.keys, key) - 1
        if index < 0:
            return None
        return self.prices[index]


class DukeEnergyCoordinator(DataUpdateCoordinator[None]):
    """Handle inserting statistics."""

    config_entry: DukeEnergyConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        api: DukeEnergy,
        config_entry: DukeEnergyConfigEntry,
    ) -> None:
        """Initialize the data handler."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name="Duke Energy",
            update_interval=None,  # Scheduling is handled by _schedule_next_check.
        )
        self.api = api
        self._statistic_ids: set[str] = set()
        # Serializes cost writes between polls and an options-flow rebuild.
        self._cost_lock = asyncio.Lock()
        self._last_successful_date: date | None = None
        # Sensor sources (see sensor.py):
        # when the last poll attempt ran (success or not), when each meter
        # last had consumption statistics written, each supported meter's
        # identity, each account's display number, per-meter bill-cycle
        # usage summaries, and per-account bill-cycle costs.
        self.last_poll_time: datetime | None = None
        # When the next poll is scheduled for (see _schedule_next_check).
        self.next_poll_time: datetime | None = None
        # Current update phase (see const.STATUS_*), surfaced by the account
        # Status sensor. None until the first poll starts.
        self.status: str | None = None
        # Whether the current poll queued any statistics rows to the recorder.
        self._stats_queued = False
        self.meter_last_updated: dict[str, datetime] = {}
        self.meter_info: dict[str, MeterInfo] = {}
        self.account_info: dict[str, str] = {}
        self.monthly_usage: dict[str, dict[str, float | None]] = {}
        self.account_costs: dict[str, dict[str, float | None]] = {}
        # Billing and payment headline info per account number (see sensor.py).
        self.billing_payment_info: dict[str, dict[str, Any]] = {}
        # Last successfully derived bill-cycle start per account. A cycle's
        # start does not change mid-cycle, so this is reused (while plausibly
        # current) when the graph lookup fails on a later poll.
        self._cycle_start_by_account: dict[str, datetime] = {}
        self._unsub_scheduled: Callable[[], None] | None = None
        self._daily_offset: timedelta | None = None
        self._offset_date: date | None = None

        self.config_entry.async_on_unload(self._on_unload)

    @property
    def statistic_ids(self) -> set[str]:
        """Return the external statistic IDs this entry has written."""
        return set(self._statistic_ids)

    def _on_unload(self) -> None:
        """
        Cancel any pending scheduled update.

        Statistics are intentionally NOT cleared here. Unload runs on every
        reload and restart, so wiping the external statistics would discard all
        history. History is cleared only when the config entry is removed (see
        async_remove_entry).
        """
        if self._unsub_scheduled is not None:
            self._unsub_scheduled()
            self._unsub_scheduled = None

    async def async_shutdown(self) -> None:
        """
        Cancel the custom poll timer along with the native coordinator.

        Shutdown does not unload the config entry, so _on_unload does not run
        and the scheduled callback would otherwise survive to fire a refresh.
        """
        await super().async_shutdown()
        self._on_unload()

    async def async_discover_meters(self) -> None:
        """
        Register the supported meters and their accounts for platform setup.

        Runs during setup so the sensor platform can create its devices while
        the first refresh runs in the background. The library caches the
        meters, so that refresh's own get_meters() makes no extra request.
        """
        try:
            with _translate_auth_errors():
                meters: dict[str, dict[str, Any]] = await self.api.get_meters()
        except (UpdateFailed, TimeoutError, ClientError) as err:
            # A CDN block or an outage: let HA retry setup.
            msg = "Could not fetch Duke Energy meters"
            raise ConfigEntryNotReady(msg) from err

        for serial_number, meter in meters.items():
            self._register_meter(serial_number, meter)

    def _register_meter(self, serial_number: str, meter: dict[str, Any]) -> bool:
        """Record a supported meter and its account; False if unsupported."""
        if (
            not isinstance(meter["serviceType"], str)
            or meter["serviceType"] not in _SUPPORTED_METER_TYPES
        ):
            _LOGGER.debug("Skipping unsupported meter type %s", meter["serviceType"])
            return False

        src_acct_id = meter["account"]["srcAcctId"]
        self.meter_info[serial_number] = MeterInfo(meter["serviceType"], src_acct_id)
        self.account_info[src_acct_id] = meter["account"]["accountNumber"]
        return True

    def _get_or_create_daily_offset(self, day: date) -> timedelta:
        """
        Return a stable deterministic offset for the given day.

        Derived from the config entry ID and date so it varies per-user
        and per-day.
        """
        if self._offset_date != day:
            key = f"{self.config_entry.entry_id}:{day.isoformat()}".encode()
            digest = int(hashlib.sha256(key).hexdigest()[:8], 16)
            max_ms = int(_OFFSET_WINDOW.total_seconds() * 1000)
            offset_ms = (digest % (2 * max_ms + 1)) - max_ms
            self._daily_offset = timedelta(milliseconds=offset_ms)
            self._offset_date = day
            _LOGGER.debug("Daily polling offset for %s: %s", day, self._daily_offset)
        return self._daily_offset  # type: ignore[return-value]

    def _next_poll_time(self, now: datetime, done_day: date | None) -> datetime:
        """
        Return the first slot after now, skipping days up to done_day.

        Slots are laid out per ET date, then moved by that date's offset.
        """
        base_times = [
            time.fromisoformat(value)
            for value in (
                *poll_times_option(self.config_entry.options),
                FINAL_POLL_TIME,
            )
        ]
        day = now.date()
        while True:
            if done_day is None or day > done_day:
                offset = self._get_or_create_daily_offset(day)
                for base_time in base_times:
                    candidate = (
                        datetime.combine(day, base_time, tzinfo=_DUKE_TZ) + offset
                    )
                    if candidate > now:
                        return candidate
            day += timedelta(days=1)

    def _schedule_next_check(self, *, had_success: bool) -> None:
        """
        Schedule the next data check at the next poll slot.

        Applies a per-user per-day offset of up to ±1 hour. After a
        successful poll the rest of its day's slots are skipped.
        """
        # A refresh already in flight when shutdown began still reaches its
        # finally block; without this it would re-arm the timer we just killed.
        if self._shutdown_requested:
            return

        if self._unsub_scheduled is not None:
            self._unsub_scheduled()
            self._unsub_scheduled = None

        now = dt_util.now(_DUKE_TZ)
        # The day the poll was for, not the clock's: a poll that started
        # before midnight and finished after it must not skip the new day.
        done_day = (self._last_successful_date or now.date()) if had_success else None
        next_poll_time = self._next_poll_time(now, done_day)

        _LOGGER.debug("Next Duke Energy check scheduled for %s", next_poll_time)
        self.next_poll_time = next_poll_time

        @callback
        def _trigger_refresh(_now: datetime) -> None:
            # Owned by the entry, so unloading cancels a poll still running
            # (a reload would otherwise leave it writing alongside the new
            # coordinator) and HA shutdown does not wait out a backfill.
            self.config_entry.async_create_background_task(
                self.hass, self.async_refresh(), name="duke_energy_scheduled_refresh"
            )

        self._unsub_scheduled = async_track_point_in_time(
            self.hass, _trigger_refresh, next_poll_time
        )

    @callback
    def async_reschedule(self) -> None:
        """
        Re-arm the poll timer for the current poll times.

        A poll in progress re-arms it when it finishes, and before the first
        poll ends there is no timer to move.
        """
        if self.status == STATUS_FETCHING or self._unsub_scheduled is None:
            return
        today = dt_util.now(_DUKE_TZ).date()
        self._schedule_next_check(had_success=self._last_successful_date == today)
        # Next Duke poll reads next_poll_time.
        self.async_update_listeners()

    async def _async_update_data(self) -> None:
        """Insert Duke Energy statistics."""
        # A refresh requested mid-backfill (e.g. update_entity) must not start
        # a second one; the running refresh reschedules in its finally.
        if self.status == STATUS_FETCHING:
            _LOGGER.debug("Duke Energy update already in progress; skipping")
            return

        # The coordinator only notifies listeners when the refresh finishes,
        # so the fetching phase needs an explicit push; the exit phase set in
        # the finally rides that end-of-refresh notification.
        self.status = STATUS_FETCHING
        self.async_update_listeners()
        self._stats_queued = False
        today = dt_util.now(_DUKE_TZ).date()

        try:
            if self._last_successful_date == today:
                _LOGGER.debug("Already retrieved today's data, skipping Duke requests")
                # Costs come from stored consumption, so usage still waiting
                # on a price can be priced without asking Duke again.
                await self._async_update_costs()
                return

            try:
                with _translate_auth_errors():
                    meters: dict[str, dict[str, Any]] = await self.api.get_meters()
            except (TimeoutError, ClientError) as err:
                msg = (
                    "Duke Energy meter list request failed "
                    f"({_describe_request_error(err)}); retry on the next poll"
                )
                raise _request_failed(msg, err) from err

            # The bill cycle, bill amounts and temperature are account-wide,
            # so each account's meters are updated together.
            accounts: dict[str, dict[str, dict[str, Any]]] = {}
            for serial_number, meter in meters.items():
                if self._register_meter(serial_number, meter):
                    src_acct_id = meter["account"]["srcAcctId"]
                    accounts.setdefault(src_acct_id, {})[serial_number] = meter

            yesterday = today - timedelta(days=1)
            meters_up_to_date = 0
            for src_acct_id, account_meters in accounts.items():
                meters_up_to_date += await self._async_update_account(
                    src_acct_id, account_meters, yesterday
                )

            if self.account_info:
                await self._async_update_billing_payment_info()

            await self._async_update_costs()

            # Up to date only when every supported meter has yesterday's read.
            supported_meter_count = sum(len(m) for m in accounts.values())
            if supported_meter_count and meters_up_to_date == supported_meter_count:
                self._last_successful_date = today

        except Exception as err:
            # HA logs only the first of consecutive failures. After an outage,
            # logged at info level, that would hide a failure worth an error.
            if (
                not self.last_update_success
                and isinstance(self.last_exception, UpdateFailedUnreachable)
                and isinstance(err, UpdateFailed)
                and not isinstance(err, UpdateFailedUnreachable)
            ):
                _LOGGER.error("Error fetching %s data: %s", self.name, err)  # noqa: TRY400
            self.status = STATUS_FAILED
            # Explicit push: the coordinator skips its end-of-refresh notify
            # on repeated failures, which would strand the sensor on fetching.
            self.async_update_listeners()
            raise
        finally:
            self._finish_poll(had_success=self._last_successful_date == today)

    def _finish_poll(self, *, had_success: bool) -> None:
        """Record the poll's end, move the status on and schedule the next."""
        self.last_poll_time = dt_util.utcnow()
        if self.status != STATUS_FAILED:
            if self._stats_queued:
                # Statistics are queued but not queryable (e.g. by the
                # energy dashboard) until the recorder commits them —
                # minutes, on an initial 3-year load. Flip when it does.
                self.status = STATUS_RECORDING
                self.config_entry.async_create_background_task(
                    self.hass,
                    self._async_wait_for_recorder(),
                    name="duke_energy_recorder_wait",
                )
            else:
                self.status = STATUS_COMPLETE
        if had_success:
            _LOGGER.debug("Duke Energy data retrieval successful")
        else:
            _LOGGER.debug(
                "No new Duke Energy usage data available; "
                "will retry at next scheduled time"
            )
        self._schedule_next_check(had_success=had_success)

    async def _async_update_account(
        self, src_acct_id: str, meters: dict[str, dict[str, Any]], yesterday: date
    ) -> int:
        """
        Update one account's meters, bill-cycle summaries and temperature.

        Returns how many of the account's meters have a reading for yesterday.
        """
        # The bill cycle is account-wide: derive its start once, through the
        # account's first meter, and share it with the others.
        cycle_start = await self._async_get_bill_cycle_start(
            next(iter(meters)), src_acct_id
        )
        costs_updated = False
        temperature_updated = False
        meters_up_to_date = 0
        for serial_number, meter in meters.items():
            summary = await self._async_update_monthly_usage(serial_number, cycle_start)
            # The bill amounts are account-wide too: they come from the first
            # meter whose summary arrived.
            if summary is not None and not costs_updated:
                self.account_costs[src_acct_id] = {
                    "last_cycle": _summary_value(summary, "lastPeriod", "bill"),
                    "last_year": _summary_value(summary, "lastYearPeriod", "bill"),
                }
                costs_updated = True

            usage, has_yesterday = await self._async_update_consumption(
                serial_number, meter, yesterday
            )
            meters_up_to_date += int(has_yesterday)

            # One temperature series per account, from the first meter Duke
            # sent readings for: a meter with none has no temperatures either.
            if usage and not temperature_updated:
                await self._async_update_temperature(src_acct_id, usage)
                temperature_updated = True

        return meters_up_to_date

    async def _async_update_consumption(
        self, serial_number: str, meter: dict[str, Any], yesterday: date
    ) -> tuple[_Usage, bool]:
        """
        Write a meter's new readings to its consumption statistic.

        Returns the readings Duke sent, empty when there are no new ones, and
        whether one of them is for yesterday.
        """
        series = _MeterSeries.for_meter(meter["serviceType"], serial_number)
        statistic_id = series.consumption_id
        self._statistic_ids.add(statistic_id)
        _LOGGER.debug("Updating Statistics for %s", statistic_id)

        last_row = await self._async_last_statistic(statistic_id, {"sum"})
        if last_row is None:
            _LOGGER.debug("Updating statistic for the first time")
            usage, interval = await self._async_get_energy_usage(meter)
            consumption_sum = 0.0
            last_stats_time = None
        else:
            usage, interval = await self._async_get_energy_usage(
                meter,
                last_row["start"],  # pyright: ignore[reportTypedDictNotRequiredAccess]
            )
            if not usage:
                _LOGGER.debug("No recent usage data. Skipping update")
                return usage, False
            consumption_sum, last_stats_time = await self._async_consumption_baseline(
                statistic_id, usage, last_row
            )

        has_yesterday = any(start.date() == yesterday for start in usage)

        statistics = []
        for start, data in usage.items():
            stat_start = self._stat_start(start, interval)
            # Compare where the row is stored (noon for daily gas),
            # not Duke's midnight read time.
            if (
                last_stats_time is not None
                and stat_start.timestamp() <= last_stats_time
            ):
                continue
            consumption_sum += data["energy"]
            statistics.append(
                StatisticData(
                    start=stat_start,
                    state=data["energy"],
                    sum=consumption_sum,
                )
            )

        service = SERVICE_TYPES[meter["serviceType"]]
        metadata = StatisticMetaData(
            mean_type=StatisticMeanType.NONE,
            has_sum=True,
            name=f"{series.name_prefix} Consumption",
            source=DOMAIN,
            statistic_id=statistic_id,
            unit_class=service.unit_class,
            unit_of_measurement=service.unit,
        )

        _LOGGER.debug("Adding %s statistics for %s", len(statistics), statistic_id)
        # Only with rows: an empty write still queues a recorder job
        # that just rewrites the metadata, on every poll.
        if statistics:
            async_add_external_statistics(self.hass, metadata, statistics)
            self._stats_queued = True
            if has_yesterday:
                # Only the newest day counts as a change: every
                # update writes rows for polled period while
                # Duke still has nothing for yesterday.
                self.meter_last_updated[serial_number] = dt_util.utcnow()

        return usage, has_yesterday

    async def _async_consumption_baseline(
        self, statistic_id: str, usage: _Usage, last_row: StatisticsRow
    ) -> tuple[float, float]:
        """
        Return the sum and start of the stored row new readings build on.

        That is the stored row of the oldest reading Duke returned: its sum is
        kept and every later reading is rewritten on top of it, so Duke's
        corrections replace stored values without restarting the sum.
        """
        # The "hour" period returns stored rows as written (gas: one per day,
        # at noon ET). A "day" period would regroup them by midnight in HA's
        # own zone, and east of Eastern that bucket starts before Duke's read
        # for the same day, so the baseline day would be added twice.
        stats = await get_instance(self.hass).async_add_executor_job(
            statistics_during_period,
            self.hass,
            min(usage.keys()),
            None,
            {statistic_id},
            "hour",
            None,
            {"sum"},
        )
        # The period query starts at the oldest returned read, so it comes back
        # empty when Duke no longer serves anything that overlaps stored
        # history. Resume from the last recorded row instead of restarting the
        # sum at zero.
        baseline = (stats.get(statistic_id) or [last_row])[0]
        return (
            cast("float", baseline["sum"]),  # pyright: ignore[reportTypedDictNotRequiredAccess]
            baseline["start"],  # pyright: ignore[reportTypedDictNotRequiredAccess]
        )

    async def _async_update_temperature(self, src_acct_id: str, usage: _Usage) -> None:
        """Write an account's new daily temperatures, one row per day at noon."""
        statistic_id = _temperature_statistic_id(src_acct_id)
        self._statistic_ids.add(statistic_id)

        last_row = await self._async_last_statistic(statistic_id, set())
        last_time = (
            last_row["start"]  # pyright: ignore[reportTypedDictNotRequiredAccess]
            if last_row is not None
            else None
        )

        daily_temps: dict[date, list] = {}
        for start, data in usage.items():
            if data["temperature"] is None:
                continue
            daily_temps.setdefault(start.date(), []).append(data["temperature"])

        statistics = []
        for day, temps in sorted(daily_temps.items()):
            stat_start = datetime.combine(day, time(12, 0), tzinfo=_DUKE_TZ)
            if last_time is not None and stat_start.timestamp() <= last_time:
                continue
            statistics.append(StatisticData(start=stat_start, mean=temps[0]))

        metadata = StatisticMetaData(
            mean_type=StatisticMeanType.ARITHMETIC,
            has_sum=False,
            name=f"Duke Energy Account {src_acct_id} Temperature",
            source=DOMAIN,
            statistic_id=statistic_id,
            unit_class="temperature",
            unit_of_measurement=UnitOfTemperature.FAHRENHEIT,
        )

        _LOGGER.debug("Adding %s statistics for %s", len(statistics), statistic_id)
        if statistics:
            async_add_external_statistics(self.hass, metadata, statistics)
            self._stats_queued = True

    async def _async_last_statistic(
        self, statistic_id: str, types: set[_StatisticColumn]
    ) -> StatisticsRow | None:
        """Return a statistic's newest stored row, or None if it has none."""
        result = await get_instance(self.hass).async_add_executor_job(
            partial(
                get_last_statistics,
                self.hass,
                1,
                statistic_id,
                convert_units=True,
                types=types,
            )
        )
        rows = result.get(statistic_id)
        return rows[0] if rows else None

    async def _async_wait_for_recorder(self) -> None:
        """
        Flip the status to complete once queued statistics are committed.

        The guard skips the flip if another poll has since moved the status on.
        If the recorder never commits, the status stays on recording until the
        next poll moves it on.
        """
        try:
            await self._async_flush_recorder()
        except UpdateFailed as err:
            _LOGGER.warning("%s", err)
            return
        if self.status == STATUS_RECORDING:
            self.status = STATUS_COMPLETE
            self.async_update_listeners()

    async def _async_flush_recorder(self) -> None:
        """
        Wait until previously queued statistics imports are committed.

        A SynchronizeTask is queued directly rather than via the recorder's
        async_block_till_done helper, which returns early while an import is
        mid-run (the task is dequeued before running and commits outside the
        event session, so the queue looks idle). Queued serially behind the
        imports, this task's future resolves only once they have committed and
        the statistics are queryable.
        """
        future = self.hass.loop.create_future()
        get_instance(self.hass).queue_task(SynchronizeTask(future))
        # Bounded: a recorder that never runs the task (thread died, database
        # failure) would otherwise hang the poll before it reschedules, leave
        # the status on fetching (which skips every later poll) and hold the
        # cost lock against the options flow.
        try:
            async with asyncio.timeout(_RECORDER_FLUSH_TIMEOUT.total_seconds()):
                await future
        except TimeoutError as err:
            msg = (
                "The recorder did not commit Duke Energy statistics within "
                f"{_RECORDER_FLUSH_TIMEOUT}"
            )
            raise UpdateFailed(msg) from err

    async def async_rebuild_costs(self) -> None:
        """
        Reprice all stored consumption for every cost-tracked meter.

        Run on request from the options flow, which saves the cost settings
        first. Reads only the recorder: no reload and no Duke request. Raises
        when a meter cannot be priced, so the flow can report the failure.
        """
        await self._async_update_costs(rebuild=True)

    async def async_update_costs(self) -> None:
        """
        Price stored consumption that has no cost yet, as a poll would.

        Run by the options flow after saving, so new cost settings apply at
        once instead of at the next poll.
        """
        await self._async_update_costs()

    async def _async_update_costs(self, *, rebuild: bool = False) -> None:
        """
        Bring each cost-tracked meter's cost statistic up to date.

        Costs are priced from the stored consumption statistics rather than
        the usage a poll just fetched, so usage left unpriced (e.g. while the
        price entity was unavailable) is caught up once a price exists, even
        after it has aged out of Duke's fetch window.

        Meters the options flow turned back on are listed in
        ``cost_reenabled`` until their cost series picks up again.
        """
        options = self.config_entry.options
        cost_meters: dict[str, dict[str, Any]] = options.get("cost_meters", {})
        reenabled = set(options.get("cost_reenabled", []))
        # A backfill saved by a version that ran it on reload.
        pending_backfill = not rebuild and options.get("backfill_cost", False)
        if not cost_meters:
            return

        settled: set[str] = set()
        async with self._cost_lock:
            # Consumption queued by this poll, and costs written by a rebuild
            # or poll that held the lock before us, must be readable first.
            await self._async_flush_recorder()
            try:
                for serial_number, info in list(self.meter_info.items()):
                    cost_config = cost_meters.get(serial_number)
                    if not cost_config:
                        continue
                    service_type = info.service_type
                    if await self._async_update_cost(
                        cost_config=cost_config,
                        series=_MeterSeries.for_meter(service_type, serial_number),
                        interval=SERVICE_TYPES[service_type].interval,
                        src_acct_id=info.src_acct_id,
                        do_backfill=rebuild or pending_backfill,
                        reenabled=serial_number in reenabled,
                    ):
                        settled.add(serial_number)
            except ValueError as err:
                if not pending_backfill:
                    raise
                # Nothing to price with; retrying every poll would not help.
                _LOGGER.warning("Could not backfill Duke Energy costs: %s", err)
            finally:
                await self._async_flush_recorder()

        # Re-read: the options flow may have saved while this ran.
        options = self.config_entry.options
        still_reenabled = [
            serial
            for serial in options.get("cost_reenabled", [])
            if serial not in settled
        ]
        if pending_backfill or still_reenabled != options.get("cost_reenabled", []):
            # One-shot: clear the backfill flag so the full reprice does not
            # repeat, and drop re-enables whose cost series has picked up.
            # No update listener is registered, so this does not reload.
            new_options = {**options, "cost_reenabled": still_reenabled}
            if pending_backfill:
                new_options["backfill_cost"] = False
            self.hass.config_entries.async_update_entry(
                self.config_entry, options=new_options
            )

    async def _async_get_bill_cycle_start(
        self, serial_number: str, src_acct_id: str
    ) -> datetime | None:
        """
        Derive the current bill cycle's start from the MONTHLY usage graph.

        The graph returns only completed cycles, so the current cycle starts
        the day after the last entry's endDate. When the graph is unavailable,
        the last derived start is reused while plausibly still current — a
        cycle's start does not change mid-cycle, so a stale start is only
        possible right around a rollover. With no plausible start at all,
        None is returned and the caller reports this-cycle usage as unknown
        rather than a wrong-window value.
        """
        end = dt_util.now(_DUKE_TZ) - timedelta(days=1)
        # A ~2-month window guarantees at least one completed ~30-day cycle.
        start = end - timedelta(days=62)
        try:
            with _translate_auth_errors():
                result = await self.api.get_energy_usage(
                    serial_number, "MONTHLY", "YEAR", start, end
                )
            cycles = result["data"]
            cycle_start = date.fromisoformat(cycles[-1]["endDate"]) + timedelta(days=1)
            # On rollover day the new cycle has no usage yet (it would start
            # after `end`, which the summary rejects), so keep the cycle that
            # just ended as current until then, as the app does.
            if cycle_start > end.date():
                cycle_start = date.fromisoformat(cycles[-1]["startDate"])
        except (
            TimeoutError,
            ClientError,
            UpdateFailed,
            IndexError,
            KeyError,
            TypeError,
            ValueError,
        ) as err:
            cached = self._cycle_start_by_account.get(src_acct_id)
            if (
                cached is not None
                and (end.date() - cached.date()).days < _CYCLE_START_MAX_AGE_DAYS
            ):
                _LOGGER.debug(
                    "Billing cycle lookup failed for meter %s (%s); "
                    "reusing cached cycle start %s",
                    serial_number,
                    err,
                    cached.date(),
                )
                return cached
            _LOGGER.warning(
                "Could not derive the bill cycle start for meter %s: %s",
                serial_number,
                err,
            )
            return None

        derived = datetime.combine(cycle_start, time.min)
        self._cycle_start_by_account[src_acct_id] = derived
        return derived

    async def _async_update_monthly_usage(
        self, serial_number: str, cycle_start: datetime | None
    ) -> dict[str, Any] | None:
        """
        Refresh a meter's bill-cycle usage summary (see sensor.py).

        Returns the summary, whose bill amounts are account-wide, or None when
        it could not be fetched. A failure here only keeps the previous values;
        it must not abort statistics ingestion.
        """
        try:
            with _translate_auth_errors():
                summary = await self.api.get_monthly_usage(
                    serial_number, start_date=cycle_start
                )
        except (TimeoutError, ClientError, UpdateFailed) as err:
            _LOGGER.warning(
                "Could not fetch the bill-cycle summary for meter %s: %s",
                serial_number,
                _describe_request_error(err),
            )
            return None

        self.monthly_usage[serial_number] = {
            # Without a cycle start the endpoint windows thisPeriod to just
            # yesterday — a wrong-window value, so report unknown instead.
            # The other periods are computed server-side regardless.
            "this_cycle": (
                _summary_value(summary, "thisPeriod", "totalUsage")
                if cycle_start is not None
                else None
            ),
            "last_cycle": _summary_value(summary, "lastPeriod", "totalUsage"),
            "last_year": _summary_value(summary, "lastYearPeriod", "totalUsage"),
        }
        return summary

    async def _async_update_billing_payment_info(self) -> None:
        """
        Refresh billing and payment headline info for every account.

        A single login-wide call (keyed by account number, closed accounts
        included), so it runs once per poll rather than per meter. A failure
        only keeps the previous values; it must not abort statistics ingestion.
        """
        try:
            with _translate_auth_errors():
                info = await self.api.get_billing_payment_info(include_closed=True)
        except (TimeoutError, ClientError, UpdateFailed) as err:
            _LOGGER.warning(
                "Could not fetch billing and payment info: %s",
                _describe_request_error(err),
            )
            return

        self.billing_payment_info = info

    @staticmethod
    def _stat_start(start: datetime, interval: str) -> datetime:
        """
        Return the statistic timestamp for an interval's start.

        Daily usage is registered at noon rather than midnight to better
        represent when it occurred; hourly usage is recorded as-is.
        """
        return start + timedelta(hours=12) if interval == "DAILY" else start

    async def _async_update_cost(  # noqa: PLR0913
        self,
        *,
        cost_config: dict[str, Any],
        series: _MeterSeries,
        interval: str,
        src_acct_id: str,
        do_backfill: bool,
        reenabled: bool,
    ) -> bool:
        """
        Route a meter's cost update according to its configured mode.

        ``sensor`` prices from a price entity's statistics/state; ``static``
        prices every interval at a fixed rate; anything else (``off`` or an
        unconfigured meter) skips cost entirely, leaving existing cost
        statistics untouched. Backfill and incremental paths share the flat
        rate, so a static rate can also (re)price full history.

        Returns whether the meter's cost series now runs up to its stored
        consumption, which settles a pending re-enable (see
        _async_add_cost_statistics).
        """
        mode = cost_config.get("mode")
        if mode not in ("sensor", "static"):
            return False
        entity_id = cost_config.get("entity_id")
        static_price = cost_config.get("price") if mode == "static" else None
        if mode == "static" and static_price is None:
            return False
        if mode == "sensor" and not entity_id:
            if do_backfill:
                msg = f"No price entity configured for {series.name_prefix}"
                raise ValueError(msg)
            return False

        if do_backfill:
            await self._async_backfill_cost(
                entity_id=entity_id,
                static_price=static_price,
                series=series,
                interval=interval,
            )
            return True
        return await self._async_add_cost_statistics(
            entity_id=entity_id,
            static_price=static_price,
            series=series,
            interval=interval,
            src_acct_id=src_acct_id,
            reenabled=reenabled,
        )

    async def _async_cost_start(
        self, consumption_statistic_id: str, src_acct_id: str
    ) -> float | None:
        """
        Return where a flat-rate cost series starts, as an epoch timestamp.

        That is the account's current bill-cycle start, but no more than
        _COST_FRESH_START_LIMIT before the meter's newest consumption. None
        when the meter has no consumption yet.
        """
        last_consumption = await self._async_last_statistic(
            consumption_statistic_id, set()
        )
        if last_consumption is None:
            return None
        newest: float = last_consumption["start"]  # pyright: ignore[reportTypedDictNotRequiredAccess]
        start = newest - _COST_FRESH_START_LIMIT.total_seconds()
        cycle_start = self._cycle_start_by_account.get(src_acct_id)
        if cycle_start is not None:
            cycle_ts = cycle_start.replace(tzinfo=_DUKE_TZ).timestamp()
            # Just after a rollover Duke may have no usage in the new cycle
            # yet; start with the cycle that has usage rather than nothing.
            if cycle_ts <= newest:
                start = max(start, cycle_ts)
        return start

    async def _async_add_cost_statistics(  # noqa: PLR0913
        self,
        *,
        entity_id: str | None,
        static_price: float | None,
        series: _MeterSeries,
        interval: str,
        src_acct_id: str,
        reenabled: bool,
    ) -> bool:
        """
        Price stored consumption newer than the meter's last cost row.

        Cost is ``consumption * price`` per interval. In sensor mode the price
        is read from the entity's long-term statistics, carried forward across
        recording gaps (see _PriceMap); in static mode a fixed ``static_price``
        applies to every interval. The cost statistic is tracked independently
        of consumption (its own sum baseline) so it can start later than
        consumption: intervals before the sensor's first known price are
        omitted rather than recorded at a guessed or zero cost.

        Where a series starts depends on how the price is determined:

        - With price history, a new meter or one ``reenabled`` after being
          off is priced as far back as that history reaches; usage before the
          first known price waits for an explicit backfill.
        - At a flat rate (static, or an entity without price history), which
          says nothing about past rates, a new or re-enabled meter starts at
          the current bill cycle (see _async_cost_start).
        - Otherwise, a gap after the last cost row is an outage and is caught
          up in full.

        A re-enabled meter's running sum carries on from its last cost row.
        For the full-history (re)price, see _async_backfill_cost.

        Returns whether any cost rows were written.
        """
        consumption_statistic_id = series.consumption_id
        cost_statistic_id = series.cost_id
        self._statistic_ids.add(cost_statistic_id)

        # Resume the running sum from the last recorded cost point and append
        # only newer intervals. Cost is price-gated, so the series is NOT
        # contiguous like consumption; re-summing from the oldest bucket would
        # drop skipped intervals and corrupt the sum (a new point's sum falling
        # below the previous one's shows as negative cost).
        last_cost = await self._async_last_statistic(cost_statistic_id, {"sum"})
        if last_cost is not None:
            starting_sum = cast("float", last_cost["sum"])  # pyright: ignore[reportTypedDictNotRequiredAccess]
            last_cost_time: float | None = last_cost["start"]  # pyright: ignore[reportTypedDictNotRequiredAccess]
        else:
            starting_sum = 0.0
            last_cost_time = None
        flat_start: float | None = None
        if last_cost_time is None or reenabled:
            flat_start = await self._async_cost_start(
                consumption_statistic_id, src_acct_id
            )
            if flat_start is None:
                return False
        since = last_cost_time if last_cost_time is not None else 0.0
        if static_price is not None and flat_start is not None:
            # A static rate never reaches past its start; skip reading it.
            since = max(since, flat_start)

        # Read at hourly resolution so the stored starts come back exactly as
        # written (top-of-hour for electric, noon for gas).
        consumption = await get_instance(self.hass).async_add_executor_job(
            statistics_during_period,
            self.hass,
            dt_util.utc_from_timestamp(since),
            None,
            {consumption_statistic_id},
            "hour",
            None,
            {"state"},
        )
        rows = sorted(
            (
                row
                for row in consumption.get(consumption_statistic_id, [])
                if row.get("state") is not None
                and (last_cost_time is None or row["start"] > last_cost_time)
            ),
            key=lambda row: row["start"],
        )
        if not rows:
            return False

        # An ET datetime satisfies both _PriceMap key derivations (see
        # _async_backfill_cost); the stored start is reused verbatim.
        usage_keys = [datetime.fromtimestamp(row["start"], tz=_DUKE_TZ) for row in rows]
        # A static rate is a flat price at every interval: an empty map (so
        # price_at() always returns None) plus the rate as the fallback price.
        if static_price is not None:
            price_map = _PriceMap(interval, [], [])
            pre_history_price: float | None = static_price
        else:
            if entity_id is None:
                return False
            price_map = await self._async_get_price_map(
                entity_id, usage_keys[0], usage_keys[-1], interval
            )
            # With no long-term statistics, every interval is "pre-history" and
            # this flat current-state fallback prices all of them. With a map
            # present it stays None, so pre-first-price intervals are skipped.
            pre_history_price = None
            if not price_map:
                pre_history_price = self._get_current_price(entity_id)
                if pre_history_price is None:
                    # A price sensor with neither LTS over the unpriced usage
                    # nor a numeric state is dead/misconfigured. The usage
                    # stays unpriced and is retried on the next poll.
                    _LOGGER.warning(
                        "Price sensor %s has no statistics for the unpriced "
                        "usage and no numeric state; skipping cost for %s",
                        entity_id,
                        cost_statistic_id,
                    )
                    return False

        samples = [
            (lookup, dt_util.utc_from_timestamp(row["start"]), row["state"])
            for lookup, row in zip(usage_keys, rows, strict=True)
        ]
        if not price_map and flat_start is not None:
            # A flat rate says nothing about past rates: start a new or
            # re-enabled meter at the current bill cycle instead.
            samples = [s for s in samples if s[1].timestamp() >= flat_start]
        written = self._write_cost_statistics(
            series=series,
            samples=samples,
            price_map=price_map,
            pre_history_price=pre_history_price,
            starting_sum=starting_sum,
            log_verb="Adding",
        )
        return written > 0

    def _write_cost_statistics(  # noqa: PLR0913
        self,
        *,
        series: _MeterSeries,
        samples: Iterable[tuple[datetime, datetime, float]],
        price_map: _PriceMap,
        pre_history_price: float | None,
        starting_sum: float,
        log_verb: str,
    ) -> int:
        """
        Price each ``(lookup_dt, stat_start, energy)`` sample and write the series.

        ``price_map.price_at`` supplies the carried-forward price; an interval
        with no prior price falls back to ``pre_history_price`` (None skips it).
        The running sum accumulates from ``starting_sum``. Returns the number
        of rows written.
        """
        cost_sum = starting_sum
        cost_statistics: list[StatisticData] = []
        for lookup_dt, stat_start, energy in samples:
            price = price_map.price_at(lookup_dt)
            if price is None:
                price = pre_history_price
            if price is None:
                continue
            cost = energy * price
            cost_sum += cost
            cost_statistics.append(
                StatisticData(start=stat_start, state=cost, sum=cost_sum)
            )

        _LOGGER.debug(
            "%s %s statistics for %s", log_verb, len(cost_statistics), series.cost_id
        )
        if cost_statistics:
            async_add_external_statistics(
                self.hass,
                self._cost_metadata(series),
                cost_statistics,
            )
            self._stats_queued = True
        return len(cost_statistics)

    def _cost_metadata(self, series: _MeterSeries) -> StatisticMetaData:
        """Return the metadata for a meter's cost statistic."""
        return StatisticMetaData(
            mean_type=StatisticMeanType.NONE,
            has_sum=True,
            name=f"{series.name_prefix} Cost",
            source=DOMAIN,
            statistic_id=series.cost_id,
            unit_class=None,
            unit_of_measurement=self.hass.config.currency,
        )

    async def _async_backfill_cost(
        self,
        *,
        entity_id: str | None,
        static_price: float | None,
        series: _MeterSeries,
        interval: str,
    ) -> None:
        """
        Reprice the full consumption history into the cost statistic.

        Reads the stored consumption statistics (rather than re-fetching from
        Duke) and prices every interval. In sensor mode, gaps inside the price
        history carry the most recent prior price forward (see _PriceMap), and
        intervals that predate the sensor's history use the earliest available
        price — a deliberate backward-fill that only this explicit full-history
        action performs (the incremental path skips pre-history intervals
        instead). In static mode every interval is priced at ``static_price``.
        The sum is rebuilt from zero across the whole series, overwriting any
        incremental cost rows.
        """
        consumption_statistic_id = series.consumption_id
        cost_statistic_id = series.cost_id

        # Read at hourly resolution so the stored starts come back exactly as
        # written (top-of-hour for electric, noon for gas) — a "day" period would
        # re-bucket gas to midnight and misalign it against the incremental path.
        # Read from the epoch: stored history can outlive Duke's ~3-year window.
        consumption = await get_instance(self.hass).async_add_executor_job(
            statistics_during_period,
            self.hass,
            dt_util.utc_from_timestamp(0),
            None,
            {consumption_statistic_id},
            "hour",
            None,
            {"state"},
        )
        rows = sorted(
            consumption.get(consumption_statistic_id, []),
            key=lambda row: row["start"],
        )
        if not rows:
            _LOGGER.debug(
                "No consumption history to backfill for %s", cost_statistic_id
            )
            return

        # A static rate prices the whole history flat: empty map, rate as the
        # (backward-filled) fallback for every interval.
        if static_price is not None:
            price_map = _PriceMap(interval, [], [])
            earliest_price: float | None = static_price
        else:
            if entity_id is None:
                return
            price_map = await self._async_get_price_map(
                entity_id,
                dt_util.utc_from_timestamp(rows[0]["start"]),
                dt_util.utc_from_timestamp(rows[-1]["start"]),
                interval,
            )
            # Pre-history intervals (before the sensor's first price) are
            # backward-filled with the earliest known price; with no LTS map at
            # all the whole history is repriced at the current state as a flat rate.
            earliest_price = price_map.earliest
            if earliest_price is None:
                earliest_price = self._get_current_price(entity_id)
                if earliest_price is None:
                    # The user explicitly requested a backfill; make its failure
                    # visible instead of completing silently with no cost data.
                    msg = (
                        f"Price entity {entity_id} has no statistics or current "
                        f"price to backfill {cost_statistic_id}"
                    )
                    raise ValueError(msg)

        # An ET datetime satisfies both _PriceMap key derivations:
        # .timestamp() is tz-independent and .date() needs Eastern. The stored
        # start (already top-of-hour/noon) is reused verbatim as the stat start.
        samples = (
            (
                datetime.fromtimestamp(row["start"], tz=_DUKE_TZ),
                dt_util.utc_from_timestamp(row["start"]),
                row["state"],
            )
            for row in rows
            if row.get("state") is not None
        )
        self._write_cost_statistics(
            series=series,
            samples=samples,
            price_map=price_map,
            pre_history_price=earliest_price,
            starting_sum=0.0,
            log_verb="Backfilling",
        )

    def _get_current_price(self, entity_id: str) -> float | None:
        """
        Return the price sensor's current numeric state, or None.

        Used as a flat-price fallback when the sensor has no long-term
        statistics to read a per-interval price from.
        """
        state = self.hass.states.get(entity_id)
        if state is None or state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE, ""):
            return None
        try:
            price = float(state.state)
        except ValueError, TypeError:
            return None
        # "inf" and "nan" parse cleanly but would poison every cost stat
        # derived from them.
        return price if isfinite(price) else None

    async def _async_get_price_map(
        self,
        entity_id: str,
        start: datetime,
        end: datetime,
        interval: str,
    ) -> _PriceMap:
        """
        Build a _PriceMap from a price sensor's long-term statistics.

        Always queries hourly means (aligned to the hour in UTC, so they match
        the hourly usage keys exactly). For HOURLY meters the map is keyed by
        the hour's epoch timestamp; for DAILY meters the hourly means are
        averaged into each Eastern calendar day (keyed by ``date``), which keeps
        the day boundary correct regardless of the recorder's own timezone.
        """
        # Extend the window by a full day so the final interval's hourly buckets
        # are all included (end is exclusive, and DAILY needs the whole day).
        raw = await get_instance(self.hass).async_add_executor_job(
            statistics_during_period,
            self.hass,
            start,
            end + timedelta(days=1),
            {entity_id},
            "hour",
            None,
            {"mean"},
        )
        rows = raw.get(entity_id, [])

        if interval == "HOURLY":
            pairs: list[tuple[float | date, float]] = sorted(
                (row["start"], row["mean"])
                for row in rows
                if row.get("mean") is not None
            )
        else:
            daily: dict[date, list[float]] = {}
            for row in rows:
                if row.get("mean") is None:
                    continue
                day = datetime.fromtimestamp(row["start"], tz=_DUKE_TZ).date()
                daily.setdefault(day, []).append(row["mean"])
            pairs = sorted(
                (day, sum(means) / len(means)) for day, means in daily.items()
            )

        return _PriceMap(
            interval=interval,
            keys=[key for key, _ in pairs],
            prices=[price for _, price in pairs],
        )

    async def _async_get_energy_usage(
        self, meter: dict[str, Any], start_time: float | None = None
    ) -> tuple[_Usage, str]:
        """
        Get energy usage.

        If start_time is None, get usage since account activation (or as far
        back as possible), otherwise since start_time - 30 days to allow
        corrections in data.

        Duke Energy provides hourly data all the way back to ~3 years.

        Returns a tuple of (usage, interval): usage keyed by read start, oldest
        first, and interval "HOURLY" or "DAILY".
        """
        lookback = timedelta(days=30)
        one = timedelta(days=1)
        if start_time is None:
            # Max 3 years of data
            start = dt_util.now(_DUKE_TZ) - timedelta(days=3 * 365)
        else:
            start = datetime.fromtimestamp(start_time, tz=_DUKE_TZ) - lookback
        agreement_date = dt_util.parse_datetime(meter["agreementActiveDate"])
        if agreement_date is not None:
            start = max(agreement_date.replace(tzinfo=_DUKE_TZ), start)

        start = start.replace(hour=0, minute=0, second=0, microsecond=0)
        end = (
            dt_util.now(_DUKE_TZ).replace(hour=0, minute=0, second=0, microsecond=0)
            - one
        )
        _LOGGER.debug("Data lookup range: %s - %s", start, end)

        service = SERVICE_TYPES[meter["serviceType"]]
        run_interval, run_period = service.interval, service.period

        start_step = max(end - lookback, start)
        end_step = end
        usage: _Usage = {}
        while True:
            _LOGGER.debug(
                "Getting %s %s usage: %s - %s",
                meter["serviceType"].lower().capitalize(),
                run_interval.lower(),
                start_step,
                end_step,
            )
            try:
                results = await self._async_fetch_history_window(
                    meter, run_interval, run_period, start_step, end_step
                )

                # Windows run newest first and do not overlap; should one
                # ever repeat a read, the newer window's value is kept.
                for read_start, reading in results["data"].items():
                    usage.setdefault(read_start, reading)

                for missing in results["missing"]:
                    _LOGGER.debug("Missing data: %s", missing)

                # Set next range
                end_step = start_step - one
                start_step = max(start_step - lookback, start)

                # Make sure we don't go back too far
                if end_step < start:
                    break
            except ClientResponseError as err:
                if (
                    HTTPStatus.BAD_REQUEST
                    <= err.status
                    < HTTPStatus.INTERNAL_SERVER_ERROR
                    and err.status not in _NOT_END_OF_HISTORY
                ):
                    # A rejected range is how the API reports that no more
                    # data exists: the walk backwards is done.
                    break
                raise _request_failed(
                    self._history_retry_msg(meter, start_step, end_step, err), err
                ) from err
            except (TimeoutError, ClientError) as err:
                # An outage says nothing about where history ends. Failing the
                # poll keeps a partial import from being recorded as complete.
                raise _request_failed(
                    self._history_retry_msg(meter, start_step, end_step, err), err
                ) from err

        _LOGGER.debug("Got %s meter usage reads", len(usage))
        # Oldest first: the caller accumulates the running sum in this order,
        # so it must not depend on how the windows or the API ordered reads.
        return dict(sorted(usage.items())), run_interval

    async def _async_fetch_history_window(
        self,
        meter: dict[str, Any],
        interval: ReadingInterval,
        period: GraphPeriod,
        start: datetime,
        end: datetime,
    ) -> dict[str, Any]:
        """
        Fetch one window of usage history.

        A CDN refusal fails the poll as _translate_auth_errors would, but
        names the meter and window like any other failed history request.
        """
        with _translate_auth_errors():
            try:
                return await self.api.get_energy_usage(
                    meter["serialNum"], interval, period, start, end
                )
            except DukeEnergyBlockedError as err:
                raise UpdateFailed(
                    self._history_retry_msg(meter, start, end, err)
                ) from err

    @staticmethod
    def _history_retry_msg(
        meter: dict[str, Any], start: datetime, end: datetime, err: BaseException
    ) -> str:
        """Describe a failed history request: which meter, window and cause."""
        return (
            f"Duke Energy {meter['serviceType'].lower()} history request for "
            f"{start.date()} to {end.date()} failed ({_describe_request_error(err)}); "
            "retry on the next poll"
        )
