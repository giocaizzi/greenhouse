"""Hypothesis properties of the engine's pure helpers (characterization).

Pins what holds *today* for ``logic/cleaning.py``, ``logic/timing.py``,
``logic/stress.py``, ``logic/trends.py``, ``logic/fallback.py`` and
``logic/plant_needs.py``. Where an intuitive property does not hold, the actual
behavior is pinned with an explicit example (``*_current_behavior``).

Hypothesis runs derandomized with a modest example budget so the suite is
deterministic and fast; no assert depends on shrinking.
"""

from __future__ import annotations

import copy
import itertools
import statistics
from dataclasses import dataclass
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, TypeVar, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import pytest
import time_machine
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from engine_grid import plant_database
from golden import FROZEN_INSTANT
from greenhouse_core.constants import (
    CLEANING_MAD_FLOOR,
    CLEANING_MAD_SCALE,
    CLEANING_SHORT_SERIES_MIN_READINGS,
    DEFAULT_DURATION_MINUTES,
    DEFAULT_SEASON_MULTIPLIER_INDOOR,
    DEFAULT_SEASON_MULTIPLIER_OUTDOOR,
    MAX_INTERVAL_HOURS,
    MIN_INTERVAL_HOURS,
    SENSOR_PHYSICAL_RANGES,
    TREND_MOISTURE_THRESHOLD,
)
from greenhouse_core.logic.cleaning import (
    _hampel_outlier_mask,
    clean_readings,
    clean_readings_around,
    clean_readings_desc,
)
from greenhouse_core.logic.decision import Action, PerSensorSnapshot, SensorSnapshot, Trends, TriggerCode
from greenhouse_core.logic.fallback import temperature_based_decision
from greenhouse_core.logic.plant_needs import (
    analyze_water_needs,
    get_ideal_humidity_range,
    get_ideal_temp_range,
    moisture_target_range,
    parse_moisture_target,
)
from greenhouse_core.logic.stress import detect_stress_conditions
from greenhouse_core.logic.timing import (
    Environment,
    Season,
    is_within_irrigation_window,
    is_within_quiet_hours,
    season_for,
    seasonal_multiplier,
)
from greenhouse_core.logic.trends import analyze_historical_trends

if TYPE_CHECKING:
    from collections.abc import Iterable

    from greenhouse_core.models import IrrigationWindow, SensorReading
    from greenhouse_core.repository import IrrigationRepository

_T = TypeVar("_T")

# Independent oracle values (deliberately not imported from the engine, so the properties pin them).
BUNDLED_MULTIPLIER_RANGE = (0.1, 1.6)  # smallest / largest seasonal multiplier in the bundled plant DB
ORACLE_SATURATED_SOIL = 70  # over-watering needs a current reading above this (and above its band)
ORACLE_STEEP_DECLINE = -10  # a declining trend steeper than this is "steep"
ORACLE_HIGH_STARTS_PER_DAY = 3  # more starts per day than this over the week is "high"
ORACLE_DAYS_PER_WEEK = 7
ORACLE_FALLBACK_CONFIDENCE = 0.6
MOISTURE_PERCENT_MAX = 100.0

PROFILE = settings(
    derandomize=True,
    deadline=None,
    max_examples=150,
    database=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.function_scoped_fixture],
)
NUMERIC = ("temperature", "soil_moisture", "env_humidity", "light")
TZS = ["UTC", "Europe/Rome", "America/New_York", "Australia/Sydney", "Asia/Kolkata", "Not/AZone", None]
SEASONS: tuple[Season, ...] = ("winter", "spring", "summer", "autumn")


@dataclass
class Row:
    """Duck-typed ``SensorReading`` (only the attributes the cleaner reads)."""

    timestamp: int
    temperature: float | None = None
    soil_moisture: float | None = None
    env_humidity: float | None = None
    light: int | None = None
    battery_state: str | None = None
    water_warning: bool | None = None


def _as_rows(rows: list[Row]) -> list[SensorReading]:
    """Hand the duck-typed rows to the cleaners, which read only the attributes ``Row`` mirrors."""
    return cast("list[SensorReading]", rows)


def _maybe(strategy: st.SearchStrategy[_T]) -> st.SearchStrategy[_T | None]:
    return st.one_of(st.none(), strategy)


_value = {
    "temperature": _maybe(st.floats(-60, 100, allow_nan=False)),
    "soil_moisture": _maybe(st.floats(-10, 120, allow_nan=False)),
    "env_humidity": _maybe(st.floats(-10, 120, allow_nan=False)),
    "light": _maybe(st.integers(-100, 250_000)),
}


def _numeric_values(draw: st.DrawFn) -> dict[str, Any]:
    return {f: draw(_value[f]) for f in NUMERIC}


@st.composite
def series(draw: st.DrawFn, min_size: int = 0, max_size: int = 30) -> list[Row]:
    """One sensor's readings: unique timestamps, any insertion order."""
    stamps = draw(st.lists(st.integers(0, 10**6), min_size=min_size, max_size=max_size, unique=True))
    rows = [
        Row(
            timestamp=ts,
            battery_state=draw(_maybe(st.sampled_from(["low", "middle", "high"]))),
            water_warning=draw(_maybe(st.booleans())),
            **_numeric_values(draw),
        )
        for ts in stamps
    ]
    return draw(st.permutations(rows))


# ── cleaning ─────────────────────────────────────────────────────────────────


@PROFILE
@given(series())
def test_clean_readings_is_a_masked_subset_sorted_ascending(rows: list[Row]) -> None:
    """Every input row comes back once (ASC); each numeric value is kept verbatim or nulled.

    The DESC cleaned view is exactly the ASC view reversed (invariant 10 ordering).
    """
    snapshot = copy.deepcopy(rows)

    cleaned = clean_readings(_as_rows(rows))

    assert rows == snapshot  # input never mutated
    assert [c.timestamp for c in cleaned] == sorted(r.timestamp for r in rows)
    by_ts = {r.timestamp: r for r in rows}
    for c in cleaned:
        raw = by_ts[c.timestamp]
        assert (c.battery_state, c.water_warning) == (raw.battery_state, raw.water_warning)
        for f in NUMERIC:
            value = getattr(c, f)
            assert value is None or value == getattr(raw, f)
            if value is not None:
                low, high = SENSOR_PHYSICAL_RANGES[f]
                assert low <= value <= high
    assert clean_readings_desc(_as_rows(rows)) == list(reversed(cleaned))


@PROFILE
@given(series(max_size=CLEANING_SHORT_SERIES_MIN_READINGS - 1))
def test_clean_readings_short_series_only_range_gates(rows: list[Row]) -> None:
    """Below CLEANING_SHORT_SERIES_MIN_READINGS (3) per metric, only the range gate removes values."""
    for c in clean_readings(_as_rows(rows)):
        raw = next(r for r in rows if r.timestamp == c.timestamp)
        for f in NUMERIC:
            low, high = SENSOR_PHYSICAL_RANGES[f]
            raw_value = getattr(raw, f)
            expected = raw_value if raw_value is not None and low <= raw_value <= high else None
            assert getattr(c, f) == expected


@PROFILE
@given(st.floats(0, 100, allow_nan=False), st.integers(0, 40))
def test_clean_readings_flat_run_is_untouched(level: float, n: int) -> None:
    """Cleaning never alters a perfectly flat series."""
    rows = [Row(timestamp=i * 600, soil_moisture=level) for i in range(n)]

    assert [c.soil_moisture for c in clean_readings(_as_rows(rows))] == [level] * n


@PROFILE
@given(series(), st.integers(0, 10**6))
def test_clean_readings_around_preserves_partition_and_matches_joint_cleaning(rows: list[Row], split_ts: int) -> None:
    """Cleaning around a split keeps each side's rows and equals cleaning the joined series."""
    before = [r for r in rows if r.timestamp < split_ts]
    after = [r for r in rows if r.timestamp >= split_ts]

    cleaned_before, cleaned_after = clean_readings_around(_as_rows(before), _as_rows(after))

    assert len(cleaned_before) == len(before)
    assert len(cleaned_after) == len(after)
    assert cleaned_before + cleaned_after == clean_readings(_as_rows(rows))


def test_clean_readings_is_not_idempotent_current_behavior() -> None:
    """Pins current behavior: cleaning a cleaned series can drop *more* values.

    Removing a spike shrinks/shifts the neighbours' Hampel windows, so a value that
    was in-band on the first pass can be flagged on the second. Consumers clean
    exactly once (raw rows → cleaned view), so this is an observation, not a bug.
    """
    soils = [0.0, 0.0, 0.0, 10.0, 0.0, 10.0]
    rows = [Row(timestamp=i * 600, soil_moisture=s) for i, s in enumerate(soils)]

    once = clean_readings(_as_rows(rows))
    twice = clean_readings(once)

    assert [c.soil_moisture for c in once] == [0.0, 0.0, 0.0, None, 0.0, 10.0]
    assert [c.soil_moisture for c in twice] == [0.0, 0.0, 0.0, None, 0.0, None]


# ── timing ───────────────────────────────────────────────────────────────────

_YEAR_START = int(datetime(2026, 1, 1, tzinfo=UTC).timestamp())
_YEAR_END = int(datetime(2027, 1, 1, tzinfo=UTC).timestamp())
_NORTH = {12: "winter", 1: "winter", 2: "winter", 3: "spring", 4: "spring", 5: "spring"}
_NORTH |= {6: "summer", 7: "summer", 8: "summer", 9: "autumn", 10: "autumn", 11: "autumn"}


def _local_month(ts: int, tz: str | None) -> int:
    try:
        zone = ZoneInfo(tz) if tz else ZoneInfo("UTC")
    except ZoneInfoNotFoundError:  # bad names fall back to UTC in production too
        zone = ZoneInfo("UTC")
    return datetime.fromtimestamp(ts, tz=zone).month


@PROFILE
@given(st.integers(_YEAR_START, _YEAR_END - 1), st.sampled_from(TZS))
def test_season_for_is_the_meteorological_season_of_the_local_month(ts: int, tz: str | None) -> None:
    """The season is the meteorological season of the local month, shifted six months in the south."""
    month = _local_month(ts, tz)

    assert season_for(ts, tz_name=tz) == _NORTH[month]
    assert season_for(ts, tz_name=tz, hemisphere="southern") == _NORTH[(month + 5) % 12 + 1]


@pytest.mark.parametrize(
    ("tz", "expected"),
    [
        ("UTC", {"winter": 2160, "spring": 2208, "summer": 2208, "autumn": 2184}),
        # DST shifts one hour between spring and autumn in local-month terms.
        ("Europe/Rome", {"winter": 2160, "spring": 2207, "summer": 2208, "autumn": 2185}),
        ("Australia/Sydney", {"winter": 2160, "spring": 2209, "summer": 2208, "autumn": 2183}),
    ],
)
def test_season_for_hourly_census_over_2026(tz: str, expected: dict[str, int]) -> None:
    """Exhaustive: every hour of 2026 maps to a season; per-season hour counts pinned."""
    counts = dict.fromkeys(SEASONS, 0)
    for ts in range(_YEAR_START, _YEAR_END, 3600):
        counts[season_for(ts, tz_name=tz)] += 1

    assert counts == expected


@pytest.mark.parametrize(
    ("local", "season", "utc_season"),
    [
        ((2026, 2, 28, 23, 59, 59), "winter", "winter"),
        ((2026, 3, 1, 0, 0, 0), "spring", "winter"),  # 23:00 UTC Feb 28
        ((2026, 5, 31, 23, 59, 59), "spring", "spring"),
        ((2026, 6, 1, 0, 0, 0), "summer", "spring"),  # 22:00 UTC May 31 (CEST)
        ((2026, 8, 31, 23, 59, 59), "summer", "summer"),
        ((2026, 9, 1, 0, 0, 0), "autumn", "summer"),
        ((2026, 11, 30, 23, 59, 59), "autumn", "autumn"),
        ((2026, 12, 1, 0, 0, 0), "winter", "autumn"),
    ],
)
def test_season_for_boundaries_are_local_midnight(
    local: tuple[int, int, int, int, int, int], season: str, utc_season: str
) -> None:
    """Season boundaries fall at local midnight, so the same instant can differ by timezone."""
    ts = int(datetime(*local, tzinfo=ZoneInfo("Europe/Rome")).timestamp())

    assert season_for(ts, tz_name="Europe/Rome") == season
    assert season_for(ts, tz_name="UTC") == utc_season


_multiplier_table = st.dictionaries(st.sampled_from(SEASONS), _maybe(st.floats(0.05, 3.0, allow_nan=False)))


@PROFILE
@given(
    st.sampled_from(SEASONS),
    st.sampled_from(["indoor", "outdoor", "greenhouse"]),
    _maybe(_multiplier_table),
    _maybe(_multiplier_table),
)
def test_seasonal_multiplier_precedence_plant_then_category_then_builtin(
    season: Season, env: str, plant: dict[str, Any] | None, category: dict[str, Any] | None
) -> None:
    """The seasonal multiplier prefers the plant override, then the category, then the built-in table."""
    # env includes "greenhouse" on purpose: anything but "outdoor" takes the indoor table.
    environment = cast("Environment", env)
    result = seasonal_multiplier(season, environment=environment, plant_override=plant, category_override=category)

    assert isinstance(result, float)
    if plant and plant.get(season) is not None:
        assert result == plant[season]
    elif category and category.get(season) is not None:
        assert result == category[season]
    else:
        table = DEFAULT_SEASON_MULTIPLIER_OUTDOOR if env == "outdoor" else DEFAULT_SEASON_MULTIPLIER_INDOOR
        assert result == table[season]


def test_seasonal_multiplier_range_over_bundled_plant_data() -> None:
    """Every multiplier reachable from the bundled plant DB lies in [0.1, 1.6]."""
    pdb = plant_database()
    seen: set[float] = set()
    species = [*pdb.list_species(), "Plantus fictitius"]
    env_keys: tuple[tuple[Environment, str], ...] = (
        ("indoor", "season_frequency_multiplier"),
        ("outdoor", "season_frequency_multiplier_outdoor"),
    )
    for name, category in itertools.product(species, [*pdb.list_categories(), None]):
        care = pdb.get_care_data(species=name, category=category)
        for (env, key), season in itertools.product(env_keys, SEASONS):
            seen.add(
                seasonal_multiplier(
                    season,
                    environment=env,
                    plant_override=care.get(key),
                    category_override=care["_category_defaults"].get(key),
                )
            )

    assert min(seen) == BUNDLED_MULTIPLIER_RANGE[0]
    assert max(seen) == BUNDLED_MULTIPLIER_RANGE[1]
    assert all(BUNDLED_MULTIPLIER_RANGE[0] <= m <= BUNDLED_MULTIPLIER_RANGE[1] for m in seen)


@PROFILE
@given(st.integers(0, 23), st.integers(0, 23), st.integers(_YEAR_START, _YEAR_END), st.sampled_from(TZS))
def test_quiet_hours_window_and_its_complement_partition_the_day(start: int, end: int, ts: int, tz: str | None) -> None:
    """A quiet-hours window and its swapped complement cover every hour exactly once."""
    inside = is_within_quiet_hours(start_hour=start, end_hour=end, now_unix=ts, tz_name=tz)
    swapped = is_within_quiet_hours(start_hour=end, end_hour=start, now_unix=ts, tz_name=tz)

    if start == end:
        assert inside is False
        assert swapped is False
    else:
        assert inside != swapped
    assert is_within_quiet_hours(start_hour=None, end_hour=end, now_unix=ts, tz_name=tz) is False
    assert is_within_quiet_hours(start_hour=start, end_hour=None, now_unix=ts, tz_name=tz) is False


@PROFILE
@given(
    st.lists(
        st.builds(
            SimpleNamespace,
            start_hour=st.integers(0, 23),
            end_hour=st.integers(0, 23),
            weekday_mask=st.integers(0, 127),
        ),
        max_size=4,
    ),
    st.integers(_YEAR_START, _YEAR_END),
    st.sampled_from(TZS),
)
def test_irrigation_window_is_any_matching_row_and_no_rows_means_allowed(
    windows: list[SimpleNamespace], ts: int, tz: str | None
) -> None:
    """Any matching window allows irrigation, and no windows allows every hour (issue #83)."""
    # Duck-typed windows: the check reads only start_hour / end_hour / weekday_mask.
    rows = cast("list[IrrigationWindow]", windows)
    result = is_within_irrigation_window(rows, now_unix=ts, tz_name=tz)

    if not windows:
        assert result is True
    else:
        each = [is_within_irrigation_window([w], now_unix=ts, tz_name=tz) for w in rows]
        assert result == any(each)
        assert not any(each[i] for i, w in enumerate(windows) if w.weekday_mask == 0 or w.start_hour == w.end_hour)


# ── stress / trends (fake repository) ────────────────────────────────────────


class FakeRepo:
    """Minimal read-only repository double for the trend / stress helpers."""

    def __init__(
        self,
        plants: Iterable[SimpleNamespace] = (),
        readings: dict[int, list[Row]] | None = None,
        events: Iterable[SimpleNamespace] = (),
        *,
        irrigator: bool = True,
    ) -> None:
        """Serve the given plants, per-sensor readings and events; ``irrigator`` toggles the pump."""
        self._plants = list(plants)
        self._readings = readings or {}
        self._events = list(events)
        self._irrigator = SimpleNamespace(id=1) if irrigator else None

    def get_plants_in_cluster(self, cluster_id: int) -> list[SimpleNamespace]:
        """Return the configured plants."""
        del cluster_id  # signature mirrors the real one; unused by this fake
        return self._plants

    def get_sensors_in_cluster(self, cluster_id: int) -> list[SimpleNamespace]:
        """Return one sensor per configured reading series."""
        del cluster_id  # signature mirrors the real one; unused by this fake
        return [SimpleNamespace(id=sid) for sid in sorted(self._readings)]

    def get_recent_readings(self, sensor_id: int, hours: int = 24) -> list[Row]:
        """Return a sensor's readings newest first, like the real repository."""
        del hours  # signature mirrors the real one; unused by this fake
        return sorted(self._readings[sensor_id], key=lambda r: r.timestamp, reverse=True)

    def judged_since(self, sensor_id: int) -> int:
        """No assignment history in this fake: every reading counts."""
        del sensor_id  # no assignment history in this fake: no sensor was moved
        return 0

    def get_judged_readings(self, sensor_id: int, hours: int = 24) -> list[Row]:
        """Every reading of the sensor (nothing was moved)."""
        return self.get_recent_readings(sensor_id, hours)

    def get_irrigator_for_cluster(self, cluster_id: int) -> SimpleNamespace | None:
        """Return the pump, or None when the cluster has none."""
        del cluster_id  # signature mirrors the real one; unused by this fake
        return self._irrigator

    def get_recent_events(self, irrigator_id: int, hours: int = 24) -> list[SimpleNamespace]:
        """Return the configured irrigation events."""
        del irrigator_id, hours  # signature mirrors the real one; unused by this fake
        return self._events


def _as_repo(repo: FakeRepo) -> IrrigationRepository:
    """Hand the double to the helpers under test, which call only the read methods it implements."""
    return cast("IrrigationRepository", repo)


_plants = st.lists(
    st.builds(
        SimpleNamespace,
        species=st.sampled_from(["Monstera deliciosa", "Dracaena marginata", "Unknown fern", "Plantus fictitius"]),
        category=st.sampled_from(["tropical", "fern", "cacti", None]),
    ),
    max_size=3,
).map(lambda plants: [SimpleNamespace(id=i + 1, soil_moisture_target=None, **vars(p)) for i, p in enumerate(plants)])
_per_sensor = st.lists(
    st.builds(
        PerSensorSnapshot,
        sensor_id=st.integers(1, 9),
        name=st.sampled_from(["Soil A", "Soil B", "Soil C"]),
        plant_id=st.one_of(st.none(), st.integers(1, 4)),
        latest_soil_moisture=st.floats(0, 100, allow_nan=False),
    ),
    max_size=3,
)
_snapshots = st.builds(
    SensorSnapshot,
    avg_temperature=_maybe(st.floats(-40, 80, allow_nan=False)),
    avg_env_humidity=_maybe(st.floats(0, 100, allow_nan=False)),
    avg_soil_moisture=_maybe(st.floats(0, 100, allow_nan=False)),
    avg_light=_maybe(st.floats(16, 200_000, allow_nan=False)),
    water_warnings=st.lists(st.sampled_from(["Soil A", "Soil B"]), max_size=2, unique=True),
    per_sensor=_per_sensor,
)
_trends = st.builds(
    Trends,
    soil_moisture_trend=st.sampled_from([None, "declining", "rising", "stable"]),
    soil_moisture_delta=st.floats(-100, 100, allow_nan=False),
    temperature_trend=st.sampled_from([None, "rising", "falling", "stable"]),
    irrigation_frequency_low=st.booleans(),
    irrigation_frequency_high=st.booleans(),
)


@PROFILE
@given(_plants, _snapshots, _trends)
def test_detect_stress_conditions_rules(
    plants: list[SimpleNamespace], snapshot: SensorSnapshot, trends: Trends
) -> None:
    """No exceptions over the valid domain; each indicator is set exactly by its documented rule."""
    with time_machine.travel(FROZEN_INSTANT, tick=False):
        stress = detect_stress_conditions(_as_repo(FakeRepo(plants)), plant_database(), 1, snapshot, trends)

    assert (stress.water_warning is not None) == bool(snapshot.water_warnings)
    # Per sensor, its current reading against its own plant's band (unlinked or unknown plant → the cluster's
    # widest band). Over-watering: some reading above max(70, band max), none below its band, + high frequency
    # or a rising trend.
    care = [plant_database().get_care_data(species=p.species, category=p.category) for p in plants]
    ranges = [moisture_target_range(c) for c in care]
    widest = (min(r[0] for r in ranges), max(r[1] for r in ranges)) if ranges else (45.0, 65.0)
    own = dict(zip((p.id for p in plants), ranges, strict=True))
    current = [(s.latest_soil_moisture, own.get(s.plant_id, widest)) for s in snapshot.per_sensor]
    expect_over = (
        any(v > max(ORACLE_SATURATED_SOIL, hi) for v, (_, hi) in current)
        and not any(v < lo for v, (lo, _) in current)
        and (trends.irrigation_frequency_high or trends.soil_moisture_trend == "rising")
    )
    assert (stress.over_watering is not None) == expect_over
    # Water stress: critical = min(30, band min - 15), low = critical + 10. Over-watering or any sensor above its
    # own band vetoes it.
    steep = trends.soil_moisture_trend == "declining" and trends.soil_moisture_delta < ORACLE_STEEP_DECLINE
    dry = any(v < min(30.0, lo - 15) or (steep and v < min(30.0, lo - 15) + 10) for v, (lo, _) in current)
    vetoed = expect_over or any(v > hi for v, (_, hi) in current)
    assert (stress.water_stress is not None) == (dry and not vetoed)
    if not plants:
        assert stress.heat_stress is None
        assert stress.low_env_humidity is None
        assert stress.low_light is None
    assert stress.learning_alerts == []


_trend_series = st.lists(
    st.tuples(st.integers(0, 48 * 3600), _maybe(st.floats(0, 100, allow_nan=False)), _maybe(st.floats(-5, 45))),
    max_size=24,
    unique_by=lambda t: t[0],
)


@PROFILE
@given(
    sensor_series=st.lists(_trend_series, max_size=3),
    events=st.lists(
        st.builds(
            SimpleNamespace,
            action=st.sampled_from(["start", "schedule_updated", "stop"]),
            duration_minutes=_maybe(st.integers(0, 10)),
        ),
        max_size=30,
    ),
    has_irrigator=st.booleans(),
)
def test_analyze_historical_trends_labels_are_consistent(
    *,
    sensor_series: list[list[tuple[int, float | None, float | None]]],
    events: list[SimpleNamespace],
    has_irrigator: bool,
) -> None:
    """Trend labels always agree with the deltas and cadence flags they are derived from."""
    readings = {
        sid: [Row(timestamp=ts, soil_moisture=soil, temperature=temp) for ts, soil, temp in s]
        for sid, s in enumerate(sensor_series, start=1)
    }

    # Judged at the end of the generated 48 h timeline, so recent series are current and older ones stale.
    repo = _as_repo(FakeRepo(readings=readings, events=events, irrigator=has_irrigator))
    trends = analyze_historical_trends(repo, 1, now=48 * 3600)

    assert trends.soil_moisture_trend in (None, "declining", "rising", "stable")
    assert trends.temperature_trend in (None, "rising", "falling", "stable")
    delta = trends.soil_moisture_delta
    if trends.soil_moisture_trend is None:
        assert delta == 0.0
    else:
        expected = (
            "declining"
            if delta < -TREND_MOISTURE_THRESHOLD
            else "rising"
            if delta > TREND_MOISTURE_THRESHOLD
            else "stable"
        )
        assert trends.soil_moisture_trend == expected
    assert not (trends.irrigation_frequency_low and trends.irrigation_frequency_high)
    starts = [e for e in events if e.action == "start" and e.duration_minutes]
    if not has_irrigator or not starts:
        assert not trends.irrigation_frequency_low
        assert not trends.irrigation_frequency_high
    else:
        assert trends.irrigation_frequency_high == (len(starts) / 7 > ORACLE_HIGH_STARTS_PER_DAY)


# ── fallback / plant_needs ───────────────────────────────────────────────────

# No repository on purpose: with a temperature the fallback never reads the config.
_NO_REPO = cast("IrrigationRepository", None)


@PROFILE
@given(st.floats(-40, 60, allow_nan=False), st.sampled_from(["low", "medium", "high", "unknown"]))
def test_temperature_fallback_always_irrigates_within_interval_bounds(temp: float, needs: str) -> None:
    """The temperature fallback always irrigates for the default duration within the interval bounds."""
    decision = temperature_based_decision(_NO_REPO, 1, 0, temp=temp, water_needs=needs, config=None)

    assert decision.action is Action.IRRIGATE
    assert decision.duration_minutes == DEFAULT_DURATION_MINUTES
    assert MIN_INTERVAL_HOURS <= decision.interval_hours <= MAX_INTERVAL_HOURS
    assert [r.code for r in decision.reasons] == [TriggerCode.TEMP_FALLBACK]
    assert decision.confidence == ORACLE_FALLBACK_CONFIDENCE


@PROFILE
@given(st.floats(-40, 60, allow_nan=False))
def test_temperature_fallback_interval_is_monotone_in_temperature(temp: float) -> None:
    """Hotter never means a longer interval (for each water-needs level)."""
    for needs in ("low", "medium", "high"):
        cooler = temperature_based_decision(_NO_REPO, 1, 0, temp=temp, water_needs=needs, config=None)
        hotter = temperature_based_decision(_NO_REPO, 1, 0, temp=temp + 1.0, water_needs=needs, config=None)
        assert hotter.interval_hours <= cooler.interval_hours


def test_temperature_fallback_without_temp_or_config_is_no_data(tmp_db: IrrigationRepository) -> None:
    """No temperature, no cluster row and no global schedule (built-in defaults only) → NO_DATA.

    The fallback consults the effective config since B-24 (a global schedule
    counts), so it needs a repository rather than ``None``.
    """
    cid = tmp_db.add_cluster("No schedule")
    decision = temperature_based_decision(tmp_db, cid, 0, temp=None, water_needs="medium", config=None)

    assert (decision.action, decision.confidence, [r.code for r in decision.reasons]) == (
        Action.SKIP,
        0.2,
        [TriggerCode.NO_DATA],
    )


@pytest.mark.parametrize(
    ("text", "expected"),
    [("45-65", (45.0, 65.0)), ("30-50", (30.0, 50.0)), ("", (45.0, 65.0)), ("abc", (45.0, 65.0)), ("70", (45.0, 65.0))],
)
def test_parse_moisture_target_examples(text: str, expected: tuple[float, float]) -> None:
    """Documented target formats parse to the expected band."""
    assert parse_moisture_target(text) == expected


def test_parse_moisture_target_normalises_inverted_and_rejects_out_of_range() -> None:
    """An inverted band is swapped; a bound outside 0-100 %, NaN or inf → the default band."""
    assert parse_moisture_target("65-45") == (45.0, 65.0)
    assert parse_moisture_target("-5-10") == (45.0, 65.0)
    assert parse_moisture_target("40-120") == (45.0, 65.0)
    assert parse_moisture_target("nan-50") == (45.0, 65.0)
    assert parse_moisture_target("0-100") == (0.0, 100.0)
    assert parse_moisture_target("40-60-80") == (40.0, 60.0)


@PROFILE
@given(st.text(max_size=12))
def test_parse_moisture_target_is_always_an_ordered_physical_band(text: str) -> None:
    """Any text parses, without raising, to a float band ordered and within 0-100 %."""
    low, high = parse_moisture_target(text)

    assert isinstance(low, float)
    assert isinstance(high, float)
    assert 0.0 <= low <= high <= MOISTURE_PERCENT_MAX


_care = st.lists(
    st.fixed_dictionaries(
        {},
        optional={
            "water_needs": st.sampled_from(["low", "medium", "high", "extreme"]),
            "ideal_temp_min_c": st.integers(0, 30),
            "ideal_temp_max_c": st.integers(0, 45),
            "ideal_humidity_min": st.integers(0, 100),
            "ideal_humidity_max": st.integers(0, 100),
        },
    ),
    max_size=4,
)


@PROFILE
@given(_care)
def test_plant_needs_aggregates(care: list[dict[str, Any]]) -> None:
    """Aggregated water needs are a known level and the temperature range spans every plant."""
    assert analyze_water_needs(care) in ("low", "medium", "high")
    temp_range = get_ideal_temp_range(care)
    mins = [d["ideal_temp_min_c"] for d in care if d.get("ideal_temp_min_c") is not None]
    maxs = [d["ideal_temp_max_c"] for d in care if d.get("ideal_temp_max_c") is not None]
    assert temp_range == ((min(mins), max(maxs)) if mins and maxs else None)
    hum = get_ideal_humidity_range(care)
    assert hum is None or hum[0] == min(
        d["ideal_humidity_min"] for d in care if d.get("ideal_humidity_min") is not None
    )


def test_plant_needs_zero_is_a_real_bound() -> None:
    """B-18: a 0 °C / 0 % bound counts (``is not None``); only a missing or None bound is absent."""
    assert get_ideal_temp_range([{"ideal_temp_min_c": 0, "ideal_temp_max_c": 20}]) == (0, 20)
    assert get_ideal_humidity_range([{"ideal_humidity_min": 0, "ideal_humidity_max": 50}]) == (0, 50)
    assert get_ideal_temp_range([{"ideal_temp_min_c": None, "ideal_temp_max_c": 20}]) is None


def test_analyze_water_needs_unknown_level_counts_as_medium() -> None:
    """Unknown water-need levels (and no plants) count as medium."""
    assert analyze_water_needs([{"water_needs": "extreme"}, {"water_needs": "high"}]) == "medium"
    assert analyze_water_needs([]) == "medium"


def _plain_hampel_mask(values: list[float], radius: int = 3, n_sigma: float = 3.0) -> list[bool]:
    """The textbook centered Hampel test, without the newest-end step confirmation."""
    mask: list[bool] = []
    for i, v in enumerate(values):
        window = values[max(0, i - radius) : i + radius + 1]
        median = statistics.median(window)
        mad = statistics.median([abs(x - median) for x in window])
        mask.append(abs(v - median) > n_sigma * max(CLEANING_MAD_SCALE * mad, CLEANING_MAD_FLOOR))
    return mask


@st.composite
def _noisy_series_with_shift_and_glitches(draw: st.DrawFn) -> tuple[list[float], list[tuple[int, float]]]:
    """A sensor-like series: a level with small noise, maybe one level change, up to two glitches."""
    base = draw(st.floats(10, 90))
    noise = draw(st.lists(st.floats(-1.5, 1.5), min_size=5, max_size=12))
    values = [round(base + x, 1) for x in noise]
    shift_at = draw(st.integers(1, len(values)))
    delta = draw(st.floats(-40, 40))
    values = values[:shift_at] + [round(v + delta, 1) for v in values[shift_at:]]
    # Glitches land anywhere, but often right at the level change (the hard case).
    near = st.integers(max(0, shift_at - 2), len(values) - 1)
    where = st.one_of(near, st.integers(0, len(values) - 1))
    return values, draw(st.lists(st.tuples(where, st.sampled_from([0.0, 3.0, 15.0, 99.0])), max_size=2))


@settings(PROFILE, max_examples=500)
@given(_noisy_series_with_shift_and_glitches())
def test_step_confirmation_only_spares_points_their_followers_back(
    series_and_glitches: tuple[list[float], list[tuple[int, float]]],
) -> None:
    """Every point kept beyond plain Hampel has followers nearer to it than to its window median.

    So the cleaned minimum can only drop below plain Hampel's for a genuine,
    confirmed level change — never for a glitch sitting beside one.
    """
    values, glitches = series_and_glitches
    for index, value in glitches:
        if index < len(values):
            values[index] = value
    plain = _plain_hampel_mask(values)
    for i, (was_flagged, flagged) in enumerate(zip(plain, _hampel_outlier_mask(values, 3, 3.0), strict=True)):
        if was_flagged and not flagged:
            median = statistics.median(values[max(0, i - 3) : i + 4])
            followers = values[i + 1 :]
            assert followers
            assert all(abs(f - values[i]) < abs(f - median) for f in followers)
