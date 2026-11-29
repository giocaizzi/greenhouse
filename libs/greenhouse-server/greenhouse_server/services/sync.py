"""Sensor sync orchestration service."""

import logging
import statistics
import time
from typing import TYPE_CHECKING, TypedDict

from greenhouse_core.constants import (
    FRESHNESS_SYNC_BACKFILL_HOURS,
    SENSOR_READING_STALE_SECONDS,
    SNAPSHOT_LOOKBACK_HOURS,
    TUYA_SUBSCRIPTION_EXPIRED_TEXT,
)
from greenhouse_core.devices import DeviceRegistry
from greenhouse_core.devices.gateway import DeviceGateway
from greenhouse_core.logic.cleaning import clean_readings_desc
from greenhouse_core.models import SOURCE_HEALTH
from greenhouse_core.repository import IrrigationRepository
from greenhouse_core.sync import SyncStats, sync_single_sensor
from greenhouse_core.sync import sync_sensor_data as core_sync
from greenhouse_server.services.alerts import clear_alert, raise_alert
from greenhouse_server.services.notify import NtfyClient

if TYPE_CHECKING:
    from collections.abc import Sequence

    from greenhouse_core.models import Sensor, SensorReading

logger = logging.getLogger(__name__)

SUBSCRIPTION_EXPIRED_CODE = "tuya_subscription_expired"


class ClusterSnapshot(TypedDict):
    """The cluster-level reading the pipeline acts on: one aggregated value per metric (``None`` if unreported)."""

    temperature: float | None
    soil_moisture: float | None
    env_humidity: float | None
    light: int | None


class SyncService:
    """Orchestrates sensor data synchronization from the Tuya Cloud gateway.

    The sync job is the **sole** routine Cloud writer of sensor readings. Every other
    consumer (health monitor, irrigation pipeline) reads the persisted rows; the Cloud escape
    hatches are :meth:`ensure_fresh_and_read`, which forces a single targeted sync when a
    reading is too stale to actuate on, and the post-irrigation leak check's
    :meth:`backfill_sensors`.
    """

    def __init__(
        self,
        repo: IrrigationRepository,
        registry: DeviceRegistry | None,
        cloud: DeviceGateway | None,
        notifier: NtfyClient | None = None,
    ) -> None:
        """Bind the sync to the repository and the app's one gateway (``None``: no Cloud reads, persisted rows only)."""
        self._repo = repo
        self._registry = registry
        self._gateway = cloud
        self._notifier = notifier

    def sync_all_sensors(self, hours: int = 24) -> SyncStats:
        """Sync all sensor data from the Cloud gateway. Returns the run's totals."""
        if self._gateway is None:
            return {"total_synced": 0, "total_new": 0, "total_live": 0, "errors": ["No cloud connection"]}
        stats = core_sync(self._repo, self._gateway, hours=hours)
        self._reconcile_subscription_alert(stats["errors"])
        return stats

    def _reconcile_subscription_alert(self, errors: list[str]) -> None:
        """Raise the critical inbox alert while Tuya says the IoT Core plan expired; resolve it on a clean sync.

        A sync with other errors leaves an open alert as it is: only a run without
        errors proves the Cloud answers again.
        """
        if any(TUYA_SUBSCRIPTION_EXPIRED_TEXT in error for error in errors):
            raise_alert(
                self._repo,
                notifier=self._notifier,
                source=SOURCE_HEALTH,
                code=SUBSCRIPTION_EXPIRED_CODE,
                severity="critical",
                title="Tuya IoT Core subscription expired",
                message=(
                    "Every Tuya Cloud call fails: sensor sync and irrigation are down until the "
                    "IoT Core plan is renewed (iot.tuya.com → Cloud → your project → Service API)."
                ),
            )
        elif not errors:
            clear_alert(self._repo, source=SOURCE_HEALTH, code=SUBSCRIPTION_EXPIRED_CODE)

    def ensure_fresh_and_read(self, cluster_id: int) -> ClusterSnapshot | None:
        """Return the cluster's current sensor snapshot from SQLite.

        Reads the latest persisted reading for each sensor (no Cloud call). If
        any sensor's row is missing or older than ``SENSOR_READING_STALE_SECONDS``,
        forces **one** targeted sync for those sensors only — never the old
        "live-read every sensor twice" burst — then re-reads. Returns the
        cluster-level aggregate built by :meth:`_cluster_snapshot`
        (temperature/soil/env_humidity/light), or ``None`` when the cluster has
        no readable data.
        """
        sensors = self._repo.get_sensors_in_cluster(cluster_id)
        if not sensors:
            return None

        now = int(time.time())
        latest = {s.id: self._freshness_reading(s.id) for s in sensors}
        stale = [
            s
            for s in sensors
            if (reading := latest[s.id]) is None or now - reading.timestamp > SENSOR_READING_STALE_SECONDS
        ]
        if stale:
            self.backfill_sensors(stale, purpose="Freshness")

        return self._cluster_snapshot(sensors)

    def backfill_sensors(self, sensors: "Sequence[Sensor]", *, purpose: str) -> None:
        """One targeted Cloud sync per sensor (a device-log pull plus its one live read), then flush.

        The two escape hatches from "the sync job is the only Cloud reader" use it: the pipeline's
        freshness sync and the post-irrigation leak check (``purpose`` names it in the log).
        Best-effort: a failed sensor is logged and skipped; without a gateway nothing is read.
        """
        if self._gateway is None:
            return
        for sensor in sensors:
            try:
                sync_single_sensor(self._repo, self._gateway, sensor, hours=FRESHNESS_SYNC_BACKFILL_HOURS)
            except Exception:
                logger.debug("%s sync failed for sensor %s", purpose, sensor.name, exc_info=True)
        # Flush so the freshly-synced rows are visible to the queries that follow.
        self._repo.flush()

    def _freshness_reading(self, sensor_id: int) -> "SensorReading | None":
        """The row that dates a sensor for the freshness check — its newest *soil* reading when it has one.

        The engine judges a soil sensor's current state by its newest soil
        reading, so a fresh row without a soil value (e.g. a humidity-only live
        read) must not hide a stale soil value from the re-sync. A sensor with no
        soil reading in the snapshot window is dated by its newest row of any kind.
        """
        latest = self._repo.get_latest_reading(sensor_id)
        if latest is None or latest.soil_moisture is not None:
            return latest
        recent = self._repo.get_recent_readings(sensor_id, hours=SNAPSHOT_LOOKBACK_HOURS)  # newest first
        return next((r for r in recent if r.soil_moisture is not None), latest)

    def _cluster_snapshot(self, sensors: "Sequence[Sensor]") -> ClusterSnapshot | None:
        """Fold the cluster's sensors into the single reading the pipeline acts on.

        One value per metric, aggregated the way the metric is used rather than
        taken from whichever sensor sorted first — in a two-plant cluster that
        made the number attributed to the cycle a coin flip between the plants
        (issue #103):

        - ``soil_moisture`` → **minimum**: the driest plant drives the call
          (invariant #2), so the aggregate must agree with the engine's rule.
        - ``temperature`` / ``env_humidity`` → mean of the sensors reporting.
        - ``light`` → maximum: the brightest spot in the cluster.

        Each sensor contributes its newest value **per metric** from the
        cleaned view, so a spike sitting on the latest row cannot become the
        cluster's current state.

        Args:
            sensors: The cluster's sensors.

        Returns:
            The aggregated snapshot, or ``None`` when no sensor has usable data.
        """
        temperatures: list[float] = []
        humidities: list[float] = []
        soils: list[float] = []
        lights: list[int] = []

        for sensor in sensors:
            # The decision engine's own look-back, so both read the same slice of history.
            readings = clean_readings_desc(self._repo.get_judged_readings(sensor.id, hours=SNAPSHOT_LOOKBACK_HOURS))
            for field, bucket in (
                ("temperature", temperatures),
                ("env_humidity", humidities),
                ("soil_moisture", soils),
                ("light", lights),
            ):
                value = next((getattr(r, field) for r in readings if getattr(r, field) is not None), None)
                if value is not None:
                    bucket.append(value)

        if not any((temperatures, humidities, soils, lights)):
            return None

        return {
            "temperature": statistics.mean(temperatures) if temperatures else None,
            "soil_moisture": min(soils) if soils else None,
            "env_humidity": statistics.mean(humidities) if humidities else None,
            "light": max(lights) if lights else None,
        }
