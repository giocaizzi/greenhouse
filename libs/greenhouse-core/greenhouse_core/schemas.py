"""Pydantic v2 request/response schemas for the irrigation API."""

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from greenhouse_core.constants import FULL_WEEKDAY_MASK
from greenhouse_core.models import parse_device_config

# Request bodies that carry measurements / thresholds refuse ``NaN`` / ``Infinity`` (which
# Python's JSON parser accepts): a non-finite bound or capacity would poison every comparison.
_FINITE_NUMBERS = ConfigDict(allow_inf_nan=False)


def _parse_json_config(v: object) -> object:
    """Decode a stored ``config`` with the shared lenient parser; ``None`` stays ``None``."""
    return None if v is None else parse_device_config(v)


# What a stored device (irrigator or sensor) ``local_key`` and ``device_ip`` read as in every
# response — the same dots the web edit form shows. The key is a root-level local-protocol
# credential and the IP locates the device on the LAN: both are accepted on writes but never
# echoed back. Sending this value back in an update keeps the stored value (see services.inventory).
LOCAL_KEY_MASK = "••••••••"
MASKED_CONFIG_FIELDS = ("local_key", "device_ip")


def mask_device_secrets(config: object) -> object:
    """Return ``config`` with each non-empty ``MASKED_CONFIG_FIELDS`` value replaced by ``LOCAL_KEY_MASK``.

    Returns a copy, never edits in place.
    """
    if not isinstance(config, dict):
        return config
    return {k: LOCAL_KEY_MASK if k in MASKED_CONFIG_FIELDS and v else v for k, v in config.items()}


# --- Cluster ---


class ClusterBase(BaseModel):
    """Fields a cluster is created with; ``environment`` (indoor / outdoor) selects the seasonal table."""

    name: str
    location: str | None = None
    environment: str = "indoor"


class CreateClusterRequest(ClusterBase):
    """Body for creating a cluster."""


class ClusterResponse(ClusterBase):
    """A cluster as stored."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    created_at: int


class ClusterListResponse(BaseModel):
    """Every cluster, ordered by name."""

    clusters: list[ClusterResponse]


# Forward references to schemas defined further down — populated via
# model_rebuild() at the end of this module.
class ClusterDetailResponse(BaseModel):
    """Cluster plus its child resources (plants, sensors, irrigators, config, windows).

    Returned by GET /clusters/{id}?expand=children. Plain GET without the
    expand flag continues to return ClusterResponse for back-compat.
    """

    cluster: "ClusterResponse"
    plants: list["PlantResponse"]
    sensors: list["SensorResponse"]
    irrigator: "IrrigatorResponse | None"
    config: "ConfigResponse | None"
    windows: list["IrrigationWindowResponse"]


# --- Plant ---


_SOIL_TARGET_HELP = (
    'This plant\'s own soil band as "min-max" percent (e.g. "30-50"), used ahead of the plant database; '
    "null uses the plant database"
)


class PlantBase(BaseModel):
    """Plant care fields; blank care values are filled from the plant database when the species is known."""

    species: str
    category: str | None = None
    water_needs: str | None = None
    light_needs: str | None = None
    ideal_temp_min: float | None = None
    ideal_temp_max: float | None = None
    ideal_humidity_min: float | None = None
    ideal_humidity_max: float | None = None
    soil_moisture_target: str | None = Field(default=None, description=_SOIL_TARGET_HELP)
    notes: str | None = None


class CreatePlantRequest(PlantBase):
    """Body for adding a plant to a cluster."""

    model_config = _FINITE_NUMBERS


class PlantResponse(PlantBase):
    """A plant as stored, with the cluster it belongs to."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    cluster_id: int
    archived_at: int | None = Field(default=None, description="Unix seconds it was archived; null while active")


# Where a plant's soil band comes from: its own ``soil_moisture_target`` (``plant``) or a
# plant-DB layer; ``builtin_fallback`` is the 45-65 default.
SoilBandSource = Literal["plant", "species", "category_defaults", "category", "builtin_fallback"]


class PlantDetailResponse(PlantResponse):
    """A plant with the soil band it is judged against and the plant-DB layer that band comes from.

    ``soil_band_source`` is ``plant`` when the plant sets its own
    ``soil_moisture_target``, and ``builtin_fallback`` when it does not and neither
    the species nor the category resolves in the plant database: the plant then
    runs on the default 45-65 % band and a ``plant_care_defaulted`` info alert is
    open on it.
    """

    soil_moisture_min: float
    soil_moisture_max: float
    soil_band_source: SoilBandSource


class PlantListResponse(BaseModel):
    """Paginated top-level plant listing across all clusters."""

    plants: list[PlantResponse]
    next_cursor: int | None = None


class ClusterPlantListResponse(BaseModel):
    """A cluster's plants (empty for an unknown cluster); archived ones only on request."""

    cluster_id: int
    plants: list[PlantResponse]


class SyncPlantsRequest(BaseModel):
    """Scope of a plant-database sync: one plant, one cluster, or every plant when both are omitted."""

    plant_id: int | None = None
    cluster_id: int | None = None


class MovePlantRequest(BaseModel):
    """Body for POST /plants/{plant_id}/move."""

    target_cluster_id: int


class SyncPlantsResponse(BaseModel):
    """Number of plants refreshed from the plant database, plus per-plant errors."""

    synced: int
    errors: list[str]


# --- Irrigator ---


class IrrigatorBase(BaseModel):
    """Fields an irrigator is attached with; ``config`` carries device settings such as the local protocol keys."""

    tuya_device_id: str
    name: str
    type: str
    config: dict[Any, Any] | None = None
    reservoir_l: float | None = Field(default=None, ge=0)
    flow_rate_l_per_min: float | None = Field(default=None, ge=0)


class CreateIrrigatorRequest(IrrigatorBase):
    """Body for attaching an irrigator to a cluster (one per cluster)."""

    model_config = _FINITE_NUMBERS


class IrrigatorResponse(IrrigatorBase):
    """An irrigator as stored, with the cluster it waters.

    A stored ``config.local_key`` or ``config.device_ip`` is masked as ``••••••••``;
    send the mask back unchanged in an update to keep the stored value.
    """

    model_config = ConfigDict(from_attributes=True)

    id: int
    cluster_id: int

    @field_validator("config", mode="before")
    @classmethod
    def parse_config(cls, v: object) -> object:
        """Decode the stored device config (JSON text or dict) leniently and mask its local key and IP."""
        return mask_device_secrets(_parse_json_config(v))


class IrrigatorListResponse(BaseModel):
    """Paginated top-level irrigator listing across all clusters."""

    irrigators: list[IrrigatorResponse]
    next_cursor: int | None = None


class StartIrrigatorRequest(BaseModel):
    """Body for a manual start; omit ``minutes`` to run the configured default duration."""

    minutes: int | None = Field(default=None, ge=1)
    force: bool = Field(
        default=False,
        description="Start despite a device-health block (no water, rain, offline); logged as a warning. "
        "Caps and the global dry run still apply",
    )


class LogManualRequest(BaseModel):
    """Body for recording a watering done by hand; it feeds cooldown and learning, nothing is actuated."""

    minutes: int
    notes: str | None = None


class IrrigatorActionResponse(BaseModel):
    """Result of a manual irrigator command (start/stop)."""

    success: bool
    message: str


class LogManualResponse(BaseModel):
    """Result of logging a manual irrigation event."""

    success: bool
    event_id: int


class SuccessResponse(BaseModel):
    """Generic success acknowledgement."""

    success: bool


# --- Sensor ---


class SensorBase(BaseModel):
    """Fields a sensor is registered with; ``plant_id`` assigns it to the plant it measures."""

    tuya_device_id: str
    name: str
    type: str
    config: dict[Any, Any] | None = None
    plant_id: int | None = None


class CreateSensorRequest(SensorBase):
    """Body for registering a sensor in a cluster."""


class SensorResponse(SensorBase):
    """A sensor as stored, with its cluster and current plant assignment.

    A stored ``config.local_key`` or ``config.device_ip`` is masked as ``••••••••``;
    send the mask back unchanged in an update to keep the stored value.
    """

    model_config = ConfigDict(from_attributes=True)

    id: int
    cluster_id: int
    archived_at: int | None = Field(default=None, description="Unix seconds it was archived; null while active")

    @field_validator("config", mode="before")
    @classmethod
    def parse_config(cls, v: object) -> object:
        """Decode the stored device config (JSON text or dict) leniently and mask its local key and IP."""
        return mask_device_secrets(_parse_json_config(v))


class SensorListResponse(BaseModel):
    """Paginated top-level sensor listing across all clusters."""

    sensors: list[SensorResponse]
    next_cursor: int | None = None


class ClusterSensorListResponse(BaseModel):
    """A cluster's sensors (empty for an unknown cluster); archived ones only on request."""

    cluster_id: int
    sensors: list[SensorResponse]


# --- Sensor Assignment History ---


class SensorAssignmentResponse(BaseModel):
    """One row from a sensor's plant-assignment history.

    ``ended_at=None`` means the row is currently active.
    """

    model_config = ConfigDict(from_attributes=True)

    id: int
    sensor_id: int
    plant_id: int
    started_at: int
    ended_at: int | None


class SensorAssignmentListResponse(BaseModel):
    """Full assignment history for a sensor, oldest first."""

    sensor_id: int
    assignments: list[SensorAssignmentResponse]


class MoveSensorRequest(BaseModel):
    """Move a sensor to another plant (or detach it), effective at a given time."""

    plant_id: int | None = Field(description="Plant the sensor now measures; null detaches it from any plant")
    effective_at: int | None = Field(
        default=None,
        description=(
            "Unix seconds the physical move happened (default: now); not in the future and not before "
            "the current assignment started. Same plant as now = re-date the last move."
        ),
    )


# --- Irrigation Window ---


class IrrigationWindowBase(BaseModel):
    """Common shape for create/update of a per-cluster watering window.

    Hours are local-time integers 0–23, end-exclusive. ``weekday_mask`` is a
    Mon-bit-1 bitmask (Mon=1, Tue=2, …, Sun=64); 127 = every day.
    """

    start_hour: int
    end_hour: int
    weekday_mask: int = FULL_WEEKDAY_MASK
    label: str | None = None


class CreateIrrigationWindowRequest(IrrigationWindowBase):
    """Body for adding a watering window to a cluster."""


class UpdateIrrigationWindowRequest(BaseModel):
    """Partial update of a watering window; omitted fields keep their value.

    ``null`` clears an optional field and is ignored for a required one.
    """

    start_hour: int | None = None
    end_hour: int | None = None
    weekday_mask: int | None = None
    label: str | None = None


class IrrigationWindowResponse(IrrigationWindowBase):
    """A watering window as stored."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    cluster_id: int


class IrrigationWindowListResponse(BaseModel):
    """A cluster's watering windows; an empty list allows every hour (quiet hours still apply)."""

    cluster_id: int
    windows: list[IrrigationWindowResponse]


# --- Sensor Reading ---


class SensorReadingResponse(BaseModel):
    """One raw sensor reading as persisted (unset metrics are null)."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    sensor_id: int
    timestamp: int
    temperature: float | None
    soil_moisture: float | None
    light: int | None
    env_humidity: float | None
    battery_state: str | None
    water_warning: bool | None


# --- Irrigation Event ---


class IrrigationEventResponse(BaseModel):
    """One irrigation event (start, stop, manual log, …) with what triggered it."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    irrigator_id: int
    timestamp: int
    action: str
    duration_minutes: int | None
    triggered_by: str
    notes: str | None


# --- Irrigation Config ---


class SetConfigRequest(BaseModel):
    """Partial update for a cluster's irrigation config.

    Every field is optional and nullable: null means "inherit from the
    global default." Omitting a field leaves the current value unchanged
    so the form can PATCH a single override without round-tripping the
    whole config.

    Quiet hours: ``quiet_start_hour == quiet_end_hour`` means quiet hours
    are explicitly disabled at the cluster level (opt out of an inherited
    global window). Both null = inherit.
    """

    mode: str | None = None
    duration_minutes: int | None = None
    interval_hours: int | None = None
    auto_run: bool | None = None
    daily_cap_minutes: int | None = None
    max_events_per_day: int | None = None
    quiet_start_hour: int | None = None
    quiet_end_hour: int | None = None


class ConfigResponse(BaseModel):
    """Declared (raw) cluster config — nulls represent inherited values."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    cluster_id: int
    mode: str | None
    duration_minutes: int | None
    interval_hours: int | None
    auto_run: bool | None
    last_updated: int
    daily_cap_minutes: int | None = None
    max_events_per_day: int | None = None
    quiet_start_hour: int | None = None
    quiet_end_hour: int | None = None


class GlobalConfigResponse(BaseModel):
    """Singleton global irrigation defaults.

    Same field set as :class:`ConfigResponse` minus the cluster pointer.
    Every field nullable; a null here means "fall through to the
    project-wide constant in :mod:`constants`."
    """

    model_config = ConfigDict(from_attributes=True)

    id: int
    mode: str | None
    duration_minutes: int | None
    interval_hours: int | None
    auto_run: bool | None
    daily_cap_minutes: int | None
    max_events_per_day: int | None
    quiet_start_hour: int | None
    quiet_end_hour: int | None
    last_updated: int


class UpdateGlobalConfigRequest(BaseModel):
    """Partial update for the singleton global irrigation config.

    Omitted fields leave the stored value unchanged; pass null explicitly
    only when you want to clear a previously set default (falling back to
    the project-wide constant).
    """

    mode: str | None = None
    duration_minutes: int | None = None
    interval_hours: int | None = None
    auto_run: bool | None = None
    daily_cap_minutes: int | None = None
    max_events_per_day: int | None = None
    quiet_start_hour: int | None = None
    quiet_end_hour: int | None = None


class ResolvedConfigField(BaseModel):
    """A single field's resolved value plus its provenance.

    ``source`` is one of ``"cluster"`` (overridden at the cluster level),
    ``"global"`` (inherited from the global defaults row) or ``"default"``
    (no value set at either level, falling back to a project-wide constant).
    """

    value: int | float | str | bool | None
    source: str


class EffectiveConfigResponse(BaseModel):
    """Cluster config merged with global defaults and built-in constants.

    ``declared`` is the raw per-cluster row (with nulls preserved so the UI
    can show inheritance state). ``effective`` is the merged view: every
    field carries the resolved value and the source level so the UI can
    render the "↳ default" / "override" badge without re-querying.
    """

    cluster_id: int
    declared: ConfigResponse | None
    effective: dict[str, ResolvedConfigField]


# --- Operations ---


class IrrigateRequest(BaseModel):
    """Body for POST /clusters/{id}/irrigate.

    ``force=True`` is the explicit override switch used when the caller
    wants to bypass the quiet-hours deny window. The decision engine still
    runs every other rule (cooldown, stress, weather, sensors) and the
    final decision is tagged with a ``manual_override_quiet_hours`` warning
    Reason so the audit log records the override.
    """

    model_config = _FINITE_NUMBERS

    temp_override: float | None = None
    dry_run: bool = False
    no_sync: bool = False
    force: bool = False


class AlertResponse(BaseModel):
    """An advisory alert raised alongside a decision, check or learning report."""

    type: str
    severity: str
    message: str
    data: dict[Any, Any] | None = None


class ReasonResponse(BaseModel):
    """A single line in the decision's structured explanation trail."""

    code: str
    message: str
    severity: str = "info"
    icon: str | None = None
    duration_delta: int = 0
    interval_delta: int = 0


class IrrigateResponse(BaseModel):
    """The decision for a cluster: action, duration, interval, confidence and the reason trail behind it."""

    action: str
    reason: str
    confidence: float
    duration_minutes: int | None = None
    interval_hours: int | None = None
    stress_indicators: dict[Any, Any] | None = None
    reasons: list[ReasonResponse] = []
    learning_alerts: list[AlertResponse] = []
    temperature: float | None = None
    temperature_source: str | None = None


class SensorStatusResponse(BaseModel):
    """One sensor's latest soil moisture judged against its plant's target band."""

    sensor_id: int
    sensor_name: str
    plant_species: str | None
    soil_moisture: float | None
    status: str
    target_min: float | None
    target_max: float | None


class MonitorResponse(BaseModel):
    """Moisture status of every sensor in a cluster and the plants that need water."""

    cluster_name: str
    sensors: list[SensorStatusResponse]
    needs_water: list[str]


class CheckClusterResponse(BaseModel):
    """Outcome of the scheduled check for one cluster, with any alerts it raised."""

    cluster_id: int
    cluster_name: str
    action: str
    notes: str | None = None
    alerts: list[AlertResponse] = []
    maintenance: list[AlertResponse] = []
    needs_water: list[str] = []


class CheckAllResponse(BaseModel):
    """Outcome of the scheduled check across all clusters."""

    results: list[CheckClusterResponse]
    has_alerts: bool


class SyncRequest(BaseModel):
    """Body for a sensor sync: how many hours of device history to backfill."""

    hours: int = 24


class SyncResponse(BaseModel):
    """Totals of a sensor sync (history rows synced, new rows stored, live reads) and any errors."""

    total_synced: int
    total_new: int
    total_live: int
    errors: list[str]


class LearnResponse(BaseModel):
    """The learning report for a cluster as text, plus the alerts it detected."""

    cluster_name: str
    report: str
    alerts: list[AlertResponse] = []


class SensorHistoryResponse(BaseModel):
    """One sensor's readings over the requested window."""

    sensor_id: int
    sensor_name: str
    readings: list[SensorReadingResponse]


class IrrigatorHistoryResponse(BaseModel):
    """One irrigator's events over the requested window."""

    irrigator_id: int
    irrigator_name: str
    events: list[IrrigationEventResponse]


class HistoryResponse(BaseModel):
    """A cluster's sensor readings and irrigation events over the requested window."""

    cluster_name: str
    sensors: list[SensorHistoryResponse]
    irrigators: list[IrrigatorHistoryResponse]


class StatsResponse(BaseModel):
    """Irrigation statistics for a cluster over the requested number of days."""

    cluster_name: str
    period_days: int
    total_events: int
    total_duration_minutes: int
    avg_duration_minutes: float
    frequency_per_day: float
    events_by_type: dict[str, int]
    events_by_trigger: dict[str, int]


class ClusterStatusSensorResponse(BaseModel):
    """A sensor in the status view, with its latest reading and how old it is."""

    id: int
    name: str
    type: str
    plant_id: int | None
    last_reading: SensorReadingResponse | None
    reading_age_seconds: int | None


class ClusterStatusIrrigatorResponse(BaseModel):
    """The irrigator in the status view, with its recent activity."""

    id: int
    name: str
    type: str
    recent_event_count: int
    last_event: IrrigationEventResponse | None


class ClusterStatusResponse(BaseModel):
    """Everything the dashboard shows for a cluster: config, plants, sensors, irrigator and current decision."""

    cluster: ClusterResponse
    config: ConfigResponse | None
    plants: list[PlantResponse]
    sensors: list[ClusterStatusSensorResponse]
    irrigator: ClusterStatusIrrigatorResponse | None
    decision: IrrigateResponse | None


# --- Scheduler ---


class SchedulerJobResponse(BaseModel):
    """A scheduler job; ``core`` jobs are built in and cannot be deleted."""

    id: str
    name: str
    trigger: str
    next_run_time: str | None
    paused: bool = False
    # Built-in job registered at startup: cannot be deleted (409) — pause instead.
    core: bool = False


class SchedulerJobListResponse(BaseModel):
    """Every job registered with the scheduler."""

    jobs: list[SchedulerJobResponse]


class SchedulerStateResponse(BaseModel):
    """Runtime state of the check_all scheduler job."""

    paused: bool


# --- Health ---


class HealthResponse(BaseModel):
    """Liveness of the server and its scheduler, with the registered jobs."""

    status: str
    scheduler_running: bool
    jobs: list[SchedulerJobResponse]


# --- Chart data (for Chart.js) ---


class ChartDatasetResponse(BaseModel):
    """One sensor's ``(timestamp, value)`` series for a chart, while it measured one plant.

    A sensor that moved between plants contributes one series per stretch it spent on a
    plant (its assignment history). ``label`` names the plant first and the sensor second
    (``"Ficus · Sensore 1"``); a stretch with no assignment is ``"Sensore 1 (unassigned)"``
    with ``plant_id`` null.
    """

    sensor_id: int
    sensor_name: str
    plant_id: int | None
    label: str
    points: list[tuple[int, float]]


class ChartEventResponse(BaseModel):
    """An irrigation event marked on a chart."""

    timestamp: int
    action: str
    duration_minutes: int | None = None


class ChartThresholdResponse(BaseModel):
    """The ideal band drawn on a chart and where it came from (``none`` when unknown)."""

    min: float | None = None
    max: float | None = None
    source: str = "none"


class ChartPayloadResponse(BaseModel):
    """Everything a metric chart needs: sensor series, irrigation events and the ideal band."""

    metric: str
    hours: int
    datasets: list[ChartDatasetResponse]
    events: list[ChartEventResponse]
    threshold: ChartThresholdResponse


# --- Alerts ------------------------------------------------------------------


class AlertSummary(BaseModel):
    """Persisted alert row exposed via the inbox API."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    source: str
    code: str
    severity: str
    entity_type: str
    entity_id: int | None
    cluster_id: int | None
    plant_id: int | None
    title: str
    message: str
    status: str
    first_seen_at: int
    last_seen_at: int
    occurrence_count: int
    acknowledged_at: int | None = None
    resolved_at: int | None = None


class AlertListResponse(BaseModel):
    """A page of the alert inbox, with the total number of open alerts."""

    open_count: int
    items: list[AlertSummary]
    next_cursor: int | None = None


# --- Activity log ------------------------------------------------------------


class ActivityEventResponse(BaseModel):
    """One row in the cross-cutting activity stream."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    timestamp: int
    source: str
    entity_type: str
    entity_id: int | None
    severity: str
    code: str
    message: str


class ActivityListResponse(BaseModel):
    """A page of the activity stream, newest first; pass ``next_cursor`` for older events."""

    items: list[ActivityEventResponse]
    next_cursor: int | None = None


# --- Decisions ---------------------------------------------------------------


class DecisionLogResponse(BaseModel):
    """A single persisted decision evaluation."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    cluster_id: int
    evaluated_at: int
    action: str
    duration_minutes: int
    interval_hours: int
    confidence: float
    primary_code: str | None
    reason_text: str
    triggered_by: str
    actuated: bool


class DecisionLogListResponse(BaseModel):
    """Logged decision evaluations for a cluster, newest first."""

    cluster_id: int
    items: list[DecisionLogResponse]


# --- Forecast ---------------------------------------------------------------


class ForecastResponse(BaseModel):
    """Predicted-next-irrigation forecast for a cluster."""

    cluster_id: int
    next_predicted_at: int | None
    hours_until_next: float | None
    projected_min_moisture: float | None
    method: str
    confidence: float
    explanation: str
    weather_skip: bool = False
    weather_reason: str | None = None
    precipitation_next_6h_mm: float | None = None


# --- Plant health ----------------------------------------------------------


class PlantHealthDailyResponse(BaseModel):
    """One day's health score for a plant and the in-band percentages behind it."""

    model_config = ConfigDict(from_attributes=True)

    date_key: str
    timestamp: int
    score: float
    soil_in_band_pct: float | None = None
    temp_in_band_pct: float | None = None
    humidity_in_band_pct: float | None = None
    efficiency: float | None = None
    sample_count: int
    sensor_ids: list[int] | None = Field(
        default=None,
        description="Sensors whose readings fed the score (null on snapshots taken before it was recorded)",
    )


class PlantHealthResponse(BaseModel):
    """A plant's current health score and its daily history."""

    plant_id: int
    species: str
    current_score: float | None
    history: list[PlantHealthDailyResponse]


# --- System health pulse ---------------------------------------------------


class SystemHealthDevice(BaseModel):
    """One device's freshness on the system health page."""

    id: int
    name: str
    status: str
    age_seconds: int | None = None
    note: str | None = None
    consecutive_failures: int | None = None


class SystemHealthResponse(BaseModel):
    """Server-wide health: scheduler, cloud reachability, sensor freshness and open alerts."""

    status: str
    scheduler_running: bool
    cloud_reachable: bool
    last_sync_at: int | None
    sensors_total: int
    sensors_stale: int
    sensors_fresh: int
    irrigators_total: int
    irrigators_failing: int
    irrigators_offline: int
    open_alerts: int
    devices: list[SystemHealthDevice]


# --- Data quality ----------------------------------------------------------


class DataQualityIssue(BaseModel):
    """One data-quality finding about a sensor, plant or cluster."""

    code: str
    severity: str
    entity_type: str
    entity_id: int | None
    label: str
    message: str


class DataQualityReport(BaseModel):
    """Every data-quality finding plus how many there are per issue code."""

    issues: list[DataQualityIssue]
    counts: dict[str, int]


# --- Vacation --------------------------------------------------------------


class VacationCreateRequest(BaseModel):
    """Body for scheduling a vacation window (Unix seconds); watering is rationed inside it."""

    starts_at: int
    ends_at: int
    contact_email: str | None = None
    notes: str | None = None


class UpdateVacationWindowRequest(BaseModel):
    """Partial-update body for a vacation window; omitted fields keep their value, null clears notes / email.

    ``null`` for ``starts_at`` / ``ends_at`` is ignored (they are required).
    """

    starts_at: int | None = None
    ends_at: int | None = None
    contact_email: str | None = None
    notes: str | None = None


class VacationResponse(BaseModel):
    """A vacation window as stored."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    starts_at: int
    ends_at: int
    contact_email: str | None
    notes: str | None
    created_at: int


class VacationListResponse(BaseModel):
    """All vacation windows and the one active now, if any."""

    active: VacationResponse | None
    items: list[VacationResponse]


# --- Preferences -----------------------------------------------------------


class PreferencesResponse(BaseModel):
    """Server-wide preferences (display, refresh, global dry-run, scheduler pause, notifications)."""

    model_config = ConfigDict(from_attributes=True)

    units: str
    timezone: str
    theme: str
    default_cluster_id: int | None
    refresh_interval_seconds: int
    dry_run_global: bool
    scheduler_paused: bool
    notify_manual: bool
    notify_emergency: bool
    notify_alerts: bool
    notify_auto: bool


class PreferencesUpdateRequest(BaseModel):
    """Partial update of the preferences; omitted fields keep their value.

    ``null`` clears an optional field and is ignored for a required one.
    """

    units: str | None = None
    timezone: str | None = None
    theme: str | None = None
    default_cluster_id: int | None = None
    refresh_interval_seconds: int | None = None
    dry_run_global: bool | None = None
    notify_manual: bool | None = None
    notify_emergency: bool | None = None
    notify_alerts: bool | None = None
    notify_auto: bool | None = None


# --- Edit/Delete bodies ---------------------------------------------------


class UpdateClusterRequest(BaseModel):
    """Partial update of a cluster; omitted fields keep their value.

    ``null`` clears an optional field and is ignored for a required one.
    """

    name: str | None = None
    location: str | None = None
    environment: str | None = None


class UpdatePlantRequest(BaseModel):
    """Partial update of a plant; omitted fields keep their value.

    ``null`` clears an optional field and is ignored for a required one.
    """

    model_config = _FINITE_NUMBERS

    species: str | None = None
    category: str | None = None
    water_needs: str | None = None
    light_needs: str | None = None
    ideal_temp_min: float | None = None
    ideal_temp_max: float | None = None
    ideal_humidity_min: float | None = None
    ideal_humidity_max: float | None = None
    soil_moisture_target: str | None = Field(default=None, description=_SOIL_TARGET_HELP)
    notes: str | None = None


class UpdateSensorRequest(BaseModel):
    """Partial update of a sensor; omitted fields keep their value.

    ``null`` clears an optional field and is ignored for a required one;
    ``config: null`` clears the whole config, ``local_key`` included.
    """

    name: str | None = None
    type: str | None = None
    config: dict[Any, Any] | None = None
    plant_id: int | None = None


class UpdateIrrigatorRequest(BaseModel):
    """Partial update of an irrigator; omitted fields keep their value.

    ``null`` clears an optional field and is ignored for a required one;
    ``config: null`` clears the whole config, ``local_key`` included.
    """

    model_config = _FINITE_NUMBERS

    name: str | None = None
    type: str | None = None
    config: dict[Any, Any] | None = None
    reservoir_l: float | None = Field(default=None, ge=0)
    flow_rate_l_per_min: float | None = Field(default=None, ge=0)


# --- Search ----------------------------------------------------------------


class SearchHit(BaseModel):
    """One search match with a link to the page that shows it."""

    entity_type: str
    entity_id: int
    label: str
    sublabel: str | None = None
    href: str


class SearchResponse(BaseModel):
    """Search matches across clusters, plants, sensors and irrigators."""

    query: str
    hits: list[SearchHit]


# --- Insights ---------------------------------------------------------------


class CareInsight(BaseModel):
    """A single actionable insight surfaced in the UI."""

    code: str
    severity: str
    title: str
    message: str
    suggestion: str | None = None


class ClusterInsightsResponse(BaseModel):
    """Care insights for a cluster, with the next-irrigation forecast."""

    cluster_id: int
    cluster_name: str
    insights: list[CareInsight]
    forecast: ForecastResponse | None = None


# --- Bulk operations --------------------------------------------------------


class StopAllResponse(BaseModel):
    """Result of a bulk emergency stop of all irrigators."""

    stopped: int
    errors: list[str]


# --- Irrigation efficacy ----------------------------------------------------


class EfficacyItemResponse(BaseModel):
    """Scored outcome for a single completed irrigation event."""

    event_id: int
    timestamp: int
    irrigator_name: str
    duration_minutes: int
    before_pct: float | None
    after_pct: float | None
    score: float | None


class EfficacyListResponse(BaseModel):
    """Scored irrigation outcomes for a cluster over the requested number of days."""

    cluster_id: int
    days: int
    items: list[EfficacyItemResponse]


# --- Premium viz schemas ---


class OverlayDataset(BaseModel):
    """One normalised series in the multi-metric overlay chart."""

    metric: str
    points: list[tuple[int, float]]
    original_max: float | None = None


class MultiMetricOverlayResponse(BaseModel):
    """Payload for the multi-metric overlay chart (soil, humidity, light)."""

    cluster_id: int
    hours: int
    datasets: list[OverlayDataset]
    events: list[ChartEventResponse]
    normalised: bool = True


class HeatmapCell(BaseModel):
    """A single cell in the irrigation heatmap grid."""

    weekday: int
    hour: int
    count: int
    total_minutes: int


class HeatmapResponse(BaseModel):
    """Payload for the 7x24 irrigation heatmap."""

    cluster_id: int
    days: int
    cells: list[HeatmapCell]
    timezone: str = Field(description="Zone the weekdays and hours are in: the timezone preference (UTC if unknown)")


class PlantHealthTimelineResponse(BaseModel):
    """90-day daily health score timeline for a single plant."""

    plant_id: int
    points: list[tuple[int, float]]
    thresholds: dict[str, float] = {"good": 80.0, "ok": 50.0}


# Resolve forward references on schemas that compose types defined later in
# the module (ClusterDetailResponse points at PlantResponse, SensorResponse,
# IrrigatorResponse, ConfigResponse, IrrigationWindowResponse, all of which
# live further down).
ClusterDetailResponse.model_rebuild()
