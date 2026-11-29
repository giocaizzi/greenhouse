"""Test suite for irrigation system - Smart logic."""

import time
from datetime import datetime
from typing import TypedDict, Unpack, cast
from zoneinfo import ZoneInfo

import pytest
import time_machine

from fake_data import FAKE_CLUSTER_NAME, FAKE_PLANT_SPECIES, FAKE_SENSOR_ID
from greenhouse_core.constants import MAX_DURATION_MINUTES, MAX_INTERVAL_HOURS, MIN_INTERVAL_HOURS
from greenhouse_core.logic import IrrigationLogic
from greenhouse_core.logic.decision import Action, IrrigationDecision, SensorSnapshot, Trends, TriggerCode
from greenhouse_core.logic.engine import _apply_humidity_adjustment, _apply_light_adjustment, _apply_trend_adjustment
from greenhouse_core.logic.timing import environment_for
from greenhouse_core.logic.trends import analyze_historical_trends
from greenhouse_core.models import EventAction, TriggeredBy
from greenhouse_core.plant_db import get_plant_database
from greenhouse_core.repository import IrrigationRepository

# Wed 2026-04-08 07:00 UTC — a fixed daytime instant outside any quiet-hours
# window. These tests configure no IrrigationWindow rows, so `_apply_window_rule`
# is a no-op (issue #83) and the soil / temp / light / trend rules under test
# fire regardless of the hour; the pin only keeps seasonal logic deterministic.
# Bounds the engine's decisions must respect in the scenarios below (hours / confidence).
COLD_FALLBACK_MIN_INTERVAL_H = 18
HOT_FALLBACK_MAX_INTERVAL_H = 8
MODERATE_FALLBACK_INTERVAL_H = (10, 14)  # exclusive bounds
HIGH_NEEDS_MAX_INTERVAL_H = 8
LOW_NEEDS_MIN_INTERVAL_H = 14
BASELINE_INTERVAL_H = 12  # the adjustment tests compare against the 12 h baseline
DRY_SOIL_MIN_CONFIDENCE = 0.8
PRESENT_ZERO_MIN_CONFIDENCE = 0.3
CONFIDENCE_SPLIT = 0.7  # sensor-backed decisions score above it; fallbacks and conflicts below
NO_DATA_MAX_CONFIDENCE = 0.3
EMERGENCY_MIN_CONFIDENCE = 0.9

_FROZEN_TS = int(datetime(2026, 4, 8, 7, 0, tzinfo=ZoneInfo("UTC")).timestamp())


def _decided(decision: IrrigationDecision | None) -> IrrigationDecision:
    """The decision for a cluster that exists (``decide_for_cluster`` returns None only for an unknown one)."""
    assert decision is not None
    return decision


class _IrrigationLogicCase:
    """Shared setup for the decision-logic tests: a frozen clock and one seeded cluster."""

    @pytest.fixture(autouse=True)
    def _freeze_clock(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Pin ``time.time`` so the engine's window gate is deterministic.

        Without this, tests that don't configure an IrrigationWindow row hit the
        default 06-10 preferred-hours fallback and skip with OUTSIDE_WINDOW
        whenever the wall clock is outside that range.
        """
        monkeypatch.setattr(time, "time", lambda: _FROZEN_TS)

    @pytest.fixture(autouse=True)
    def setup(self, tmp_db: IrrigationRepository) -> None:
        """Seed one cluster with a medium-needs plant and its ideal ranges for each test."""
        self.db = tmp_db
        self.logic = IrrigationLogic(self.db, get_plant_database())
        self.cluster_id = self.db.add_cluster(FAKE_CLUSTER_NAME)
        self.db.add_plant(
            cluster_id=self.cluster_id,
            species=FAKE_PLANT_SPECIES,
            water_needs="medium",
            ideal_temp_min=18.0,
            ideal_temp_max=27.0,
            ideal_humidity_min=60.0,
            ideal_humidity_max=80.0,
        )

    def _add_soil_sensor(self, moisture: float, device_id: str = FAKE_SENSOR_ID) -> int:
        """Helper: add a soil sensor with one reading."""
        sensor_id = self.db.add_sensor(
            cluster_id=self.cluster_id,
            tuya_device_id=device_id,
            name="Fake Soil Sensor",
            sensor_type="tuya.tr301z",
            config={},
        )
        self.db.add_sensor_reading(sensor_id=sensor_id, soil_moisture=moisture)
        return sensor_id

    def _add_full_sensor(
        self,
        moisture: float,
        temperature: float | None = 22.0,
        env_humidity: float | None = None,
        light: int | None = None,
        device_id: str = FAKE_SENSOR_ID,
    ) -> int:
        """Helper: add a sensor with full reading data."""
        sensor_id = self.db.add_sensor(
            cluster_id=self.cluster_id,
            tuya_device_id=device_id,
            name="Full Sensor",
            sensor_type="tuya.tr301z",
            config={},
        )
        self.db.add_sensor_reading(
            sensor_id=sensor_id,
            soil_moisture=moisture,
            temperature=temperature,
            env_humidity=env_humidity,
            light=light,
        )
        return sensor_id


class TestIrrigationLogic(_IrrigationLogicCase):
    """Test smart irrigation decision logic."""

    def test_temperature_fallback_cold(self) -> None:
        """Cold temperature suggests longer interval."""
        decision = self.logic.decide_for_cluster(self.cluster_id, current_temp=15.0)

        assert decision is not None
        assert decision.action.value == "irrigate"
        assert decision.interval_hours > COLD_FALLBACK_MIN_INTERVAL_H
        assert "temperature-based" in decision.reason_text

    def test_temperature_fallback_hot(self) -> None:
        """Hot temperature suggests shorter interval."""
        decision = self.logic.decide_for_cluster(self.cluster_id, current_temp=30.0)

        assert decision is not None
        assert decision.action.value == "irrigate"
        assert decision.interval_hours < HOT_FALLBACK_MAX_INTERVAL_H
        assert "temperature-based" in decision.reason_text

    def test_temperature_fallback_moderate(self) -> None:
        """Moderate temperature suggests medium interval, at lower confidence than a sensor-based decision."""
        decision = self.logic.decide_for_cluster(self.cluster_id, current_temp=22.0)

        assert decision is not None
        assert decision.action.value == "irrigate"
        assert decision.interval_hours > MODERATE_FALLBACK_INTERVAL_H[0]
        assert decision.interval_hours < MODERATE_FALLBACK_INTERVAL_H[1]
        assert decision.confidence < CONFIDENCE_SPLIT

    def test_soil_moisture_dry(self) -> None:
        """Dry soil triggers irrigation."""
        self._add_soil_sensor(moisture=25.0)
        decision = self.logic.decide_for_cluster(self.cluster_id)
        assert decision is not None

        assert decision.action.value == "irrigate"
        assert decision.confidence > DRY_SOIL_MIN_CONFIDENCE
        reason_lower = decision.reason_text.lower()
        assert "soil" in reason_lower or "stress" in reason_lower

    def test_zero_soil_moisture_is_treated_as_present(self) -> None:
        """A 0.0% reading (bone-dry / disconnected probe) must irrigate, not be dropped.

        Truthiness would treat 0.0 as "no reading" and fall through to the
        no-data path; `is not None` keeps it as a real, very-dry value.
        """
        self._add_soil_sensor(moisture=0.0)
        decision = self.logic.decide_for_cluster(self.cluster_id)
        assert decision is not None

        assert decision.action.value == "irrigate"
        # NO_DATA fallback would report ~0.2 confidence; a real reading is higher.
        assert decision.confidence > PRESENT_ZERO_MIN_CONFIDENCE

    def test_confidence_with_sensors(self) -> None:
        """Sensor-based decision has higher confidence."""
        self._add_soil_sensor(moisture=30.0)
        decision = self.logic.decide_for_cluster(self.cluster_id)
        assert decision is not None
        assert decision.confidence > CONFIDENCE_SPLIT

    def test_no_plants_returns_skip(self) -> None:
        """Cluster with no plants returns skip action."""
        empty_cluster = self.db.add_cluster("Empty Cluster")
        decision = self.logic.decide_for_cluster(empty_cluster)
        assert decision is not None
        assert decision.action.value == "skip"
        assert "no plants" in decision.reason_text.lower()

    def test_nonexistent_cluster(self) -> None:
        """Nonexistent cluster returns None."""
        decision = self.logic.decide_for_cluster(99999)
        assert decision is None

    def test_multi_sensor_driest_triggers(self) -> None:
        """With multiple sensors, driest plant triggers irrigation."""
        cluster_id = self.db.add_cluster("Multi Sensor Cluster")
        self.db.add_plant(
            cluster_id=cluster_id,
            species=FAKE_PLANT_SPECIES,
            water_needs="medium",
        )

        s_a = self.db.add_sensor(
            cluster_id=cluster_id,
            tuya_device_id="fake_sensor_a",
            name="Dry Sensor",
            sensor_type="tuya.tr301z",
            config={},
        )
        # 32 %: dry enough for SENSOR_VERY_DRY, above SOIL_MOISTURE_CRITICAL so the
        # critical-stress rule (which also keys on the driest plant) stays out of it.
        self.db.add_sensor_reading(sensor_id=s_a, soil_moisture=32.0)

        s_b = self.db.add_sensor(
            cluster_id=cluster_id,
            tuya_device_id="fake_sensor_b",
            name="OK Sensor",
            sensor_type="tuya.tr301z",
            config={},
        )
        self.db.add_sensor_reading(sensor_id=s_b, soil_moisture=50.0)

        decision = self.logic.decide_for_cluster(cluster_id)
        assert decision is not None
        assert decision.action.value == "irrigate"
        assert "driest" in decision.reason_text.lower()

    def test_multi_sensor_conflict_short_burst(self) -> None:
        """Conflicting sensors (one dry, one wet) trigger short burst."""
        cluster_id = self.db.add_cluster("Conflict Cluster")
        self.db.add_plant(
            cluster_id=cluster_id,
            species=FAKE_PLANT_SPECIES,
            water_needs="medium",
        )

        s_a = self.db.add_sensor(
            cluster_id=cluster_id,
            tuya_device_id="fake_sensor_dry",
            name="Dry Plant",
            sensor_type="tuya.tr301z",
            config={},
        )
        # 35 %: below the band but above SOIL_MOISTURE_CRITICAL — a critically dry
        # driest plant would be a WATER_STRESS irrigation, not a conflict burst.
        self.db.add_sensor_reading(sensor_id=s_a, soil_moisture=35.0)

        s_b = self.db.add_sensor(
            cluster_id=cluster_id,
            tuya_device_id="fake_sensor_wet",
            name="Wet Plant",
            sensor_type="tuya.tr301z",
            config={},
        )
        # Monstera target is 45-60; with CONFLICT_WET_MARGIN=5 the wet band is
        # >55, so 60 is a genuinely wet sensor against a dry 15 → true conflict.
        self.db.add_sensor_reading(sensor_id=s_b, soil_moisture=60.0)

        decision = self.logic.decide_for_cluster(cluster_id)
        assert decision is not None
        assert decision.action.value == "irrigate"
        assert decision.duration_minutes == 1  # Short burst
        assert "conflict" in decision.reason_text.lower()
        assert decision.confidence < CONFIDENCE_SPLIT

    def test_healthy_spread_is_not_flagged_as_conflict(self) -> None:
        """A normal spread within the band must NOT be a conflict (driest drives it).

        Unknown species + no category → default 45-65 target. Driest 44 (just
        below min) with wettest 56 used to trip the old wet band (target_max-10
        = 55 → 56>55), forcing a spurious short-burst. With the re-derived band
        (target_max-5 = 60 → 56<60) it is treated as ordinarily dry instead.
        """
        cluster_id = self.db.add_cluster("Healthy Spread Cluster")
        self.db.add_plant(
            cluster_id=cluster_id,
            species="Whateverium fake",
            category=None,
            water_needs="medium",
        )

        s_dry = self.db.add_sensor(
            cluster_id=cluster_id,
            tuya_device_id="fake_sensor_h_dry",
            name="Driest",
            sensor_type="tuya.tr301z",
            config={},
        )
        self.db.add_sensor_reading(sensor_id=s_dry, soil_moisture=44.0)

        s_wet = self.db.add_sensor(
            cluster_id=cluster_id,
            tuya_device_id="fake_sensor_h_wet",
            name="Wettest",
            sensor_type="tuya.tr301z",
            config={},
        )
        self.db.add_sensor_reading(sensor_id=s_wet, soil_moisture=56.0)

        decision = self.logic.decide_for_cluster(cluster_id)
        assert decision is not None

        codes = [r.code for r in decision.reasons]
        assert TriggerCode.CONFLICT not in codes
        assert decision.primary_code == TriggerCode.SENSOR_DRY

    def test_all_sensors_adequate_skips(self) -> None:
        """All sensors showing adequate moisture skips irrigation."""
        cluster_id = self.db.add_cluster("Adequate Cluster")
        self.db.add_plant(
            cluster_id=cluster_id,
            species=FAKE_PLANT_SPECIES,
            water_needs="medium",
        )

        for i, name in enumerate(["Sensor A", "Sensor B", "Sensor C"]):
            sid = self.db.add_sensor(
                cluster_id=cluster_id,
                tuya_device_id=f"fake_sensor_{i}",
                name=name,
                sensor_type="tuya.tr301z",
                config={},
            )
            self.db.add_sensor_reading(sensor_id=sid, soil_moisture=55.0 + i)

        decision = self.logic.decide_for_cluster(cluster_id)
        assert decision is not None
        assert decision.action.value == "skip"
        assert "adequate" in decision.reason_text.lower()

    def test_cooldown_blocks_irrigation(self) -> None:
        """Recent irrigation triggers cooldown — skips even if dry."""
        cluster_id = self.db.add_cluster("Cooldown Cluster")
        self.db.add_plant(cluster_id=cluster_id, species=FAKE_PLANT_SPECIES, water_needs="medium")
        irrigator_id = self.db.add_irrigator(
            cluster_id=cluster_id,
            tuya_device_id="fake_irr_cd",
            name="Irrigator",
            irrigator_type="rainpoint.ik10pw",
            config={},
        )
        # Irrigation happened 1 hour ago
        self.db.add_irrigation_event(
            irrigator_id=irrigator_id,
            action=EventAction.START,
            triggered_by=TriggeredBy.AUTO,
            duration_minutes=2,
            timestamp=int(time.time()) - 3600,
        )
        sensor_id = self.db.add_sensor(
            cluster_id=cluster_id,
            tuya_device_id="fake_sensor_cd",
            name="Dry Sensor",
            sensor_type="tuya.tr301z",
            config={},
        )
        self.db.add_sensor_reading(sensor_id=sensor_id, soil_moisture=20.0)

        logic = IrrigationLogic(self.db, get_plant_database())
        decision = logic.decide_for_cluster(cluster_id)
        assert decision is not None
        assert decision.action.value == "skip"
        assert "cooldown" in decision.reason_text.lower()

    def test_no_data_returns_low_confidence(self) -> None:
        """No sensors and no temp returns low confidence skip."""
        decision = self.logic.decide_for_cluster(self.cluster_id)
        assert decision is not None
        assert decision.action.value == "skip"
        assert decision.confidence <= NO_DATA_MAX_CONFIDENCE

    def test_config_fallback_manual_mode(self) -> None:
        """Config in manual mode returns skip with low confidence."""
        self.db.set_irrigation_config(
            cluster_id=self.cluster_id,
            mode="manual",
            duration_minutes=3,
            interval_hours=8,
        )
        # No sensors, no temp → should use config fallback
        decision = self.logic.decide_for_cluster(self.cluster_id)
        assert decision is not None
        assert decision.action.value == "skip"
        assert decision.confidence == pytest.approx(0.3)

    def test_soil_too_wet_skips(self) -> None:
        """Soil moisture above target max skips irrigation."""
        self._add_soil_sensor(moisture=75.0)
        decision = self.logic.decide_for_cluster(self.cluster_id)
        assert decision is not None

        assert decision.action.value == "skip"
        assert "wet" in decision.reason_text.lower()


class TestIrrigationLogicAdjustments(_IrrigationLogicCase):
    """Interval and duration adjustments: water needs, air humidity, light, stress and moisture trends."""

    def test_high_water_needs_adjustment(self) -> None:
        """High water needs plants get more frequent irrigation."""
        cluster_id = self.db.add_cluster("High Water Cluster")
        self.db.add_plant(
            cluster_id=cluster_id,
            species="Nephrolepis exaltata",
            category="fern",
            water_needs="high",
        )
        decision = self.logic.decide_for_cluster(cluster_id, current_temp=22.0)
        assert decision is not None
        assert decision.interval_hours <= HIGH_NEEDS_MAX_INTERVAL_H

    def test_water_needs_emits_reason_in_sensor_path(self) -> None:
        """High water needs nudges dosage AND records an auditable WATER_NEEDS_HIGH reason."""
        cluster_id = self.db.add_cluster("High Water Sensor Cluster")
        self.db.add_plant(
            cluster_id=cluster_id,
            species="Nephrolepis exaltata",
            category="fern",
            water_needs="high",
        )
        # Adequate moisture so the pipeline runs every adjustment rule rather
        # than terminating early on a dry/stress override.
        sensor_id = self.db.add_sensor(
            cluster_id=cluster_id,
            tuya_device_id="fake_sensor_wn",
            name="Soil",
            sensor_type="tuya.tr301z",
            config={},
        )
        self.db.add_sensor_reading(sensor_id=sensor_id, soil_moisture=55.0)

        decision = self.logic.decide_for_cluster(cluster_id)
        assert decision is not None

        codes = [r.code for r in decision.reasons]
        assert TriggerCode.WATER_NEEDS_HIGH in codes

    def test_low_water_needs_adjustment(self) -> None:
        """Low water needs plants get less frequent irrigation."""
        cluster_id = self.db.add_cluster("Succulent Cluster")
        self.db.add_plant(
            cluster_id=cluster_id,
            species="Echeveria elegans",
            category="succulent",
            water_needs="low",
        )
        decision = self.logic.decide_for_cluster(cluster_id, current_temp=22.0)
        assert decision is not None
        assert decision.interval_hours > LOW_NEEDS_MIN_INTERVAL_H

    # ── Humidity-based decision tests ───────────────────────────────────────

    def test_very_dry_air_increases_frequency(self) -> None:
        """Very dry air (far below ideal) reduces interval."""
        # Plant ideal_humidity_min=60, so 30% is far below → very dry air
        self._add_full_sensor(moisture=50.0, env_humidity=30.0)
        decision = self.logic.decide_for_cluster(self.cluster_id)

        assert decision is not None
        assert "dry air" in decision.reason_text.lower()
        # Should reduce interval by 3 hours from the default
        assert decision.interval_hours < BASELINE_INTERVAL_H

    def test_humid_air_increases_interval(self) -> None:
        """High ambient humidity increases interval (less transpiration)."""
        # Plant ideal_humidity_max=80, so 95% is far above → high humidity
        self._add_full_sensor(moisture=50.0, env_humidity=95.0)
        decision = self.logic.decide_for_cluster(self.cluster_id)

        assert decision is not None
        assert "humidity" in decision.reason_text.lower()
        assert decision.interval_hours > BASELINE_INTERVAL_H

    def test_moderately_dry_air_adjustment(self) -> None:
        """Slightly dry air has smaller frequency adjustment."""
        # Plant ideal_humidity_min=60, so 50% is just below (60-5=55 threshold)
        self._add_full_sensor(moisture=50.0, env_humidity=50.0)
        decision = self.logic.decide_for_cluster(self.cluster_id)

        assert decision is not None
        assert "dry air" in decision.reason_text.lower()

    # ── Light-based decision tests ──────────────────────────────────────────

    def test_very_bright_light_increases_frequency(self) -> None:
        """Very bright light reduces interval and increases duration."""
        # LIGHT_VERY_BRIGHT=1500, seasonal factor ~0.85 in April → ~1275
        self._add_full_sensor(moisture=50.0, light=2000)
        decision = self.logic.decide_for_cluster(self.cluster_id)

        assert decision is not None
        assert "bright" in decision.reason_text.lower()
        assert decision.interval_hours < BASELINE_INTERVAL_H

    def test_very_dark_light_decreases_frequency(self) -> None:
        """Very dark conditions increase interval."""
        # LIGHT_VERY_DARK=50 * seasonal ~0.85 = ~42. Use 20 (above night filter of 15)
        self._add_full_sensor(moisture=50.0, light=20)
        decision = self.logic.decide_for_cluster(self.cluster_id)

        assert decision is not None
        assert "light" in decision.reason_text.lower()
        assert decision.interval_hours > BASELINE_INTERVAL_H

    # ── Stress detection tests ──────────────────────────────────────────────

    def test_water_warning_highest_priority(self) -> None:
        """Sensor water_warning triggers irrigation with highest confidence."""
        sensor_id = self.db.add_sensor(
            cluster_id=self.cluster_id,
            tuya_device_id=FAKE_SENSOR_ID,
            name="Warning Sensor",
            sensor_type="tuya.tr301z",
            config={},
        )
        self.db.add_sensor_reading(
            sensor_id=sensor_id,
            soil_moisture=50.0,
            water_warning=True,
        )
        decision = self.logic.decide_for_cluster(self.cluster_id)
        assert decision is not None

        assert decision.action.value == "irrigate"
        assert decision.confidence >= EMERGENCY_MIN_CONFIDENCE
        assert "sensor alert" in decision.reason_text.lower()

    def test_critical_moisture_triggers_stress(self) -> None:
        """Soil moisture below critical (30%) triggers water stress."""
        self._add_soil_sensor(moisture=20.0)
        decision = self.logic.decide_for_cluster(self.cluster_id)
        assert decision is not None

        assert decision.action.value == "irrigate"
        assert decision.confidence >= EMERGENCY_MIN_CONFIDENCE
        stress = decision.stress_indicators.model_dump(exclude_none=True)
        assert "water_stress" in stress

    def test_over_watering_detected(self) -> None:
        """Saturated soil + high irrigation frequency triggers over-watering skip."""
        cluster_id = self.db.add_cluster("Overwater Cluster")
        self.db.add_plant(cluster_id=cluster_id, species=FAKE_PLANT_SPECIES, water_needs="medium")
        irrigator_id = self.db.add_irrigator(
            cluster_id=cluster_id,
            tuya_device_id="fake_irr_ow",
            name="Irrigator",
            irrigator_type="rainpoint.ik10pw",
            config={},
        )
        sensor_id = self.db.add_sensor(
            cluster_id=cluster_id,
            tuya_device_id="fake_sensor_ow",
            name="Wet Sensor",
            sensor_type="tuya.tr301z",
            config={},
        )
        now = int(time.time())
        # Saturated soil readings
        self.db.add_sensor_reading(sensor_id=sensor_id, soil_moisture=75.0, timestamp=now)
        # High irrigation frequency: >3 per day over last 7 days (events WITHIN 7 days)
        for i in range(25):
            self.db.add_irrigation_event(
                irrigator_id=irrigator_id,
                action=EventAction.START,
                triggered_by=TriggeredBy.AUTO,
                duration_minutes=2,
                timestamp=now - (7 * 86400) + i * 3600,  # Within last 7 days, outside cooldown
            )

        logic = IrrigationLogic(self.db, get_plant_database())
        decision = logic.decide_for_cluster(cluster_id)
        assert decision is not None

        assert decision.action.value == "skip"
        stress = decision.stress_indicators.model_dump(exclude_none=True)
        assert "over_watering" in stress or "over-watering" in decision.reason_text.lower()

    def test_heat_stress_above_ideal(self) -> None:
        """Temp far above ideal + rising trend triggers heat stress."""
        cluster_id = self.db.add_cluster("Heat Cluster")
        self.db.add_plant(
            cluster_id=cluster_id,
            species=FAKE_PLANT_SPECIES,
            water_needs="medium",
            ideal_temp_min=18.0,
            ideal_temp_max=27.0,
        )
        sensor_id = self.db.add_sensor(
            cluster_id=cluster_id,
            tuya_device_id="fake_sensor_heat",
            name="Hot Sensor",
            sensor_type="tuya.tr301z",
            config={},
        )
        now = int(time.time())
        # Add readings showing high temp (well above ideal max of 27)
        self.db.add_sensor_reading(
            sensor_id=sensor_id,
            soil_moisture=50.0,
            temperature=35.0,
            timestamp=now,
        )

        logic = IrrigationLogic(self.db, get_plant_database())
        decision = logic.decide_for_cluster(cluster_id)

        assert decision is not None
        stress = decision.stress_indicators.model_dump(exclude_none=True)
        assert "heat_stress" in stress

    # ── Trend-based decision tests ──────────────────────────────────────────

    def test_declining_moisture_trend_reduces_interval(self) -> None:
        """Declining soil moisture trend reduces interval."""
        sensor_id = self.db.add_sensor(
            cluster_id=self.cluster_id,
            tuya_device_id=FAKE_SENSOR_ID,
            name="Trend Sensor",
            sensor_type="tuya.tr301z",
            config={},
        )
        now = int(time.time())
        # First half: higher moisture, second half: lower moisture (decline > 5%).
        # The driest reading stays at the band minimum, above SOIL_MOISTURE_LOW, so
        # the steep-decline stress override does not end the pipeline early.
        for i in range(8):
            moisture = 66.0 - (i * 3)  # 66, 63, 60, 57, 54, 51, 48, 45
            self.db.add_sensor_reading(
                sensor_id=sensor_id,
                soil_moisture=moisture,
                temperature=22.0,
                timestamp=now - (7 - i) * 3600,
            )

        decision = self.logic.decide_for_cluster(self.cluster_id)
        assert decision is not None
        assert "declining" in decision.reason_text.lower()

    def test_rising_moisture_trend_increases_interval(self) -> None:
        """Rising soil moisture trend increases interval."""
        sensor_id = self.db.add_sensor(
            cluster_id=self.cluster_id,
            tuya_device_id=FAKE_SENSOR_ID,
            name="Rising Sensor",
            sensor_type="tuya.tr301z",
            config={},
        )
        now = int(time.time())
        # First half: lower moisture, second half: higher moisture (rise > 5%)
        for i in range(8):
            moisture = 40.0 + (i * 3)  # 40, 43, 46, 49, 52, 55, 58, 61
            self.db.add_sensor_reading(
                sensor_id=sensor_id,
                soil_moisture=moisture,
                temperature=22.0,
                timestamp=now - (7 - i) * 3600,
            )

        decision = self.logic.decide_for_cluster(self.cluster_id)
        assert decision is not None
        assert "rising" in decision.reason_text.lower()


class TestCooldownSemantics:
    """`start` is the single source of truth for "irrigation happened".

    A `schedule_updated` event is a config change, not water — it must neither
    suppress the no-sensor fallback (the engine already gates cooldown on
    `start` before fallback runs) nor inflate the frequency trend.
    """

    @pytest.fixture(autouse=True)
    def _freeze_clock(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(time, "time", lambda: _FROZEN_TS)

    @pytest.fixture(autouse=True)
    def setup(self, tmp_db: IrrigationRepository) -> None:
        """Seed a cluster with a plant and an irrigator to exercise the cooldown."""
        self.db = tmp_db
        self.logic = IrrigationLogic(self.db, get_plant_database())
        self.cluster_id = self.db.add_cluster("Cooldown Semantics")
        self.db.add_plant(cluster_id=self.cluster_id, species=FAKE_PLANT_SPECIES, water_needs="medium")
        self.irrigator_id = self.db.add_irrigator(
            cluster_id=self.cluster_id,
            tuya_device_id="fake_irr_sem",
            name="Irrigator",
            irrigator_type="rainpoint.ik10pw",
            config={},
        )

    def test_schedule_updated_does_not_suppress_fallback(self) -> None:
        """A recent `schedule_updated` must not block the temperature fallback.

        With no sensors and a hot temp, the fallback irrigates. Previously the
        fallback re-implemented a cooldown that also counted `schedule_updated`,
        so a config change wrongly produced a COOLDOWN skip.
        """
        self.db.add_irrigation_event(
            irrigator_id=self.irrigator_id,
            action=cast("EventAction", "schedule_updated"),  # a legacy action outside the enum, on purpose
            triggered_by=TriggeredBy.AUTO,
            duration_minutes=3,
            timestamp=_FROZEN_TS - 3600,
        )

        decision = self.logic.decide_for_cluster(self.cluster_id, current_temp=30.0)
        assert decision is not None

        assert decision.action.value == "irrigate"
        codes = [r.code for r in decision.reasons]
        assert TriggerCode.COOLDOWN not in codes

    def test_schedule_updated_does_not_inflate_frequency_trend(self) -> None:
        """Many `schedule_updated` events must not flag a high-frequency cadence."""
        # 28 config changes over the 7-day window — would be avg 4/day if counted.
        for i in range(28):
            self.db.add_irrigation_event(
                irrigator_id=self.irrigator_id,
                action=cast("EventAction", "schedule_updated"),  # a legacy action outside the enum, on purpose
                triggered_by=TriggeredBy.AUTO,
                duration_minutes=3,
                timestamp=_FROZEN_TS - (i * 3600),
            )

        trends = analyze_historical_trends(self.db, self.cluster_id)

        assert trends.irrigation_frequency_high is False
        assert trends.irrigation_frequency_low is False


class _StubWeatherClient:
    """Minimal weather client stub for engine tests."""

    def __init__(self, precipitation_mm: float = 0.0, current: dict[str, object] | None = None) -> None:
        self._precip = precipitation_mm
        self._current = current or {}

    def get_forecast(self, hours: int = 6) -> dict[str, float]:
        del hours  # signature mirrors the real one; unused by this fake
        return {"precipitation_mm": self._precip, "max_temp": 20.0, "min_temp": 10.0, "avg_humidity": 70.0}

    def get_current(self) -> dict[str, object]:
        return self._current


class TestWeatherSkipRule:
    """Tests for the weather-skip rule in the irrigation engine."""

    @pytest.fixture(autouse=True)
    def setup(self, tmp_db: IrrigationRepository) -> None:
        """Bind the test database and the plant database for each test."""
        self.db = tmp_db
        self.plant_db = get_plant_database()

    def _make_outdoor_cluster_with_sensor(self, moisture: float = 30.0) -> tuple[int, int]:
        cluster_id = self.db.add_cluster("Outdoor Cluster", environment="outdoor")
        self.db.add_plant(cluster_id=cluster_id, species=FAKE_PLANT_SPECIES, water_needs="medium")
        sensor_id = self.db.add_sensor(
            cluster_id=cluster_id,
            tuya_device_id=FAKE_SENSOR_ID,
            name="Outdoor Sensor",
            sensor_type="tuya.tr301z",
            config={},
        )
        self.db.add_sensor_reading(sensor_id=sensor_id, soil_moisture=moisture)
        return cluster_id, sensor_id

    def test_weather_skip_fires_on_outdoor_cluster_with_heavy_rain(self) -> None:
        """Significant rain forecast skips irrigation on outdoor cluster."""
        cluster_id, _ = self._make_outdoor_cluster_with_sensor(moisture=20.0)
        logic = IrrigationLogic(self.db, self.plant_db, weather_client=_StubWeatherClient(precipitation_mm=5.0))

        decision = logic.decide_for_cluster(cluster_id)

        assert decision is not None
        assert decision.action.value == "skip"
        assert decision.primary_code is not None
        assert decision.primary_code.value == "weather_skip"
        assert "rain forecast" in decision.reason_text.lower()

    def test_weather_skip_does_not_fire_below_threshold(self) -> None:
        """Light rain (<= 2mm) does not trigger weather-skip."""
        cluster_id, _ = self._make_outdoor_cluster_with_sensor(moisture=20.0)
        logic = IrrigationLogic(self.db, self.plant_db, weather_client=_StubWeatherClient(precipitation_mm=1.0))

        decision = logic.decide_for_cluster(cluster_id)

        assert decision is not None
        # Dry soil (20%) should still trigger irrigation, not weather-skip
        assert decision.action.value == "irrigate"

    def test_weather_skip_does_not_fire_on_indoor_cluster(self) -> None:
        """Indoor clusters are exempt from weather-skip regardless of forecast."""
        cluster_id = self.db.add_cluster("Indoor Cluster", environment="indoor")
        self.db.add_plant(cluster_id=cluster_id, species=FAKE_PLANT_SPECIES, water_needs="medium")
        sensor_id = self.db.add_sensor(
            cluster_id=cluster_id,
            tuya_device_id=FAKE_SENSOR_ID,
            name="Indoor Sensor",
            sensor_type="tuya.tr301z",
            config={},
        )
        self.db.add_sensor_reading(sensor_id=sensor_id, soil_moisture=20.0)
        logic = IrrigationLogic(self.db, self.plant_db, weather_client=_StubWeatherClient(precipitation_mm=10.0))

        decision = logic.decide_for_cluster(cluster_id)

        assert decision is not None
        assert decision.primary_code is not None
        assert decision.action.value != "skip" or decision.primary_code.value != "weather_skip"
        # The engine should decide normally (irrigation, given dry soil)
        assert decision.action.value == "irrigate"

    def test_weather_skip_noop_when_no_weather_client(self) -> None:
        """No weather client → rule is skipped; engine proceeds normally."""
        cluster_id, _ = self._make_outdoor_cluster_with_sensor(moisture=20.0)
        logic = IrrigationLogic(self.db, self.plant_db)  # no weather_client

        decision = logic.decide_for_cluster(cluster_id)

        assert decision is not None
        assert decision.action.value == "irrigate"

    def test_weather_skip_sets_weather_snapshot(self) -> None:
        """Weather snapshot is populated on a weather-skip decision."""
        cluster_id, _ = self._make_outdoor_cluster_with_sensor(moisture=20.0)
        logic = IrrigationLogic(self.db, self.plant_db, weather_client=_StubWeatherClient(precipitation_mm=5.0))

        decision = logic.decide_for_cluster(cluster_id)
        assert decision is not None

        assert decision.weather is not None
        assert decision.weather.precipitation_next_6h_mm == pytest.approx(5.0)


# ── B-14: reasons report the delta actually applied ─────────────────────────


class _SnapshotFields(TypedDict, total=False):
    """The snapshot averages the B-14 adjustment probes set."""

    avg_env_humidity: float
    avg_light: float


def _bare_decision(*, interval: int, duration: int, **snapshot: Unpack[_SnapshotFields]) -> IrrigationDecision:
    return IrrigationDecision(
        cluster_id=1,
        evaluated_at=0,
        action=Action.IRRIGATE,
        duration_minutes=duration,
        interval_hours=interval,
        confidence=0.5,
        sensor_snapshot=SensorSnapshot(**snapshot),
        trends=Trends(soil_moisture_trend="rising", irrigation_frequency_low=True),
    )


def test_clamped_adjustments_report_the_applied_delta_not_the_nominal_step() -> None:
    """B-14: at the interval/duration bounds the reason's delta is what moved (0 or the remainder)."""
    dry_air = _bare_decision(interval=MIN_INTERVAL_HOURS + 1, duration=2, avg_env_humidity=5.0)
    _apply_humidity_adjustment(dry_air, (60.0, 80.0))
    assert dry_air.interval_hours == MIN_INTERVAL_HOURS
    assert [(r.code, r.interval_delta) for r in dry_air.reasons] == [(TriggerCode.HUMIDITY_VERY_LOW, -1)]

    bright = _bare_decision(interval=MIN_INTERVAL_HOURS, duration=MAX_DURATION_MINUTES, avg_light=200_000.0)
    _apply_light_adjustment(bright, 6)
    assert [(r.interval_delta, r.duration_delta) for r in bright.reasons] == [(0, 0)]

    rising = _bare_decision(interval=MAX_INTERVAL_HOURS - 1, duration=MAX_DURATION_MINUTES)
    _apply_trend_adjustment(rising)
    assert [(r.code, r.interval_delta, r.duration_delta) for r in rising.reasons] == [
        (TriggerCode.TREND_MOISTURE_RISING, 1, 0),
        (TriggerCode.UNDERWATERING_PATTERN, 0, 0),
    ]


def test_fallback_uses_a_global_schedule_without_a_cluster_config_row(
    tmp_db: IrrigationRepository, frozen_clock: time_machine.Traveller
) -> None:
    """B-24: no sensor data, no ``irrigation_config`` row, but a global schedule → CONFIG_FALLBACK, not NO_DATA."""
    del frozen_clock  # side-effect fixture (the clock is frozen)

    cid = tmp_db.add_cluster("Global schedule only")
    tmp_db.add_plant(cluster_id=cid, species=FAKE_PLANT_SPECIES)
    logic = IrrigationLogic(tmp_db, get_plant_database())
    assert tmp_db.get_irrigation_config(cid) is None
    assert _decided(logic.decide_for_cluster(cid)).primary_code is TriggerCode.NO_DATA  # built-in defaults alone

    tmp_db.update_global_irrigation_config(mode="schedule", interval_hours=8, duration_minutes=3)
    decision = logic.decide_for_cluster(cid)
    assert decision is not None

    assert decision.primary_code is TriggerCode.CONFIG_FALLBACK
    assert (decision.action, decision.duration_minutes, decision.interval_hours) == (Action.IRRIGATE, 3, 8)


def test_light_thresholds_use_the_preferences_timezone_month(tmp_db: IrrigationRepository) -> None:
    """Light thresholds and seasons share one clock: the month in the preferences timezone.

    2026-09-30 23:30 UTC is 2026-10-01 08:30 in Tokyo. 600 lux is below September's
    bright threshold (800 x 0.83 = 664) but above October's (800 x 0.70 = 560), so the
    LIGHT_BRIGHT reason appears only when the local month drives the factor.
    """
    cid = tmp_db.add_cluster("Tokyo")
    tmp_db.add_plant(cluster_id=cid, species=FAKE_PLANT_SPECIES)
    tmp_db.update_preferences(timezone="Asia/Tokyo")
    instant = datetime(2026, 9, 30, 23, 30, tzinfo=ZoneInfo("UTC"))
    sid = tmp_db.add_sensor(cluster_id=cid, tuya_device_id=FAKE_SENSOR_ID, name="S", sensor_type="x", config={})
    tmp_db.add_sensor_reading(sensor_id=sid, timestamp=int(instant.timestamp()) - 600, soil_moisture=50.0, light=600)

    with time_machine.travel(instant, tick=False):
        decision = IrrigationLogic(tmp_db, get_plant_database()).decide_for_cluster(cid)
        assert decision is not None

    assert TriggerCode.LIGHT_BRIGHT in [r.code for r in decision.reasons]


@pytest.mark.parametrize(("environment", "rain_skips"), [("outdoor", True), ("greenhouse", False), (None, False)])
def test_outdoorness_is_one_rule_for_rain_and_seasons(
    tmp_db: IrrigationRepository, frozen_clock: time_machine.Traveller, environment: str | None, *, rain_skips: bool
) -> None:
    """Only ``environment == "outdoor"`` is outdoor: the rain skip and the seasonal table agree.

    A "greenhouse" (or unset) cluster used to get the rain skip but the indoor seasonal
    table; it is now sheltered for both.
    """
    del frozen_clock  # side-effect fixture (the clock is frozen)

    cid = tmp_db.add_cluster("Env", environment=cast("str", environment))  # None on purpose: an unset column
    tmp_db.add_plant(cluster_id=cid, species=FAKE_PLANT_SPECIES)
    sid = tmp_db.add_sensor(cluster_id=cid, tuya_device_id=FAKE_SENSOR_ID, name="S", sensor_type="x", config={})
    tmp_db.add_sensor_reading(sensor_id=sid, timestamp=int(time.time()) - 600, soil_moisture=35.0)
    logic = IrrigationLogic(tmp_db, get_plant_database(), weather_client=_StubWeatherClient(precipitation_mm=9.0))

    decision = logic.decide_for_cluster(cid)
    assert decision is not None

    assert (decision.primary_code is TriggerCode.WEATHER_SKIP) is rain_skips
    assert environment_for(environment) == ("outdoor" if rain_skips else "indoor")


def _critical_cluster(db: IrrigationRepository) -> tuple[int, int]:
    """A Monstera cluster with an irrigator and one sensor at 10 % (critical water stress)."""
    cid = db.add_cluster("Critical")
    db.add_plant(cluster_id=cid, species="Monstera deliciosa", category="tropical")
    irr = db.add_irrigator(
        cluster_id=cid, tuya_device_id="fake_tuya_device_crit", name="P", irrigator_type="rainpoint.ik10pw", config={}
    )
    sid = db.add_sensor(cluster_id=cid, tuya_device_id=FAKE_SENSOR_ID, name="S", sensor_type="x", config={})
    db.add_sensor_reading(sensor_id=sid, timestamp=int(time.time()) - 600, soil_moisture=10.0)
    return cid, irr


def test_emergency_triggers_obey_irrigation_windows(
    tmp_db: IrrigationRepository, frozen_clock: time_machine.Traveller
) -> None:
    """Owner decision: critical stress no longer bypasses the cluster's windows (10:00 UTC, window 05-09)."""
    del frozen_clock  # side-effect fixture (the clock is frozen)
    cid, _ = _critical_cluster(tmp_db)
    logic = IrrigationLogic(tmp_db, get_plant_database())
    assert _decided(logic.decide_for_cluster(cid)).primary_code is TriggerCode.WATER_STRESS

    tmp_db.add_irrigation_window(cid, start_hour=5, end_hour=9)
    decision = logic.decide_for_cluster(cid)
    assert decision is not None

    assert (decision.action.value, decision.primary_code) == ("skip", TriggerCode.OUTSIDE_WINDOW)


def test_emergency_triggers_obey_the_vacation_budget(
    tmp_db: IrrigationRepository, frozen_clock: time_machine.Traveller
) -> None:
    """Owner decision: a critical-stress run during a vacation is rationed like any other run."""
    del frozen_clock  # side-effect fixture (the clock is frozen)
    cid, irr = _critical_cluster(tmp_db)
    tmp_db.update_irrigator(irr, reservoir_l=0.5, flow_rate_l_per_min=1.0)
    now = int(time.time())
    tmp_db.add_vacation_window(starts_at=now - 3600, ends_at=now + 10 * 86400)

    decision = IrrigationLogic(tmp_db, get_plant_database()).decide_for_cluster(cid)
    assert decision is not None

    codes = {r.code for r in decision.reasons}
    assert decision.action.value == "skip"
    assert {TriggerCode.WATER_STRESS, TriggerCode.VACATION_ACTIVE, TriggerCode.VACATION_BUDGET_EXHAUSTED} <= codes


def test_water_warning_reads_only_the_newest_reading_per_sensor(
    tmp_db: IrrigationRepository, frozen_clock: time_machine.Traveller
) -> None:
    """The newest reading that carries ``water_warning`` decides.

    An old True followed by a newer False does not trigger, and a newer row without the flag changes nothing.
    """
    del frozen_clock  # side-effect fixture (the clock is frozen)
    cid = tmp_db.add_cluster("Warn")
    tmp_db.add_plant(cluster_id=cid, species="Monstera deliciosa", category="tropical")
    sid = tmp_db.add_sensor(cluster_id=cid, tuya_device_id=FAKE_SENSOR_ID, name="S", sensor_type="x", config={})
    now = int(time.time())
    tmp_db.add_sensor_reading(sensor_id=sid, timestamp=now - 20 * 3600, soil_moisture=50.0, water_warning=True)
    tmp_db.add_sensor_reading(sensor_id=sid, timestamp=now - 600, soil_moisture=50.0, water_warning=False)
    logic = IrrigationLogic(tmp_db, get_plant_database())

    cleared = logic.decide_for_cluster(cid)
    assert cleared is not None
    assert cleared.sensor_snapshot is not None
    assert cleared.sensor_snapshot.water_warnings == []
    assert TriggerCode.WATER_WARNING not in [r.code for r in cleared.reasons]

    tmp_db.add_sensor_reading(sensor_id=sid, timestamp=now - 60, soil_moisture=50.0, water_warning=True)
    raised = logic.decide_for_cluster(cid)
    assert raised is not None
    assert raised.primary_code is TriggerCode.WATER_WARNING

    # A newer row without the flag (e.g. after a failed live read) neither clears nor raises it.
    tmp_db.add_sensor_reading(sensor_id=sid, timestamp=now - 30, soil_moisture=50.0, water_warning=None)
    assert _decided(logic.decide_for_cluster(cid)).primary_code is TriggerCode.WATER_WARNING


def test_stale_water_warning_does_not_trigger(
    tmp_db: IrrigationRepository, frozen_clock: time_machine.Traveller
) -> None:
    """A flag older than SENSOR_READING_STALE_SECONDS comes from a silent sensor and does not irrigate.

    Fresh sensors keep deciding (one-line staleness rule shared with the soil value).
    """
    del frozen_clock  # side-effect fixture (the clock is frozen)
    cid = tmp_db.add_cluster("Stale alarm")
    tmp_db.add_plant(cluster_id=cid, species="Monstera deliciosa", category="tropical")
    silent = tmp_db.add_sensor(cluster_id=cid, tuya_device_id=FAKE_SENSOR_ID, name="Silent", sensor_type="x", config={})
    fresh = tmp_db.add_sensor(
        cluster_id=cid, tuya_device_id=FAKE_SENSOR_ID + "2", name="Fresh", sensor_type="x", config={}
    )
    now = int(time.time())
    tmp_db.add_sensor_reading(sensor_id=silent, timestamp=now - 20 * 3600, soil_moisture=50.0, water_warning=True)
    tmp_db.add_sensor_reading(sensor_id=fresh, timestamp=now - 600, soil_moisture=50.0, water_warning=False)

    decision = IrrigationLogic(tmp_db, get_plant_database()).decide_for_cluster(cid)
    assert decision is not None
    assert decision.sensor_snapshot is not None
    assert decision.sensor_snapshot.water_warnings == []
    assert TriggerCode.WATER_WARNING not in [r.code for r in decision.reasons]
    assert decision.action.value == "skip"


def test_device_soil_dry_alarm_on_wet_soil(tmp_db: IrrigationRepository, frozen_clock: time_machine.Traveller) -> None:
    """The alarm irrigates on normal soil; above the band it is only noted; detected over-watering vetoes it."""
    del frozen_clock  # side-effect fixture (the clock is frozen)
    cid = tmp_db.add_cluster("Alarm")
    tmp_db.add_plant(cluster_id=cid, species="Monstera deliciosa", category="tropical")
    sid = tmp_db.add_sensor(cluster_id=cid, tuya_device_id=FAKE_SENSOR_ID, name="S", sensor_type="x", config={})
    now = int(time.time())
    tmp_db.add_sensor_reading(sensor_id=sid, timestamp=now - 600, soil_moisture=50.0, water_warning=True)
    logic = IrrigationLogic(tmp_db, get_plant_database())
    assert _decided(logic.decide_for_cluster(cid)).primary_code is TriggerCode.WATER_WARNING

    # The alarming probe itself reads above the band: not an emergency, not a veto — noted, soil rule decides.
    tmp_db.add_sensor_reading(sensor_id=sid, timestamp=now - 60, soil_moisture=82.0, water_warning=True)
    deferred = logic.decide_for_cluster(cid)
    assert deferred is not None
    assert deferred.action.value == "skip"
    assert (deferred.reasons[0].code, deferred.reasons[-1].code) == (TriggerCode.SENSOR_WET, TriggerCode.WATER_WARNING)
    assert "not acted on as an emergency" in deferred.reasons[-1].message

    # Saturated and still rising (over-watering detected): the terminal skip, alarm recorded.
    for i, soil in enumerate([72.0, 76.0, 80.0, 84.0, 88.0, 90.0]):
        tmp_db.add_sensor_reading(sensor_id=sid, timestamp=now - (20 - i * 3) * 3600, soil_moisture=soil)
    vetoed = logic.decide_for_cluster(cid)
    assert vetoed is not None
    assert vetoed.action.value == "skip"
    assert [r.code for r in vetoed.reasons] == [TriggerCode.OVER_WATERING, TriggerCode.WATER_WARNING]
    assert "not acted on" in vetoed.reasons[1].message


def test_stuck_high_probe_does_not_veto_another_plants_alarm(
    tmp_db: IrrigationRepository, frozen_clock: time_machine.Traveller
) -> None:
    """Another sensor above its band only defers the alarm: the soil rule's conflict burst still waters."""
    del frozen_clock  # side-effect fixture (the clock is frozen)
    cid = tmp_db.add_cluster("Mixed alarm")
    tmp_db.add_plant(cluster_id=cid, species="Monstera deliciosa", category="tropical")
    now = int(time.time())
    for i, (soil, alarm) in enumerate(((90.0, None), (20.0, True))):
        sid = tmp_db.add_sensor(
            cluster_id=cid, tuya_device_id=f"fake_mix_{i}", name=f"S{i}", sensor_type="x", config={}
        )
        tmp_db.add_sensor_reading(sensor_id=sid, timestamp=now - 600, soil_moisture=soil, water_warning=alarm)

    decision = IrrigationLogic(tmp_db, get_plant_database()).decide_for_cluster(cid)
    assert decision is not None

    assert decision.action.value == "irrigate"
    assert [r.code for r in decision.reasons] == [TriggerCode.CONFLICT, TriggerCode.WATER_WARNING]


def _two_probe_cluster(db: IrrigationRepository, readings: list[tuple[float, int]]) -> int:
    """Monstera cluster with one probe per ``(soil, age_s)``."""
    cid = db.add_cluster("Stale")
    db.add_plant(cluster_id=cid, species="Monstera deliciosa", category="tropical")
    now = int(time.time())
    for i, (soil, age) in enumerate(readings):
        device = f"fake_stale_{cid}_{i}"
        sid = db.add_sensor(cluster_id=cid, tuya_device_id=device, name=f"P{i}", sensor_type="x", config={})
        db.add_sensor_reading(sensor_id=sid, timestamp=now - age, soil_moisture=soil)
    return cid


def test_stale_readings_neither_veto_nor_trigger(
    tmp_db: IrrigationRepository, frozen_clock: time_machine.Traveller
) -> None:
    """A sensor whose newest reading is older than SENSOR_READING_STALE_SECONDS is left out of "current"."""
    del frozen_clock  # side-effect fixture (the clock is frozen)
    logic = IrrigationLogic(tmp_db, get_plant_database())
    hour = 3600

    # A 20 h-old 90 % reading does not veto the dry plant's critical stress.
    cid = _two_probe_cluster(tmp_db, [(90.0, 20 * hour), (10.0, 600)])
    assert _decided(logic.decide_for_cluster(cid)).primary_code is TriggerCode.WATER_STRESS

    # A 20 h-old 5 % reading beside a fresh 50 % one is not an emergency (nor dry).
    cid = _two_probe_cluster(tmp_db, [(5.0, 20 * hour), (50.0, 600)])
    decision = logic.decide_for_cluster(cid)
    assert decision is not None
    assert decision.stress_indicators.water_stress is None
    assert decision.primary_code is TriggerCode.SENSOR_ADEQUATE

    # Only stale soil readings left → the no-data fallback decides.
    cid = _two_probe_cluster(tmp_db, [(30.0, 20 * hour)])
    assert _decided(logic.decide_for_cluster(cid)).primary_code is TriggerCode.NO_DATA


def test_soil_trend_is_per_sensor_and_the_fastest_drying_sensor_drives(
    tmp_db: IrrigationRepository, frozen_clock: time_machine.Traveller
) -> None:
    """Each sensor's own halves are compared; the most negative delta is the cluster's trend.

    Pooled, a drying plant (50 → 42) and a wetting one (40 → 48) cancel out to "stable".
    """
    del frozen_clock  # side-effect fixture (the clock is frozen)
    now = int(time.time())
    cid = tmp_db.add_cluster(FAKE_CLUSTER_NAME)
    for i, levels in enumerate([(50.0, 50.0, 42.0, 42.0), (40.0, 40.0, 48.0, 48.0)]):
        sid = tmp_db.add_sensor(
            cluster_id=cid, tuya_device_id=f"fake_trend_{i}", name=f"P{i}", sensor_type="x", config={}
        )
        for step, soil in enumerate(levels):
            tmp_db.add_sensor_reading(sensor_id=sid, timestamp=now - (4 - step) * 3600 + i, soil_moisture=soil)

    trends = analyze_historical_trends(tmp_db, cid)

    assert (trends.soil_moisture_trend, trends.soil_moisture_delta) == ("declining", -8.0)


def test_a_stale_sensor_does_not_drive_the_soil_trend(
    tmp_db: IrrigationRepository, frozen_clock: time_machine.Traveller
) -> None:
    """A sensor whose newest soil reading is older than SENSOR_READING_STALE_SECONDS neither drives nor vetoes.

    The probe fell 80 → 60 and then went silent 36 h ago: its own halves still read as a
    steep decline, but it is not current (invariant 2), so it sets no trend.
    """
    del frozen_clock  # side-effect fixture (the clock is frozen)
    now = int(time.time())
    cid = tmp_db.add_cluster(FAKE_CLUSTER_NAME)
    sid = tmp_db.add_sensor(cluster_id=cid, tuya_device_id="fake_trend_stale", name="P", sensor_type="x", config={})
    for step, soil in enumerate((80.0, 80.0, 60.0, 60.0)):
        tmp_db.add_sensor_reading(sensor_id=sid, timestamp=now - (39 - step) * 3600, soil_moisture=soil)

    trends = analyze_historical_trends(tmp_db, cid, now=now)

    assert trends.soil_moisture_trend is None
