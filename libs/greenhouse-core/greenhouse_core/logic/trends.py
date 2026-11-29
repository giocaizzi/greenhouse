"""Historical trend analysis for irrigation decisions."""

from __future__ import annotations

import statistics
import time
from typing import TYPE_CHECKING, cast

from greenhouse_core.constants import (
    CADENCE_HIGH_EVENTS_PER_DAY,
    CADENCE_LOW_AVG_MINUTES,
    CADENCE_LOW_EVENTS_PER_DAY,
    CADENCE_WINDOW_DAYS,
    SENSOR_READING_STALE_SECONDS,
    TREND_LOOKBACK_HOURS,
    TREND_MIN_READINGS,
    TREND_MOISTURE_THRESHOLD,
    TREND_TEMP_THRESHOLD,
)
from greenhouse_core.logic.cleaning import clean_readings
from greenhouse_core.logic.decision import Trends
from greenhouse_core.models import EVENT_ACTION_START

if TYPE_CHECKING:
    from collections.abc import Sequence

    from greenhouse_core.logic.cleaning import CleanedReading
    from greenhouse_core.models import IrrigationEvent, Sensor
    from greenhouse_core.repository import IrrigationRepository


def _clean_series(db: IrrigationRepository, sensors: Sequence[Sensor], *, hours: int) -> list[list[CleanedReading]]:
    """Each sensor's own cleaned series.

    The Hampel filter is only valid within one sensor's own timeline, not across sensors.
    """
    return [clean_readings(db.get_judged_readings(sensor.id, hours=hours)) for sensor in sensors]


def _halves(readings: list[CleanedReading]) -> tuple[list[CleanedReading], list[CleanedReading]]:
    """The older and newer halves of a series, by count."""
    ordered = sorted(readings, key=lambda r: r.timestamp)
    mid = len(ordered) // 2
    return ordered[:mid], ordered[mid:]


def _moisture_trend(first: Sequence[CleanedReading], second: Sequence[CleanedReading]) -> tuple[float, str] | None:
    """Delta and label of the soil-moisture means between the two halves, or None without data."""
    # `is not None`, not truthiness: a genuine 0.0% reading (bone-dry or
    # disconnected probe) must count, not be silently dropped.
    moisture_first = [r.soil_moisture for r in first if r.soil_moisture is not None]
    moisture_second = [r.soil_moisture for r in second if r.soil_moisture is not None]
    if not moisture_first or not moisture_second:
        return None
    delta = statistics.mean(moisture_second) - statistics.mean(moisture_first)
    if delta < -TREND_MOISTURE_THRESHOLD:
        return delta, "declining"
    if delta > TREND_MOISTURE_THRESHOLD:
        return delta, "rising"
    return delta, "stable"


def _temperature_trend(first: Sequence[CleanedReading], second: Sequence[CleanedReading]) -> str | None:
    """Label of the temperature means between the two halves, or None without data."""
    # `is not None`, not truthiness: a genuine 0 °C reading (frost) must count.
    temp_first = [r.temperature for r in first if r.temperature is not None]
    temp_second = [r.temperature for r in second if r.temperature is not None]
    if not temp_first or not temp_second:
        return None
    delta_temp = statistics.mean(temp_second) - statistics.mean(temp_first)
    if delta_temp > TREND_TEMP_THRESHOLD:
        return "rising"
    if delta_temp < -TREND_TEMP_THRESHOLD:
        return "falling"
    return "stable"


def _is_current(readings: Sequence[CleanedReading], fresh_since: int) -> bool:
    """Whether the sensor's newest soil reading is current (not older than SENSOR_READING_STALE_SECONDS)."""
    newest = max((r.timestamp for r in readings if r.soil_moisture is not None), default=None)
    return newest is not None and newest >= fresh_since


def _apply_reading_trends(trends: Trends, series: list[list[CleanedReading]], fresh_since: int) -> None:
    """Judge the soil trend per sensor (the fastest-drying one drives); keep the temperature trend pooled.

    Pooling soil across sensors would read a wet probe going silent (or a moved
    one) as a decline of the cluster, and a steep one feeds critical stress. A soil
    trend needs TREND_MIN_READINGS of the sensor's own readings and a current newest
    soil reading: a stale sensor neither drives nor vetoes (invariant 2), like in
    the snapshot. The temperature trend stays pooled over every sensor's readings
    (air temperature is cluster-wide), including sensors under TREND_MIN_READINGS.
    """
    moisture = [
        delta_label
        for readings in series
        if len(readings) >= TREND_MIN_READINGS
        and _is_current(readings, fresh_since)
        and (delta_label := _moisture_trend(*_halves(readings))) is not None
    ]
    if moisture:
        trends.soil_moisture_delta, trends.soil_moisture_trend = min(moisture, key=lambda m: m[0])
    pooled = [r for readings in series for r in readings]
    if len(pooled) < TREND_MIN_READINGS:
        return
    temperature = _temperature_trend(*_halves(pooled))
    if temperature is not None:
        trends.temperature_trend = temperature


def _apply_cadence_flags(trends: Trends, events: Sequence[IrrigationEvent]) -> None:
    """Flag a too-sparse or too-frequent irrigation cadence over the window."""
    # Only real actuation (`start`) counts as irrigation. `schedule_updated`
    # is a config change, not water, so it must not inflate the cadence.
    irrigation_events = [e for e in events if e.action == EVENT_ACTION_START and e.duration_minutes]
    total_events = len(irrigation_events)
    if total_events <= 0:
        return
    total_duration = sum(cast("int", e.duration_minutes) for e in irrigation_events)
    avg_per_day = total_events / CADENCE_WINDOW_DAYS
    avg_duration = total_duration / total_events
    if avg_per_day < CADENCE_LOW_EVENTS_PER_DAY and avg_duration < CADENCE_LOW_AVG_MINUTES:
        trends.irrigation_frequency_low = True
    elif avg_per_day > CADENCE_HIGH_EVENTS_PER_DAY:
        trends.irrigation_frequency_high = True


def analyze_historical_trends(db: IrrigationRepository, cluster_id: int, *, now: int | None = None) -> Trends:
    """Detect 48h moisture/temperature trends and 7d irrigation cadence.

    ``now`` (default: the wall clock) dates each sensor's newest soil reading; a
    sensor whose newest one is older than SENSOR_READING_STALE_SECONDS sets no soil trend.
    """
    trends = Trends()
    now_ts = now if now is not None else int(time.time())

    sensors = db.get_sensors_in_cluster(cluster_id)
    series = _clean_series(db, sensors, hours=TREND_LOOKBACK_HOURS)
    _apply_reading_trends(trends, series, now_ts - SENSOR_READING_STALE_SECONDS)

    irrigator = db.get_irrigator_for_cluster(cluster_id)
    if irrigator is not None:
        events = db.get_recent_events(irrigator.id, hours=CADENCE_WINDOW_DAYS * 24)
        _apply_cadence_flags(trends, events)

    return trends
