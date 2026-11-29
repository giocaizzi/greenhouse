# Irrigation Logic Reference

## Typed Decision Pipeline

The irrigation engine (`IrrigationLogic.decide_for_cluster` in `greenhouse_core/logic/engine.py`) produces a single typed `IrrigationDecision` per evaluation. The pipeline composes rule functions so each step is independently testable and contributes structured `Reason` entries to the trail. The behavior described here is pinned by the decision-grid and engine goldens; `logic/engine.py` stays one rule pipeline whose rules are small private helpers (the names used below are stable).

### `IrrigationDecision` shape

```python
class IrrigationDecision(BaseModel):
    cluster_id: int
    evaluated_at: int  # Unix timestamp
    action: Action  # "irrigate" | "skip"
    duration_minutes: int
    interval_hours: int
    confidence: float  # 0.0–1.0
    reasons: list[Reason]  # ordered, most decisive first
    sensor_snapshot: SensorSnapshot | None
    stress_indicators: StressIndicators
    trends: Trends
    weather: WeatherSnapshot | None
```

### `Reason` and `TriggerCode`

Every rule function appends a `Reason` to the decision's trail via `decision.add_reason(code, message, severity=…, duration_delta=…, interval_delta=…)`. The deltas are what was actually applied: an adjustment that hits `MIN_/MAX_INTERVAL_HOURS` or `MAX_DURATION_MINUTES` reports the clamped step (0 when the value already sat at the bound), not the nominal one.

`TriggerCode` is a `StrEnum` of stable identifiers. The UI, MCP, and audit log key on these codes without parsing free text. Adding a new code is non-breaking; renaming one is.

**Terminal codes** (set the action on their own):

| Code | Effect |
|------|--------|
| `no_plants` | Skip — cluster has no plants |
| `cooldown` | Skip — the cluster's irrigator has a `start` event less than 6h ago (auto, manual, forced, or a logged manual watering — `log-manual` records `start` too); exactly 6h ago no longer blocks |
| `leak_hold` | Skip — a confirmed leak / stuck valve is unresolved on the cluster (24h hold, see Trust Layer) |
| `quiet_hours` | Skip — current local time is inside the configured quiet-hours window (auto runs only) |
| `water_warning` | Irrigate — sensor DP 111 water-warning set (the probe reports the soil dry; it is never treated as a probe fault). The flag is a state: only each sensor's newest reading that carries it counts, and a flag last reported more than 4h ago (`SENSOR_READING_STALE_SECONDS`) is ignored. Not acted on when over-watering is detected (terminal `over_watering` skip, the alarm recorded as a `water_warning` reason) or when another sensor reads above its plant's band (the alarm is noted after the soil rule, and critical stress / the soil rule decide) |
| `water_stress` | Irrigate — critical low moisture on any sensor's newest reading, against the plant that sensor is linked to: below the plant's minimum − 15 (`CRITICAL_STRESS_BELOW_TARGET_MARGIN`), never above 30 %; or below that + 10 while the soil is falling steeply. Vetoed when over-watering is detected or any plant currently reads above its band |
| `over_watering` | Skip — some sensor's newest reading above its plant's band maximum and above 70% (`SOIL_MOISTURE_SATURATED`), **and** (high irrigation frequency or a rising trend). Stale sensors don't count. Not fired while another sensor reads below its band (the soil rule's conflict burst decides) |
| `outside_window` | Skip — local time outside every configured `IrrigationWindow` of the cluster (never emitted when the cluster has no windows) |
| `sensor_very_dry` | Irrigate — a sensor's newest reading is more than 10 below its plant's minimum (`VERY_DRY_MARGIN`) |
| `sensor_dry` | Irrigate — a sensor's newest reading is below its plant's minimum |
| `sensor_adequate` | Skip — no plant dry and the mean of the current readings within the cluster's widest band |
| `sensor_wet` | Skip — no plant dry and the mean of the current readings above the widest band's maximum |
| `conflict` | Short burst — one plant dry, another within 5 of (or above) its own maximum |
| `weather_skip` | Skip — rain forecast > 2mm/6h (outdoor clusters only: `environment == "outdoor"`) |
| `temp_fallback` | Decide from temperature alone (no usable soil data) |
| `config_fallback` | Decide from the configured schedule alone (a cluster row, or a global row that sets `mode` / `duration_minutes` / `interval_hours`) |
| `no_data` | Skip — no usable data |
| `vacation_budget_exhausted` | Skip — vacation reservoir budget is spent this cycle (see Vacation rationing below) |

**Actuation gate codes** turn an IRRIGATE decision into `Action.SKIP` at actuation time. The irrigation service applies them after the engine, in this order (see Actuation gates below):

| Code | Effect |
|------|--------|
| `device_no_water`, `device_rain_detected`, `device_offline` | Skip — a blocking device-health alarm is open on the cluster's irrigator |
| `daily_cap_hit` | Skip — the run would exceed `max_events_per_day` or `daily_cap_minutes` (cluster value, else the global one) |
| `dry_run_global` | Skip — the global dry-run preference is on: the decision is evaluated and logged, the pump never starts |

Advisory (non-blocking) device codes also exist: `device_battery_low`, `device_battery_critical`, `device_signal_loss`.

**Adjustment codes** (modify duration/interval delta, don't override action):

`temp_high`, `temp_low`, `humidity_very_low`, `humidity_low`, `humidity_high`, `light_very_bright`, `light_bright`, `light_dark`, `light_very_dark`, `water_needs_high`, `water_needs_low`, `trend_moisture_declining`, `trend_moisture_rising`, `trend_temp_rising`, `underwatering_pattern`, `learning_alert`, `seasonal_hold`, `seasonal_boost`, `vacation_rationing`

**Informational codes** (audit-only, never change action or dosage):

`vacation_active` — appended while a vacation window is active to every decision that reaches the vacation step: the normal sensor path (including a SKIP from the soil-moisture rule), the emergencies (`water_warning`, `water_stress`, `over_watering`) and the no-sensor fallback. Decisions that end before the engine's rules — `no_plants`, `leak_hold`, `cooldown`, `quiet_hours`, `weather_skip`, `outside_window` — carry no `vacation_active` reason.

`no_action_needed` — the explicit "nothing to do" reason: a decision with sensor data that no rule touched (e.g. temperature-only readings inside the plants' range) carries it, so a decision never has an empty trail.

`sensor_flatline` (WARNING) — appended last when a sensor with a current soil reading has an unresolved `sensor_flatline` anomaly alert (matched on the sensor, so it follows a moved probe). Advisory only: the reading still drives the soil rule and critical stress, so a 0 % flatline still waters; treat the call with suspicion and check the probe. Decisions that end before the soil rules (gates, `weather_skip`, `outside_window`) carry no `sensor_flatline` reason.

The `sensor_dry` / `sensor_very_dry` messages name the driving sensor's band and where it came from: `plant` (the plant's own `soil_moisture_target`), `species`, `category_defaults` or `category` (the plant-DB layer that set `soil_moisture_target`), `builtin_fallback` (neither the species nor the category is in the plant DB: the default 45–65 band, see `plant_care_defaulted`), or `cluster` (an unlinked sensor, judged against the cluster's widest band). Example: `soil moderately dry (driest=38% < 40.0%, species band)`.

### Decision persistence

Every evaluation run through the pipeline (`irrigate`, `check`, the scheduled `check_all`, including dry runs) is persisted to `decision_logs` — whether acted on or not — via `DecisionLog`. A run that an **actuation gate** stops is re-written to the skip: the gate's reason leads the trail, so `action = "skip"` and `primary_code` is the gate code (`device_*`, `daily_cap_hit`, `dry_run_global`), with `actuated = false`; a `decision_skip` activity event carries the details.

| Column | Type | Notes |
|--------|------|-------|
| `cluster_id` | int | |
| `evaluated_at` | int | Unix timestamp |
| `action` | str | `"irrigate"` or `"skip"` |
| `primary_code` | str | `reasons[0].code`; never empty (`no_action_needed` when no rule fired) |
| `reason_text` | str | `"; "`-joined reason messages |
| `confidence` | float | |
| `actuated` | bool | True only if the irrigator was started |
| `triggered_by` | str | `"auto"`, or `"manual"` for a `force=true` irrigate (its `start` event and push say `manual` too) |
| `payload_json` | str | Full `IrrigationDecision` JSON |

Accessible via `GET /api/v1/clusters/{id}/decisions`.

### Quiet-hours gate

A hard gate against automatic actuation during user-defined quiet windows (indoor pumps are noisy at night). It runs **after the cooldown check and before the weather-skip rule**, so cooldown is still the most decisive skip reason.

- The window is resolved through the hierarchical config (see below): `quiet_start_hour` / `quiet_end_hour` are integers 0–23, end-exclusive, wrap-around supported (`start > end` crosses midnight). Timezone comes from `preferences.timezone` (UTC fallback).
- `start == end` at a level means quiet hours are **explicitly disabled** there — e.g. an outdoor cluster opting out of an inherited indoor window.
- When the current local hour is inside the window and the run is automatic, the engine emits `quiet_hours` and returns `action=SKIP`.
- **Manual override:** a manual trigger with `force=true` (REST `POST /clusters/{id}/irrigate` body, or the UI confirm) bypasses the SKIP. Every other rule still runs (and so do the actuation gates and the leak hold), and the final decision carries a `manual_override_quiet_hours` reason (severity WARNING) so the audit log records that the gate was overridden. A forced run is recorded as **manual** throughout (decision log, `start` event, push), keeps the post-watering leak check and the dry-run watcher, and is stopped if the server shuts down mid-run.

Quiet hours have **no built-in default** in the resolver: production deployments are seeded with the canonical `00:00–05:00` window by the Alembic migration, while fresh databases (tests, dev installs) start with quiet hours **off** until configured at the global or cluster level.

### Hierarchical irrigation config

Each `IrrigationConfig` field resolves **cluster → global → built-in constant**. A `null` at a level means "inherit from the next level down." `Repository.get_effective_config(cluster_id)` returns, per field, `{value, source}` where `source ∈ {"cluster", "global", "default"}` so the UI/CLI can render inheritance state. The engine reads quiet-hours bounds through this same resolver.

Surfaces: `GET/PUT /api/v1/config/global` (the singleton global defaults), `GET /api/v1/clusters/{id}/config/effective` (merged view), `PUT /api/v1/clusters/{id}/config` (per-cluster partial override). In the web UI the global defaults live on `/preferences`; per-cluster overrides render inline on `/clusters/{id}#config` with source badges. Every surface shows the effective value and its source: the cluster cards, the detail header and the Schedule aside tag inherited values `↳ global` / `↳ default`; the global form and the TUI settings screen name the built-in value an unset global field falls through to (`smart`, 2 min, 12 h, auto on, no cap, quiet hours off).

### Weather-skip rule

For **outdoor** clusters only (`environment == "outdoor"`, decided by `logic/timing.environment_for`; `None`, `"indoor"` or any other label is sheltered), if a weather client is configured and the 6h forecast reports `precipitation_mm > 2.0`, the engine appends a `weather_skip` reason and returns `action=SKIP` before fetching sensor data. No-ops for indoor clusters or when no weather client is wired. Runs after the cooldown and quiet-hours checks, before stress detection.

### Irrigation-window gate

After the base decision is chosen (the no-sensor fallback, or the sensor decision with its emergency overrides) and before the soil-moisture rule, the engine applies a local-time gate. It binds **every** run: the emergencies (`water_warning`, `water_stress`, `over_watering`) and the fallback obey it like a normal run — an emergency changes the dose, not the operator's hours:

- If the cluster has `IrrigationWindow` rows, the current local time must fall inside at least one window (weekday mask + `[start_hour, end_hour)`, wrap-around supported). Outside the allowed hours it emits `outside_window` and skips.
- **If it has none, all hours are allowed** (issue #83) — the gate is a no-op. Night protection comes from quiet hours, not this rule. `preferred_water_hours_local` remains advisory plant data (still merged by `plant_db.get_care_data` and surfaced in plant care info) but no longer gates actuation.

Timezone comes from `preferences.timezone` (UTC fallback).

### Seasonal frequency multiplier

After all sensor/temperature/humidity/light/trend adjustments, `decision.interval_hours` is scaled by a plant-aware seasonal multiplier (a *frequency* factor: the interval is divided by it, then clamped to `[MIN_INTERVAL_HOURS, MAX_INTERVAL_HOURS]`). When the multiplier ≠ 1.0 it appends `seasonal_hold` (factor < 1.0, stretch interval) or `seasonal_boost` (factor > 1.0, tighten interval).

Precedence (most → least specific): species-level `season_frequency_multiplier{,_outdoor}` → category-level value under `_category_defaults` → built-in default table. The `_outdoor` key is used when `cluster.environment == "outdoor"` (the same `environment_for` rule as the weather skip); per-season keys missing at one layer fall through to the next. Built-in defaults:

| Season | Indoor | Outdoor |
|---|---|---|
| winter | 0.5 | 0.3 |
| spring | 1.0 | 1.0 |
| summer | 1.2 | 1.5 |
| autumn | 0.8 | 0.7 |

The 6h cooldown remains the hard floor regardless of multiplier.

### Vacation rationing (final adjustment)

`_apply_vacation_budget` is the **last** engine adjustment — it runs after the seasonal multiplier, so it clamps the final dosage. It makes vacation windows genuinely *enforced*: rather than a blanket hold, the engine rations a configured reservoir so the water lasts the trip.

Behaviour by case:

- **No active vacation** → no-op, decision returned unchanged.
- **Vacation active** (`starts_at <= now < ends_at`: a vacation whose end equals now is over) → appends an informational `vacation_active` reason (with the days left) for the audit trail — on every decision that reaches this step, SKIPs included. That includes the emergencies (critical stress `water_stress`, the device `water_warning`) and the no-sensor temperature/config fallback: they skip the other adjustments but are rationed like any run. Cooldown / quiet-hours / leak-hold / weather / window skips end earlier and carry no `vacation_active` tag.
- **Vacation active, but no capacity configured** → normal irrigation. Rationing only engages when the cluster's **irrigator** has **both** `reservoir_l` (usable tank volume, liters) and `flow_rate_l_per_min` (pump throughput, L/min) set. Unset capacity = today's behavior.
- **Vacation active, capacity set, action is not `irrigate`** → no-op (only real irrigations are throttled).

A cluster is irrigated by a single device (strict 0:1): `run_irrigation_pipeline` actuates the cluster's irrigator, so rationing tracks **that same tank**. Budget-envelope math for the cluster's irrigator, applied when a vacation is active and the decision is to irrigate:

```
usable_l       = reservoir_l * VACATION_RESERVOIR_USABLE_FRACTION   # 0.95 — reserve 5% so the pump never runs dry
D_days         = max(1, ceil((ends_at - starts_at) / 86400))        # vacation length in days
day_index      = floor((now - starts_at) / 86400)                   # 0-based current day
daily_budget_l = usable_l / D_days
allowed_cum_l  = min(usable_l, daily_budget_l * (day_index + 1))     # cumulative allowance through today
spent_l        = consumption so far this vacation (Σ start-event minutes × flow_rate, [starts_at, now])
headroom_l     = max(0, allowed_cum_l - spent_l)
binding_max_min = floor(headroom_l / flow_rate_l_per_min)
```

Then:

- `binding_max_min >= decision.duration_minutes` → within budget, duration unchanged.
- `VACATION_MIN_RUN_MINUTES (1) <= binding_max_min < decision.duration_minutes` → trim `duration_minutes` to `binding_max_min`, append `vacation_rationing`.
- `binding_max_min < VACATION_MIN_RUN_MINUTES` → no meaningful budget left this cycle: flip to `Action.SKIP`, `duration_minutes = 0`, put `vacation_budget_exhausted` **first** in the trail (so it is the decision's `primary_code` and leads `reason_text`), confidence set to the cooldown level.

The tank is assumed full at vacation start; consumption is derived by summing recorded `start` irrigation-event durations × flow rate within the window. Relevant constants live in `constants.py`: `VACATION_RESERVOIR_USABLE_FRACTION = 0.95`, `VACATION_MIN_RUN_MINUTES = 1`.

### Actuation gates (actuation-time)

Separate from the engine: when the irrigation **service** is about to actuate an IRRIGATE decision, it runs three gates (`services/actuation_gates.py`) in a fixed order; the first that fires wins, and `force=true` bypasses none of them:

1. **Device health** — the cached `DeviceHealthMonitor` state (`is_actuation_blocked`). A blocking alarm (`device_no_water`, `device_rain_detected`, `device_offline`) open on the target irrigator → `CRITICAL` reason; the API result also lists `blocking_alarms`. The cache is rebuilt from the open health alerts at startup, so an alarm raised before a restart blocks immediately. The manual start path refuses with HTTP 409 too, unless the request sets `force`, which overrides this gate only and writes a `health_gate_overridden` warning activity row.
2. **Per-day caps** — `max_events_per_day` (start events in the last `DAILY_CAP_WINDOW_HOURS`, 24 h) and `daily_cap_minutes` (minutes in that window, this run included), each resolved cluster → global → none (`services/caps.py`) → `daily_cap_hit` (WARNING). The manual start path refuses on the same verdict with HTTP 409.
3. **Global dry run** — the `dry_run_global` preference → `dry_run_global` (WARNING, "would have irrigated N min"). The manual start path refuses with HTTP 409.

A block puts its reason first in the trail, flips the result to `skip`, rewrites the engine's `DecisionLog` row to that skip (`primary_code` = the gate code, `actuated = false`) and records a `decision_skip` activity event with the payload (`blocking_alarms` / `daily_cap` / `dry_run_global`, `irrigator_id`) — no water is dispensed.

### Pump dry-run abort (DP 105)

While an irrigation is running, `PumpWatcherService` polls the IK10PW's DP 105 water-shortage alarm (~2s cadence, local protocol v3.5) after a short warmup. On the first `NO_WATER` reading it immediately stops the pump, raises a `no_water` health alert through `DeviceHealthMonitor` (dedup key `health:irrigator:{id}:no_water`), and records an `aborted` irrigation event. False positives are safe (stop early); the alarm is motor-current-based, so a hardware float switch is still recommended for unattended use. If the server shuts down mid-irrigation the watcher is interrupted (shutdown no longer waits out the cycle): an **auto** cycle and a **forced** run (`force=true`, recorded as manual) are stopped (`stop` event, `triggered_by="shutdown"`); a plain **manual** start is left running on the device's own DP 102 timer without dry-run protection. All log a `pump_watcher_shutdown` activity event. If a database write fails during a trip, the pump is still stopped first; each record commits on its own and a lost alert is retried.

## Check Command Pipeline

### Cluster with irrigator

`check` / `check_all` first skip a cluster whose effective config has `auto_run = false` (result `skipped`, no decision); otherwise they run the pipeline below — the same one `POST /clusters/{id}/irrigate` runs.

1. Resolve the temperature. With `temp_override` it is used as is (no sensor read). Otherwise read the cluster's latest persisted sensor snapshot (`SyncService.ensure_fresh_and_read`, skipped by `no_sync`); this hits SQLite and force-syncs from the Tuya Cloud **only** for a sensor whose newest reading is staler than `SENSOR_READING_STALE_SECONDS` (4h; a soil sensor is dated by its newest *soil* reading, so a fresh humidity-only row does not hide a stale soil value). The background sync job (default every 3h) is the routine Cloud writer. Outdoor clusters (`environment == "outdoor"`) prefer the Open-Meteo feels-like, then the sensor; every other cluster prefers the sensor temperature, then Open-Meteo; 20 °C (`FALLBACK_TEMPERATURE_C`) when neither is available.
2. Run `decide_for_cluster()` → typed `IrrigationDecision`, in order:
   - `no_plants` short-circuit
   - Leak / stuck-valve hold (safety gate — runs *before* cooldown so the audit trail names the hardware fault, not the routine skip)
   - 6h global cooldown check (the cluster's irrigator, any `start` event)
   - Quiet-hours gate (auto runs skip inside the window; manual `force=true` bypasses with a `manual_override_quiet_hours` warning)
   - Weather-aware precipitation skip (outdoor only, > 2mm/6h)
   - Sensor snapshot + trends from a **cleaned view** of each sensor's series (range gate + spike filter; see Sensor Data Cleaning). Each sensor's *current* reading is its newest cleaned soil value, paired with the band of the plant it is linked to (unlinked → the cluster's widest band); a sensor whose newest soil reading is older than `SENSOR_READING_STALE_SECONDS` (4h) has no current reading. After a sensor move only its readings from the current plant, past the settle window, count (see Sensor Moves); a sensor still settling contributes nothing and the trail ends with a `sensor_settling` reason. The 24h aggregates stay in the snapshot for the audit log
   - Base decision: no sensors, no sensor data, or only stale soil readings → temperature/config fallback (`temp_fallback` / `config_fallback` / `no_data`, terminal); otherwise the emergency overrides — the device `water_warning` (vetoed by detected over-watering, deferred when another sensor reads above its band), then `water_stress` / `over_watering` (terminal when one fires)
   - Irrigation-window gate (every run, emergencies and the fallback included; no-op without `IrrigationWindow` rows)
   - Terminal base decision → straight to vacation rationing. Otherwise:
   - Soil-moisture rule on the current readings (driest plant wins, per-plant bands, the band's source named in the dry messages) + conflict resolution; a deferred `water_warning` is noted after it
   - Temperature / humidity / light / water-needs / 48h-trend adjustments (the light season is the month in the `timezone` preference). The soil trend is judged per sensor (its older vs newer half) and the fastest-drying sensor sets the cluster's trend and delta, so a wet probe going silent is not a decline; a sensor counts only with at least `TREND_MIN_READINGS` (4) readings and a current newest soil reading (not older than `SENSOR_READING_STALE_SECONDS`: a stale sensor neither drives nor vetoes). The temperature trend stays pooled across every sensor's readings (air temperature is cluster-wide), sensors under `TREND_MIN_READINGS` included
   - Seasonal frequency multiplier on the interval
   - `no_action_needed` when no rule left a reason
   - Vacation rationing (final step for every path): when a vacation is active, append `vacation_active`; if the cluster's irrigator has reservoir + flow capacity, clamp/skip the run to fit the burn-down budget (`vacation_rationing` / `vacation_budget_exhausted`)
   - Advisory notes last: `sensor_settling`, then `sensor_flatline` for a judged sensor with an open flatline alert
3. Persist `DecisionLog` (dry runs too). A `skip` (not dry-run) writes a `decision_skip` activity event.
4. If `action == "irrigate"` and not dry-run: the actuation gates — device health → per-day caps → global dry run (any may flip to skip, see above) — then start the cluster's irrigator for `decision.duration_minutes` (already rationed by the vacation rule if a vacation is active). Order after the device accepts: `start` event (`triggered_by="auto"`, or `"manual"` for `force=true`) → `irrigated` activity → `DecisionLog` marked actuated → (forced only) `leak_check_armed` marker → **commit** → leak check scheduled (30 min later) → DP 105 dry-run watcher → push notification (`auto`, or `manual` when forced). Committing before the follow-ups means a later failure cannot erase a run the pump really made, so the 6h cooldown always sees it.
   - A refused or failed device call (a transport error the adapter raises included) records an `attempted` event, an `actuation_failed` activity row and alert, and an error result. For the IK10PW this includes a start whose local Duration DP (102) cannot be written: the run is refused before the pump is switched on (there is no keep-alive fallback).
   - If the start cannot be recorded after the device accepted it, the server stops the pump again (compensating stop) and the error surfaces: `irrigate` answers 500; `check_all` reports the cluster as `error` and raises `check_failed`.
5. `check` then reconciles the alert inbox for the cluster (learning + maintenance alerts). `check_all` commits each cluster on its own; a cluster that crashes is rolled back alone and raises `check_failed`. Whatever the entry (`irrigate`, a single-cluster `check`, `check_all`, the scheduler), a crash after the engine decided keeps the evaluation's `DecisionLog` row: it is written again after the rollback, as the decision stood and not actuated.

There is no per-evaluation anomaly scan: sensor drift / staleness are judged by the separate `sensor_anomaly` job (see Trust Layer).

### Cluster without irrigator

1. Read the latest persisted sensor snapshot (`ensure_fresh_and_read`; SQLite, force-syncing only a stale sensor). The same path backs `GET clusters/{id}/monitor` (API/MCP/CLI) and the web monitor panel: both 404 on an unknown cluster and **store** the readings a force-sync fetched, so repeated calls do not re-hit the Cloud for a sensor that is now fresh.
2. Clean each sensor's readings over `SNAPSHOT_LOOKBACK_HOURS` (24h, enough samples for the spike filter), take the newest soil value inside the last 2h (`MONITOR_LOOKBACK_HOURS`) and classify it against the linked plant's target band (its own `soil_moisture_target` when set, else resolved from its species, then its category): `very_dry` (< min − 15), `dry` (< min), `wet` (> max + 10), `ok`, or `no_data`. A lone glitch is filtered out instead of reading `very_dry`.
3. List the `dry` / `very_dry` sensors in `needs_water` (the CLI's `monitor` exits 2 when it is non-empty; `check --all` folds it into `has_alerts`).
4. On the scheduled / manual **check** (not on a plain `monitor` read), turn that call into the alert inbox: a sensor whose cleaned soil readings have all been `dry` / `very_dry` for `NEEDS_WATER_PERSIST_HOURS` (3h; the last reading before the window must be dry too) opens one `needs_water` alert per sensor — `warning`, `critical` when `very_dry` — pushed once through ntfy (alerts category, so `notify_alerts` off mutes it). It is not opened inside the cluster's quiet hours (the first check after them does it), and it resolves on the first check that reads the sensor `ok` / `wet` again (a hand watering lands with the next sensor sync). `no_data` leaves it as it is. A sensor that leaves the cluster, or a cluster that gets an irrigator, resolves it: irrigated clusters never get this reminder.

### Soil-moisture target parsing

A plant's `soil_moisture_target` (e.g. `"45-65"`) is read through one parser, `parse_moisture_target`
(`logic/plant_needs.py`, via `moisture_target_range`), everywhere it is judged: the engine, plant health, the forecast,
the monitor / check of sensor-only clusters, the cluster page's per-plant snapshot tiles (the driest current cleaned
reading of the plant's sensors, through `current_soil`), and the learning issue heuristics (chronic underwatering,
unresolvable conflict). It takes the first two `-`-separated numbers (`"40-50-60"` → 40–50) and validates them: an inverted
band is swapped (`"65-45"` → 45–65), and a bound outside the soil sensor's physical range (0–100 %), NaN or infinite
makes the whole target fall back to the default band 45–65 — as does anything unparsable (a bare `"50"`, non-numeric
text, a missing or non-string value). The plant chart's water-needs threshold band uses the same parser;
only a target with no `-` at all (or none) shows the default band labelled `default`.

A plant may carry its **own** `soil_moisture_target` (issue #182; `plants.soil_moisture_target`, null = none). It is
the most specific layer, ahead of the species, the category and the built-in fallback, and applies everywhere the band
is judged (`plant_db.plant_care_data`). It is validated on write by the same rules, but strictly
(`normalize_moisture_target`): a target the parser would replace with 45–65 is refused with a 400 instead of stored,
and an accepted one is stored ordered (`" 60 - 30 "` → `"30-60"`).

## Multi-Sensor Conflict Resolution

With one irrigator serving multiple plants:

| Scenario | Action | Duration | Confidence |
|---|---|---|---|
| No plant dry, current mean within the widest band | Skip (`sensor_adequate`) | — | 70% |
| One dry, none wet | Normal irrigation (`sensor_dry`; `sensor_very_dry` more than 10 below its minimum) | 2-3 min | 80-90% |
| **Conflict:** one dry + one wet | Short burst | 1 min | 65% |
| No plant dry, current mean above the widest band | Skip (`sensor_wet`) | — | 80% |

The rule reads each sensor's **current** reading (its newest cleaned soil value; a sensor silent for more than 4h is left out), never the average and not the 24h minimum — a plant watered since yesterday is no longer "very dry". Each sensor is judged against the band of the plant it is linked to; an unlinked sensor (or one whose plant is unknown) uses the cluster's widest band (lowest minimum, highest maximum). So a cactus in the cluster cannot lower the dry threshold of the Monstera beside it. Code: `TriggerCode.CONFLICT`.

A conflict fires only when some sensor is below its own plant's minimum **and** some sensor is within `CONFLICT_WET_MARGIN` (5%) of its own plant's maximum (or above it). The margin is deliberately narrow so the wet band does not overlap the healthy range: a normal spread such as driest 44 / wettest 56 against a 45–65 target is treated as ordinarily dry (driest drives the call), not a spurious unresolvable conflict. The conflict message names the sensors on each side.

## Sensor Moves (attribution)

A probe moves between pots (pots swapped, re-planted, first put in the wrong pot). **Attribution is a function of (sensor, timestamp) through the assignment history; `Sensor.plant_id` is only the "who is it now" pointer.**

- Each `sensor_assignments` row is a window `[started_at, ended_at)`. A sensor's **first** assignment also covers the readings stored before it (the Tuya log backfills history from before the sensor was registered), so only a *move* — a later assignment, or an unlink — opens a boundary. At most one open row per sensor (partial unique index).
- **Settle window:** for `SENSOR_MOVE_SETTLE_SECONDS` (30 min) after a boundary the probe reads handling noise; judgements ignore those readings (the sensor neither drives nor vetoes, like a stale one; the decision trail ends with `sensor_settling`). Charts still show them raw.
- **Who reads what:** every judgement about a sensor's current plant reads only its readings since the boundary + settle — decision snapshot and trends, the `/monitor` status, forecast, the pipeline's cluster snapshot, learned profiles (only start events whose 30-min baseline falls after the boundary) and issue heuristics. Plant-centric judgements (health score and its daily snapshot) and the plant chart read each sensor's readings inside that plant's windows, so score and chart agree. A per-event learning response is stamped with the plant the sensor measured at the event. The efficacy score counts a sensor's readings around an event only inside the assignment window (settle cut off) that holds the event, and only when that window's plant is in the cluster; a sensor that was settling, unlinked or in another cluster's pot at the event is left out, and a never-linked sensor counts whole.
- **Dating a move:** `POST clusters/{id}/sensors/{sid}/move` with `plant_id` (null detaches) and optional `effective_at` (Unix seconds, default now; not in the future, not before the current link started → 400 `effective_at: …`). Sending the plant the sensor already has re-dates its last move (the open row's start and the previous row's end move together), so a move done at 09:00 and entered at 14:00 re-attributes those five hours. A plain `PUT` with a new `plant_id` is a move effective now.
- Each daily health snapshot stores the `sensor_ids` that fed it. A new plant never reuses an id the assignment history still references (SQLite would otherwise recycle a deleted plant's id together with its windows).

## Sensor Data Cleaning

Raw Tuya readings are noisy — capacitive soil probes glitch to single-sample **spikes** that revert one reading later, a wedged probe reports a **flat run**, and comms errors inject **dirty out-of-range** values. Because the soil-moisture rule keys on the driest sensor's newest reading, a single spurious low sample is otherwise enough to trigger a needless irrigation.

`logic/cleaning.py:clean_readings()` produces a *cleaned view* of one sensor's series at read time, applied **per sensor** before aggregation. **Raw rows in `sensor_readings` are never mutated** — they remain the permanent record.

The line is drawn by what the caller does with the data:

- **Judgements read the cleaned view** — decision snapshot (`logic/sensors.py`), 48h trends (`logic/trends.py`), leak detection (`services/leak.py`), efficacy scoring (`services/efficacy.py`), plant health scores (`services/health.py`), next-irrigation forecast (`services/forecast.py`), learned profiles and issue heuristics (`learning/profiling.py`, `learning/issues.py`).
- **Archive and display read raw** — charts (beyond `CHART_RAW_MAX_HOURS`, 14 days, as hourly means of the raw readings, `CHART_BUCKET_SECONDS`), cluster history, data-quality reports, the maintenance battery/staleness checks, and the `sensor_drift` anomaly scan (which must see the drift cleaning would mask).

Two ordering helpers keep that switch cheap: `clean_readings_desc()` mirrors `get_recent_readings`' newest-first ordering, and `clean_readings_around()` cleans a before/after pair as one series before splitting it back, so a spike sitting at the event boundary is judged against neighbours on both sides.

Two stages, applied independently per numeric metric (`temperature`, `soil_moisture`, `env_humidity`, `light`):

1. **Range gate** — values outside the per-metric physical bounds in `SENSOR_PHYSICAL_RANGES` are dropped as dirty (e.g. humidity 250%, a negative-temperature blip). `0.0` stays in-range so a genuinely bone-dry probe survives.
2. **Hampel spike filter** — the standard robust time-series test: a point is rejected when it deviates from its rolling-window median (radius 3 → 7 samples) by more than `CLEANING_HAMPEL_N_SIGMA` (3.0) scaled MADs (`× 1.4826`). The MAD scale is floored at `CLEANING_MAD_FLOOR` (1.0%) so a flat run (MAD ≈ 0) does **not** flag a later genuine step change (e.g. a real post-irrigation jump) as an outlier. Near the newest end the window lacks right-hand context, so the first sample of a genuine step (40, 40, 40, 60, 60) would be outvoted by the old level: a point whose right context is truncated is kept when every later sample confirms it as the new level (same side of the window median, nearer to the point than to the median, within tolerance). A lone newest outlier has no follower and is still rejected, and a glitch beside a real level change (62 … 58, 0, 40, 40) is not "confirmed" by the 40s.
   - **Short series** (3 or 4 points, below `CLEANING_HAMPEL_MIN_READINGS` = 5) get a neighbour test instead: an interior point is a spike when it sits on the same side of both neighbours and more than `CLEANING_HAMPEL_N_SIGMA` scaled spreads from their mean. A genuine step keeps its new level, so it survives. The end points are not judged, so a lone high glitch at the newest end (10, 10, 99) is kept until the next reading — a revert then makes it an interior spike that is dropped. Fewer than `CLEANING_SHORT_SERIES_MIN_READINGS` (3) points are not judged at all.

Cleaning is field-independent (a `soil_moisture` spike does not discard that reading's `temperature`) and advisory (rejected values become `None`, so existing `is not None` filters skip them). This complements the trust layer's `sensor_drift` scan, which intentionally runs on the *raw* series to detect the drift cleaning would otherwise mask.

## Trust Layer

Three independent safety nets, none of which is a step inside the per-evaluation pipeline:

- **Sensor anomaly scan** — the `sensor_anomaly` scheduler job, every `ANOMALY_SCAN_INTERVAL_MINUTES` (15 min), over every sensor's raw readings of the last `ANOMALY_LOOKBACK_HOURS` (72h; stale and drift use the newest `ANOMALY_WINDOW_READINGS`, 50) (needs ≥ `ANOMALY_MIN_READINGS`, 10). **Stale:** silent for more than `ANOMALY_STALE_INTERVAL_MULTIPLIER` (2×) its median report gap **and** more than one sync interval + `SENSOR_OFFLINE_GRACE_MINUTES` (readings land only when the sync runs, so a healthy sensor looks silent between syncs) → `sensor_stale` warning, resolved by the first scan that finds the sensor fresh. **Drift/spike:** the latest soil value's |z-score| against the window exceeds `ANOMALY_Z_THRESHOLD` (4.0), with the std floored at `ANOMALY_MIN_STD` (1.0%) so near-constant series don't false-alarm → `sensor_drift` warning. A **rising step that holds** is a watering (often an unlogged hand watering), not drift: when the newest `ANOMALY_STEP_HOLD_READINGS` (3) values all sit more than `ANOMALY_Z_THRESHOLD` robust sigmas (median and scaled MAD of the earlier readings) above the earlier level, no drift is raised and an open `sensor_drift` alert resolves. A lone outlier or a drop is still drift. An open `sensor_drift` also resolves on the first scan whose latest reading is no longer an outlier (\|z\| ≤ 4). **Flatline:** on a sensor that is not stale, the newest soil readings stay within `SENSOR_FLATLINE_MAX_RANGE` (1 pp) for at least `SENSOR_FLATLINE_HOURS` (48h) with a mean at an extreme (≤ `SENSOR_FLATLINE_LOW` 2 % or ≥ `SENSOR_FLATLINE_HIGH` 98 %) → `sensor_flatline` warning (probe out of the soil, in water, or faulty), resolved once the series moves (a watering step ends the run). A stale sensor gets only `sensor_stale`. Advisory only: a flat-lined sensor still drives the soil rule; while the alert is open the decision trail ends with a `sensor_flatline` reason. Runs on the *raw* series (see Sensor Data Cleaning). These alerts inform; they do not block actuation.
- **Leak / stuck-valve detector** — post-irrigation, below; its alert *is* a hold inside the engine.
- **Actuation gates** — at actuation time, above (device health `device_no_water` / `device_rain_detected` / `device_offline`, then `daily_cap_hit`, then `dry_run_global`).

### Leak / stuck-valve detector

Not part of the pre-decision scan: it is scheduled per irrigation, running `LEAK_CHECK_DELAY_SECONDS` (30 min) **after** a start event, and asks one question per sensor — *did the soil settle, or is water still arriving?* Readings come from the **cleaned view**, same as the engine.

It is scheduled after **every real start**:

| Start | When the check runs (and its observation window ends) |
|---|---|
| automatic | `LEAK_CHECK_DELAY_SECONDS` (30 min) after the start |
| forced (`force=true`, recorded as manual) | 30 min after the start, like an automatic run (the engine chose the duration) |
| manual with `minutes` | `max(LEAK_CHECK_DELAY_SECONDS, minutes × 60 + LEAK_CHECK_SETTLE_SECONDS)` — once the run has ended plus a 25-min settle, never sooner than 30 min |
| manual without `minutes` | not checked: the device timer decides how long the pump runs, so there is no safe time to judge the soil; a `leak_check_skipped` activity row says so |
| `log-manual` (watered by hand) | not checked: no pump ran |

A forced or manual start writes a `leak_check_armed` activity row (source `leak`, payload `started_at`, plus `check_after_seconds` when it is not the default), committed with its `start` event; an automatic `start` event is its own proof. Every completed check writes a `leak_check` activity row (payload `started_at`) — the durable "already checked" marker, committed with the check's own effects; the "already done" lookup scans those markers by time since the start, not by a row count. Scheduler jobs are in-memory, so on startup `rearm_leak_checks` re-schedules every automatic start and every `leak_check_armed` marker from the last `LEAK_HOLD_HOURS` (24h) whose check has no `leak_check` (or `leak_hold`) row: at its normal due time if still ahead, otherwise immediately. The job itself skips a start that is already marked, so a restart never produces a duplicate check or alert; a check that fails leaves no marker and is re-armed on the next start.

Sensor rows normally land in SQLite only at sync time, so before judging, the check gives each of the cluster's sensors one targeted Tuya Cloud sync (one device-log pull plus one live read, the same path as the pipeline's freshness sync) — the only Cloud read outside the sync job and the freshness sync. A failed read is logged and the check judges what SQLite holds. A check that could judge **none** of the cluster's sensors (no Cloud credentials, a Cloud error, a sensor that reported nothing) is not complete: it writes a `leak_check_inconclusive` activity row (severity `warning`, payload `started_at` and `inconclusive_sensor_ids`) and no `leak_check` marker, so the check stays owed and a restart re-arms it. The first run also schedules one retry `LEAK_CHECK_RETRY_AFTER_SYNC_SECONDS` (10 min) after the next `sensor_sync` run. A check that judged some sensors but not others completes as usual; its `leak_check` row lists the unjudged ones in `inconclusive_sensor_ids` and its message says how many lacked readings.

Three verdicts per sensor:

| Verdict | Condition | Effect |
|---|---|---|
| **Inconclusive** | fewer than `LEAK_MIN_AFTER_SAMPLES` (3) samples in the 30-min window, or fewer than `LEAK_MIN_BEFORE_SAMPLES` (2) in the `LEAK_BEFORE_WINDOW_SECONDS` (3h) baseline | nothing raised, nothing resolved |
| **Pinned** | the last `LEAK_PINNED_MIN_SAMPLES` (2) samples are all above `LEAK_PINNED_THRESHOLD` (95%) | critical alert + hold (needs no baseline) |
| **Never settled** | moisture is still at its peak when the window closes (within `LEAK_SETTLE_TOLERANCE`, 2pp), climbed across the window, **and** sits `LEAK_RISING_DELTA` (30pp) above the baseline median | critical alert + hold |

Anything else is **settled** — a successful dose — and *resolves* that sensor's open leak alert.

A successful irrigation legitimately clears a 30pp before/after delta, which is why the delta alone is never sufficient: the shape of the after-window (jump-then-plateau vs. never turns over) is what separates a working valve from a stuck one. Baseline windows are routinely empty because sensor rows land in SQLite at sync time (default every 3h) — an empty baseline means *unknown*, never 0%.

**The hold is the alert.** A confirmed finding raises one critical `leak_or_stuck_valve` alert per offending sensor; `IrrigationLogic._enforce_leak_hold` skips automatic irrigation for `LEAK_HOLD_HOURS` (24h) while that alert is unresolved, emitting the `leak_hold` terminal code into the decision trail and `decision_logs`. Two ways out:

- **resolve the alert** (`POST /api/v1/alerts/{id}/resolve`, or a later check finding the sensor settled) — releases the hold immediately;
- **wait it out** — the hold expires 24h after the last detection (exactly 24h later it no longer holds).

Acknowledging an alert does *not* release the hold, and `force=true` does not bypass it (a stuck valve is a hardware fault, like the device-health alarms). The deliberate escape hatch is the direct irrigator route, `POST /api/v1/irrigators/{id}/start`.

Per-day rate limits (`max_events_per_day`, `daily_cap_minutes`) are **not** part of the decision engine or trust layer: they are a server-side actuation gate (see Actuation gates). They resolve cluster → global, and bind every start: the automatic pipeline (`irrigate` incl. `force`, `check`, `check_all`) skips with `daily_cap_hit`; the manual start path (`POST /api/v1/irrigators/{id}/start`, the web "start" button, the TUI water-now dialog) and `log-manual` answer HTTP 409.

## Learning Engine

After ≥3 irrigation cycles with sensor data, the system learns:

- **Absorption rate:** +X%/min of irrigation per plant
- **Drainage rate:** -X%/hr natural moisture loss
- **Efficiency score:** how consistently irrigation increases moisture

### Alert Types (learning)

| Alert | Severity | Trigger |
|---|---|---|
| Blocked drip | Critical | <0.5%/min absorption, <30% efficiency |
| Rapid drainage | Warning | >5%/hr moisture loss |
| Chronic underwatering | Warning | Peak moisture never reaches target (7d) |
| Unresolvable conflict | Critical | Irrigating dry plant would bring wet plant >85% |

### Alert Types (maintenance and anomaly)

| Alert | Trigger |
|---|---|
| `battery_low` | Sensor battery state is "low" (maintenance) |
| `stale_data` | No readings in the last 3h (`MAINTENANCE_STALE_SECONDS`; maintenance) |
| `low_env_humidity` | Ambient humidity below plant ideal − 10% (maintenance) |
| `low_light` | Daytime avg lux below seasonal plant minimum × 0.5, season by the month in the preferences timezone (maintenance) |
| `sensor_stale` | Silent for more than 2× its median report gap and one sync interval + 30 min (anomaly scan; auto-resolves when fresh) |
| `sensor_drift` | Latest soil value's \|z\| > 4 against its last 50 readings (anomaly scan); a rising step held by the newest 3 readings is a watering, not drift, and resolves it; so does a latest reading back within 4σ |
| `sensor_flatline` | Soil flat within 1 pp for 48h at ≤ 2 % or ≥ 98 % while readings keep arriving (anomaly scan; auto-resolves when the series moves) |
| `actuation_failed` | The pipeline's device start was refused or failed (warning) — e.g. the IK10PW's local Duration DP is unreachable |
| `check_failed` | The scheduled/`POST /check` run crashed for this cluster (error). Each cluster is checked and committed on its own, so one failure never rolls back another cluster's recorded pump runs; the next successful check resolves it |

### Alert inbox lifecycle

Alerts are deduplicated by a stable `dedup_key` (source + entity + code + plant). Status flows `open → acknowledged → resolved`. Each inbox entry tracks `first_seen_at`, `last_seen_at`, and `occurrence_count`. A resolved alert that is raised again re-opens and notifies again (if the alert notification category is on).

## Plant Health Score

A daily 0–100 composite score per plant:

- In-band time fraction for soil moisture, temperature, humidity (weighted)
- Learning-derived irrigation efficiency factor

Stored in `plant_health_daily` for long-horizon trend plotting. Snapshot job runs once daily; also triggerable via `POST /api/v1/plants/health/snapshot`.

## Confidence Scoring

| Level | Source | Score |
|---|---|---|
| Critical stress override | Sensor + trends | 95% |
| Water warning (device) | Device DP 111 | 92% |
| Sensor-driven (adequate data) | Sensor | 70-90% |
| Temperature fallback | Open-Meteo | 60% |
| Minimal data | Config defaults | 20-30% |

## Constants

All engine thresholds live in `libs/greenhouse-core/greenhouse_core/constants.py` (project invariant #5); the services' tuning values moved there too, each named by purpose. The most useful ones when explaining a decision:

- Cooldown: 6h between irrigations (`MIN_COOLDOWN_HOURS`); leak hold 24h (`LEAK_HOLD_HOURS`), leak check 30 min after a start (`LEAK_CHECK_DELAY_SECONDS`), or after a longer manual run plus a 25-min settle (`LEAK_CHECK_SETTLE_SECONDS`)
- Soil moisture: critical 30%, low 40%, saturated 70% (`SOIL_MOISTURE_CRITICAL` / `_LOW` / `_SATURATED`); critical stress per plant at its minimum − 15 (`CRITICAL_STRESS_BELOW_TARGET_MARGIN`), capped at the critical 30% (the steep-decline threshold is that + 10, capped at 40%); default target band 45–65 (`DEFAULT_SOIL_MOISTURE_MIN` / `_MAX`, `DEFAULT_SOIL_MOISTURE_TARGET = "45-65"`); conflict wet margin 5 (`CONFLICT_WET_MARGIN`), very-dry margin 10 (`VERY_DRY_MARGIN`)
- Stress detection: steep decline −10 pp (`STRESS_STEEP_DECLINE_DELTA`), heat +5 °C over the ideal max (`STRESS_HEAT_OFFSET_C`), humidity deficit 20 (`STRESS_HUMIDITY_DEFICIT`), low light 0.4 × seasonal minimum (`STRESS_LOW_LIGHT_FRACTION`)
- Duration: default 2 min, conflict 1 min, stress 3 min, max 5 min (`*_DURATION_MINUTES`)
- Intervals: min 6h, max 24h, default 12h, conflict 8h, stress 6h (`*_INTERVAL_HOURS`); per-rule interval/duration steps are the `TEMP_*`, `HUMIDITY_*`, `LIGHT_*`, `WATER_NEEDS_*`, `TREND_*` constants
- Weather skip: 6h forecast horizon, skip above 2.0 mm (`WEATHER_FORECAST_HOURS`, `WEATHER_SKIP_PRECIP_MM`)
- Confidence levels: `CONFIDENCE_*` (table above)
- Sensor moves: readings within `SENSOR_MOVE_SETTLE_SECONDS` (30 min) after a move or unlink are not judged (calibration knob)
- Freshness, each with its own purpose: force a sync before deciding after 4h, and a sensor's reading older than that is not *current* for the soil rule, critical stress or the water warning (`SENSOR_READING_STALE_SECONDS`); maintenance `stale_data` after 3h (`MAINTENANCE_STALE_SECONDS`); irrigator offline after 30 min without a live read (`OFFLINE_AFTER_MINUTES`); sensor offline after one sync interval + 30 min (`SENSOR_OFFLINE_GRACE_MINUTES`; 210 min with the default `DEFAULT_SYNC_INTERVAL_MINUTES` = 180), because sensor readings are persisted only by the sync (the anomaly scan's `sensor_stale` uses the same floor); system-health page and data-quality report thresholds (`SYSTEM_HEALTH_*`, `DATA_QUALITY_STALE_SECONDS`)
- Sensor cleaning: physical ranges `SENSOR_PHYSICAL_RANGES`; Hampel spike filter `CLEANING_HAMPEL_WINDOW_RADIUS = 3`, `CLEANING_HAMPEL_N_SIGMA = 3.0`, `CLEANING_HAMPEL_MIN_READINGS = 5`, `CLEANING_SHORT_SERIES_MIN_READINGS = 3` (neighbour test for 3–4 points), `CLEANING_MAD_SCALE = 1.4826`, `CLEANING_MAD_FLOOR = 1.0`
- Anomaly scan: `ANOMALY_*` (15-min job, 50-reading window, z > 4, std floor 1.0, stale past both 2× the median gap and sync interval + `SENSOR_OFFLINE_GRACE_MINUTES`)
- Service read windows and scan limits (no decision effect): anomaly scan loads 72h per sensor (`ANOMALY_LOOKBACK_HOURS`); the pipeline's one-sensor freshness sync pulls 6h (`FRESHNESS_SYNC_BACKFILL_HOURS`); per-day caps count the last 24h (`DAILY_CAP_WINDOW_HOURS`, manual and automatic starts); the sync's `getdevicelog` backfill pages 100 entries at a time up to 50 pages per sensor (`SENSOR_LOG_PAGE_SIZE`, `SENSOR_LOG_MAX_PAGES`); a stale `local_key` (tinytuya error 914) is refreshed from the Cloud at most once per device per hour (`LOCAL_KEY_REFRESH_INTERVAL_SECONDS`); a `getdevicelog` answer containing `TUYA_SUBSCRIPTION_EXPIRED_TEXT` fails that sensor's sync, and the sync then raises the `tuya_subscription_expired` alert; the forecast falls back to −2.0 %/h without a learned profile (`FORECAST_FALLBACK_DRAINAGE_PER_HOUR`); alert sync / auto-resolve scan the newest 200 alerts (`ALERT_SCAN_LIMIT`); efficacy scores 5 points per pp of soil rise (`EFFICACY_SCORE_PER_PCT_RISE`); the `/monitor` cleans over `SNAPSHOT_LOOKBACK_HOURS` (24h) before its 2h slice (`MONITOR_LOOKBACK_HOURS`); status and plant-page windows are `STATUS_*` / `PLANT_PAGE_*`; the web health charts (cluster and plant pages) read at least 7 days of daily snapshots whatever the chart range (`HEALTH_CHART_MIN_DAYS`)
- Seasonal multipliers: indoor {winter 0.5, spring 1.0, summer 1.2, autumn 0.8}, outdoor {0.3, 1.0, 1.5, 0.7} (`DEFAULT_SEASON_MULTIPLIER_INDOOR` / `_OUTDOOR`)
- Quiet hours: **no constant** — the baseline Alembic migration seeds the global row with 00:00–05:00 local; an unconfigured database has quiet hours off
- Hierarchical config built-ins: `DEFAULT_IRRIGATION_MODE = "smart"`, `DEFAULT_AUTO_RUN = True`
- Vacation rationing: `VACATION_RESERVOIR_USABLE_FRACTION = 0.95` (reserve 5% so the pump never runs dry), `VACATION_MIN_RUN_MINUTES = 1` (below this, skip instead of a token dribble)

## Behaviors that look like bugs (by design)

Every engine quirk the refactor pinned has been fixed (critical stress on the driest plant, over-watering on current readings, emergency runs inside windows and vacation budgets, no empty trail, short-series spike guard, confirmed step kept, exclusive edges, light season in the `timezone` preference). What remains is deliberate; explain it rather than assuming a malfunction:

- **A lone high glitch at the newest end of a short series is kept** (10, 10, 99), so a dry plant can skip one cycle. Dropping a newest-end rise is not safe either — rain or an unlogged manual watering looks the same — and the next reading settles it.
- **A device soil-dry alarm can go unacted on.** Beside detected over-watering it becomes an `over_watering` skip with the alarm recorded; beside a plant that merely reads above its band it is noted and the soil rule decides (its conflict burst still waters a dry plant).
- **Only `environment == "outdoor"` is outdoor.** A free-text label such as `"greenhouse"` gets no rain skip, the indoor seasonal table and the sensor-first temperature.
