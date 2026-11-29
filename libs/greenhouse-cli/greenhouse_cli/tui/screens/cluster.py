"""Cluster detail: plants garden, decision trail, charts, CRUD tables and actions.

Keys are contextual on the active tab: ``n`` adds, ``u`` edits the selected
row and ``delete`` removes it (plants and sensors are archived; on Overview they act
on the irrigator; on Config ``u`` edits the cluster's irrigation config). ``M`` moves a
plant or sensor, ``A`` opens the archive.
"""

from __future__ import annotations

import asyncio
import re
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar

from textual.binding import Binding, BindingType
from textual.containers import Horizontal, HorizontalScroll, Vertical, VerticalScroll
from textual.widgets import Footer, Header, Static, TabbedContent, TabPane

from greenhouse_cli.constants import ALL_WEEKDAYS, CHART_RANGE_HOURS, DEFAULT_CHART_RANGE_HOURS
from greenhouse_cli.tui import formatting as fmt
from greenhouse_cli.tui import render, resources
from greenhouse_cli.tui.model import ClusterSummary, summarize
from greenhouse_cli.tui.screens import moves
from greenhouse_cli.tui.screens.archive import ArchiveScreen
from greenhouse_cli.tui.screens.base import DataScreen
from greenhouse_cli.tui.screens.forms import Field
from greenhouse_cli.tui.screens.modals import ConfirmScreen, IrrigateScreen, WaterNowScreen
from greenhouse_cli.tui.sprites import watering_can_sprite
from greenhouse_cli.tui.table import DataTable
from greenhouse_cli.tui.widgets import Heatmap, KeyValue, MetricChart, PlantTile, SpriteView, refill, selected_key

if TYPE_CHECKING:
    from textual.app import ComposeResult

METRIC_ORDER = ["soil_moisture", "temperature", "env_humidity", "light", "overlay"]
STATS_DAYS = 7


class ClusterScreen(DataScreen):  # noqa: PLR0904 — its 19 action_*/on_* handlers are pinned to this class (surface.json: bases + own handlers), plus compose/load/__init__
    """Everything about one cluster, in tabs."""

    AUTO_REFRESH = True
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("escape", "app.pop_screen", "Back"),
        Binding("i", "irrigate", "Irrigate"),
        Binding("w", "water_now", "Water now"),
        Binding("x", "stop", "Stop"),
        Binding("c", "check", "Check"),
        Binding("n", "new", "New"),
        Binding("u", "edit", "Edit"),
        Binding("delete", "delete", "Delete"),
        Binding("m", "cycle_metric", "Metric", show=False),
        Binding("[", "range(-1)", "Range -", show=False),
        Binding("]", "range(1)", "Range +", show=False),
        Binding("L", "log_manual", "Log manual", show=False),
        Binding("M", "move", "Move", show=False),
        Binding("A", "archive", "Archived", show=False),
        Binding("P", "plant_sync", "Plant-DB sync", show=False),
        Binding("e", "edit_cluster", "Edit cluster", show=False),
        Binding("D", "delete_cluster", "Delete cluster", show=False),
        Binding("E", "export_stats", "Export CSV", show=False),
    ]

    def __init__(self, cluster_id: int) -> None:
        """Show cluster ``cluster_id``; the payloads arrive on the first load."""
        super().__init__()
        self.cluster_id = cluster_id
        self.summary: ClusterSummary | None = None
        self.status: dict[str, Any] = {}
        self.detail: dict[str, Any] = {}
        self.metric = "soil_moisture"
        self.hours = DEFAULT_CHART_RANGE_HOURS
        self._plants_loaded: list[int] = []
        self.plant_chart = "health"
        self._plant_id: int | None = None

    def compose(self) -> ComposeResult:
        """Build the tab tree; its order is the focus order and matches the ``app.tcss`` selectors."""
        yield Header(show_clock=True)
        with TabbedContent(id="cluster-tabs"):
            yield from self._overview_pane()
            yield from self._charts_pane()
            yield from self._inventory_panes()
            yield from self._insights_pane()
            yield from self._log_panes()
        yield Footer()

    def _overview_pane(self) -> ComposeResult:
        """The Overview tab: plant garden, irrigator / decision / forecast panels."""
        with TabPane("Overview", id="tab-overview"), VerticalScroll():
            yield HorizontalScroll(id="garden")
            with Horizontal(id="overview-panels"):
                with Vertical(id="irrigator-panel", classes="panel"):
                    yield SpriteView(lambda f: watering_can_sprite(pouring=False, frame=f), id="can")
                    yield Static(id="irrigator-info")
                yield Static(id="decision-panel", classes="panel")
                yield KeyValue(id="forecast-panel", classes="panel")

    def _charts_pane(self) -> ComposeResult:
        """The Charts tab: metric chart and heatmap."""
        with TabPane("Charts", id="tab-charts"), Vertical():
            yield Static(id="chart-hint", classes="hint")
            yield MetricChart(id="metric-chart")
            yield Heatmap(id="heatmap")

    def _inventory_panes(self) -> ComposeResult:
        """The Plants and Sensors tabs: their tables (plus the per-plant chart)."""
        with TabPane("Plants", id="tab-plants"), Vertical():
            yield Static(
                "[dim]n add · u edit · del archive · M move · A archived · P refresh care data from plant DB · "
                "m health ↔ moisture chart[/dim]",
                classes="hint",
            )
            yield DataTable(id="plants-table", cursor_type="row", zebra_stripes=True)
            yield MetricChart(id="plant-chart")
        with TabPane("Sensors", id="tab-sensors"), Vertical():
            yield Static("[dim]n add · u edit · del archive · M move (dated) · A archived[/dim]", classes="hint")
            yield DataTable(id="sensors-table", cursor_type="row", zebra_stripes=True)

    def _insights_pane(self) -> ComposeResult:
        """The Insights tab: learning insights, stats and irrigation efficacy."""
        with TabPane("Insights", id="tab-insights"), VerticalScroll():
            yield Static("[dim]E export stats CSV · learning report runs on open[/dim]", classes="hint")
            with Horizontal(id="insights-row"):
                yield Static(id="insights-panel", classes="panel")
                yield KeyValue(id="stats-panel", classes="panel")
            yield Static("[b]Irrigation efficacy (14 days)[/b]", classes="hint")
            yield DataTable(id="efficacy-table", cursor_type="row", zebra_stripes=True)
            yield Static(id="learn-panel", classes="panel")

    def _log_panes(self) -> ComposeResult:
        """The Decisions, History, Windows and Config tabs."""
        with TabPane("Decisions", id="tab-decisions"):
            yield DataTable(id="decisions-table", cursor_type="row", zebra_stripes=True)
        with TabPane("History", id="tab-history"), Vertical():
            yield Static("[dim]L log a manual watering[/dim]", classes="hint")
            yield DataTable(id="history-table", cursor_type="row", zebra_stripes=True)
        with TabPane("Windows", id="tab-windows"), Vertical():
            yield Static(
                "[dim]Irrigation windows gate automatic runs. None = all hours allowed (subject to quiet "
                "hours).  n add · u edit · del delete[/dim]",
                classes="hint",
            )
            yield DataTable(id="windows-table", cursor_type="row", zebra_stripes=True)
        with TabPane("Config", id="tab-config"), VerticalScroll():
            yield Static("[dim]u edit config · e edit cluster · D delete cluster[/dim]", classes="hint")
            yield KeyValue(id="config-panel", classes="panel")

    def on_mount(self) -> None:
        """Declare every table's columns once; loads only refill rows."""
        self.query_one("#plants-table", DataTable).add_columns("ID", "Species", "Category", "Water", "Light", "Temp")
        self.query_one("#sensors-table", DataTable).add_columns(
            "ID", "Name", "Type", "Plant", "Soil", "Temp", "Humidity", "Light", "Battery", "Age"
        )
        self.query_one("#decisions-table", DataTable).add_columns(
            "When", "Action", "Min", "Every", "Conf.", "Code", "Trigger", "Acted", "Reason"
        )
        self.query_one("#history-table", DataTable).add_columns("When", "Irrigator", "Action", "Minutes", "By", "Notes")
        self.query_one("#windows-table", DataTable).add_columns("ID", "Label", "Hours", "Days")
        self.query_one("#efficacy-table", DataTable).add_columns("When", "Irrigator", "Min", "Before", "After", "Score")

    @property
    def active_tab(self) -> str:
        """Id of the visible tab — the contextual n / u / del keys act on it."""
        return self.query_one(TabbedContent).active

    # ── Loading ──────────────────────────────────────────────────────────

    async def load(self) -> None:
        """Fetch status and the preloaded soil chart, render the overview, then load every tab concurrently.

        Insights are costly (learning report), so they load only while their tab is open.

        """
        cid = self.cluster_id
        api = self.gh.api
        status, soil = await asyncio.gather(
            api(lambda c: c.status(cid)),
            api(lambda c: c.cluster_chart_data(cid, hours=DEFAULT_CHART_RANGE_HOURS), quiet=True),
        )
        if status is None:
            return
        self.status = status
        self.summary = summarize(status, soil)
        self.title = f"greenhouse · {self.summary.name}"
        await self._render_overview(status)
        self._render_sensors(status)
        self._render_plants(status)
        tasks = [
            self._load_forecast(),
            self._load_chart(
                soil if self.metric == "soil_moisture" and self.hours == DEFAULT_CHART_RANGE_HOURS else None
            ),
            self._load_heatmap(),
            self._load_decisions(),
            self._load_history(),
            self._load_config(),
        ]
        if self.active_tab == "tab-insights":
            tasks.append(self._load_insights())
        await asyncio.gather(*tasks)

    def on_tabbed_content_tab_activated(self, event: TabbedContent.TabActivated) -> None:
        """Load the insights tab lazily, the first time it is opened."""
        if event.pane.id == "tab-insights":
            self.run_worker(self._load_insights(), group="insights", exclusive=True)

    async def _render_overview(self, status: dict[str, Any]) -> None:
        """Remount one plant tile per plant and refresh the can, irrigator and decision panels."""
        s = self.summary
        assert s is not None  # noqa: S101 — type narrowing: load() sets summary before rendering
        garden = self.query_one("#garden", HorizontalScroll)
        await garden.remove_children()
        if s.plants:
            await garden.mount_all(
                PlantTile(p, watering=s.watering, band=(s.band_min, s.band_max), id=f"plant-tile-{p.id}")
                for p in s.plants
            )
        else:
            await garden.mount(
                Static("No plants in this cluster yet — open the Plants tab and press n.", classes="hint")
            )

        self.query_one("#can", SpriteView).set_factory(lambda f: watering_can_sprite(pouring=s.watering, frame=f))
        self.query_one("#irrigator-info", Static).update(render.irrigator_info(s))
        self.query_one("#decision-panel", Static).update(render.decision_panel(status.get("decision") or {}))

    async def _load_forecast(self) -> None:
        """Fill the forecast panel; a failed call shows ``unavailable`` instead of an error toast."""
        f = await self.gh.api(lambda c: c.forecast(self.cluster_id), quiet=True)
        panel = self.query_one("#forecast-panel", KeyValue)
        if not f:
            panel.show([("forecast", "unavailable")], title="Forecast")
            return
        panel.show(render.forecast_rows(f), title="Forecast")

    async def _load_chart(self, payload: dict[str, Any] | None = None) -> None:
        """Redraw the cluster chart for the current metric and range; ``payload`` reuses data already fetched."""
        label = "Overlay: soil / humidity / light (0-100)" if self.metric == "overlay" else fmt.METRICS[self.metric][0]
        self.query_one("#chart-hint", Static).update(
            f"[b]{label}[/b] · {fmt.range_days(self.hours)}   [dim]m: next metric   [ / ]: shorter / longer range[/dim]"
        )
        metric, hours, cid = self.metric, self.hours, self.cluster_id
        chart = self.query_one("#metric-chart", MetricChart)
        if metric == "overlay":
            chart.show_overlay(await self.gh.api(lambda c: c.cluster_overlay(cid, hours=hours)), hours)
            return
        if payload is None:
            payload = await self.gh.api(lambda c: c.cluster_chart_data(cid, hours=hours, metric=metric))
        chart.show_payload(payload, metric, hours)

    async def _load_heatmap(self) -> None:
        """Fill the 7×24 heatmap; a failed call stays quiet (no error toast)."""
        payload = await self.gh.api(lambda c: c.cluster_heatmap(self.cluster_id), quiet=True)
        self.query_one("#heatmap", Heatmap).show(payload)

    def _render_plants(self, status: dict[str, Any]) -> None:
        """Refill the plants table and chart the first plant, but only when the plant list itself changed."""
        table = self.query_one("#plants-table", DataTable)
        refill(table, render.plant_rows(status.get("plants", [])))
        ids = [p["id"] for p in status.get("plants", [])]
        if ids and ids != self._plants_loaded:
            self._plants_loaded = ids
            self._chart_plant(ids[0])

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        """Follow the plant cursor with that plant's chart."""
        if event.data_table.id == "plants-table" and event.row_key.value:
            self._chart_plant(int(event.row_key.value))

    def _chart_plant(self, plant_id: int) -> None:
        """Start the exclusive plant chart worker as a callable, so a superseded one leaves no unawaited coroutine."""
        # partial, not a lambda: Textual needs a coroutine function. mypy infers Never for it in WorkType
        self.run_worker(
            partial(self._load_plant_health, plant_id),  # type: ignore[arg-type]
            group="plant-health",
            exclusive=True,
        )

    async def _load_plant_health(self, plant_id: int) -> None:
        """Chart one plant: its default-range soil moisture, or its 90-day health timeline."""
        self._plant_id = plant_id
        species = next((p["species"] for p in self.status.get("plants", []) if p["id"] == plant_id), "")
        chart = self.query_one("#plant-chart", MetricChart)
        if self.plant_chart == "moisture":
            hours = DEFAULT_CHART_RANGE_HOURS
            payload = await self.gh.api(lambda c: c.plant_chart_data(plant_id, hours=hours), quiet=True)
            title = f"Soil moisture — {species} (last {fmt.range_days(hours)})"
            chart.show_payload(payload, "soil_moisture", hours, title=title)
            return
        timeline, health = await asyncio.gather(
            self.gh.api(lambda c: c.plant_health_timeline(plant_id), quiet=True),
            self.gh.api(lambda c: c.plant_health(plant_id), quiet=True),
        )
        score = (health or {}).get("current_score")
        title = f"Health — {species}" + (f" · today {score:.0f}/100" if score is not None else "") + " (90 days)"
        chart.show_timeline(timeline, title)

    def _render_sensors(self, status: dict[str, Any]) -> None:
        """Refill the sensors table from the status payload already loaded."""
        table = self.query_one("#sensors-table", DataTable)
        refill(table, render.sensor_rows(status))

    async def _load_decisions(self) -> None:
        """Refill the decisions tab with the latest logged evaluations."""
        data = await self.gh.api(lambda c: c.list_decisions(self.cluster_id, limit=100), quiet=True)
        table = self.query_one("#decisions-table", DataTable)
        refill(table, render.decision_rows(data))

    async def _load_history(self) -> None:
        """Refill the history tab with up to 200 irrigation events from the last 30 days."""
        data = await self.gh.api(lambda c: c.history(self.cluster_id, hours=24 * 30, limit=200), quiet=True)
        table = self.query_one("#history-table", DataTable)
        refill(table, render.history_rows(data))

    async def _load_config(self) -> None:
        """Load the effective config and the cluster detail (kept for the edit forms) and render config and windows."""
        cid = self.cluster_id
        effective, detail = await asyncio.gather(
            self.gh.api(lambda c: c.get_effective_config(cid), quiet=True),
            self.gh.api(lambda c: c.get_cluster_detail(cid), quiet=True),
        )
        self.detail = detail or {}
        rows = render.config_rows(effective)
        self.query_one("#config-panel", KeyValue).show(rows or [("config", "unavailable")], title="Effective config")
        table = self.query_one("#windows-table", DataTable)
        refill(table, render.window_rows(self.detail.get("windows", [])))

    async def _load_insights(self) -> None:
        """Fetch insights, monitor, stats, efficacy and the learning report together and render them."""
        cid = self.cluster_id
        api = self.gh.api
        insights, monitor, stats, efficacy, learn = await asyncio.gather(
            api(lambda c: c.insights(cid), quiet=True),
            api(lambda c: c.monitor(cid), quiet=True),
            api(lambda c: c.stats(cid, days=STATS_DAYS), quiet=True),
            api(lambda c: c.efficacy(cid), quiet=True),
            api(lambda c: c.learn(cid), quiet=True),
        )
        self.query_one("#insights-panel", Static).update(render.insights_text(insights, monitor))
        self.query_one("#stats-panel", KeyValue).show(render.stats_rows(stats), title=f"Stats — last {STATS_DAYS} days")
        refill(self.query_one("#efficacy-table", DataTable), render.efficacy_rows(efficacy))
        self.query_one("#learn-panel", Static).update(render.learn_report(learn))  # the report already lists its alerts

    # ── Charts ───────────────────────────────────────────────────────────

    def action_cycle_metric(self) -> None:
        """On Plants toggle health ↔ moisture; elsewhere step through the cluster chart metrics."""
        if self.active_tab == "tab-plants":
            self.plant_chart = "moisture" if self.plant_chart == "health" else "health"
            if self._plant_id is not None:
                self._chart_plant(self._plant_id)
            return
        self.metric = METRIC_ORDER[(METRIC_ORDER.index(self.metric) + 1) % len(METRIC_ORDER)]
        self.run_worker(self._load_chart(), group="chart", exclusive=True)

    def action_range(self, step: int) -> None:
        """Move ``step`` positions along the fixed chart ranges, clamped at both ends."""
        idx = max(0, min(len(CHART_RANGE_HOURS) - 1, CHART_RANGE_HOURS.index(self.hours) + step))
        self.hours = CHART_RANGE_HOURS[idx]
        self.run_worker(self._load_chart(), group="chart", exclusive=True)

    # ── Irrigation actions ───────────────────────────────────────────────

    def action_irrigate(self) -> None:
        """Run the smart pipeline with the options picked in the dialog (dry-run by default)."""
        name = self.summary.name if self.summary else f"cluster {self.cluster_id}"

        def _after(opts: dict[str, Any] | None) -> None:
            if opts is None:
                return
            self.run_worker(
                self.act(
                    lambda c: c.irrigate(self.cluster_id, **opts),
                    lambda r: f"{'Dry run' if opts['dry_run'] else 'Irrigate'}: {r.get('action')} — {r.get('reason')}",
                ),
                group="act",
            )

        self.app.push_screen(IrrigateScreen(name), _after)

    def _irrigator(self) -> tuple[int, str] | None:
        """``(id, name)`` of the cluster's irrigator, or ``None`` after a warning toast."""
        if not self.summary or self.summary.irrigator_id is None:
            self.notify("This cluster has no irrigator.", severity="warning")
            return None
        return self.summary.irrigator_id, self.summary.irrigator_name or "irrigator"

    def action_water_now(self) -> None:
        """Start the irrigator for N minutes, bypassing the decision engine."""
        irrigator = self._irrigator()
        if not irrigator:
            return
        irrigator_id, name = irrigator

        def _after(choice: tuple[int, bool] | None) -> None:
            if choice is None:
                return
            minutes, force = choice
            self.run_worker(
                self.act(
                    lambda c: c.start_irrigator(irrigator_id, minutes or None, force=force),
                    lambda r: r.get("message", ""),
                ),
                group="act",
            )

        self.app.push_screen(WaterNowScreen(name), _after)

    def action_stop(self) -> None:
        """Stop the cluster's irrigator after confirmation."""
        irrigator = self._irrigator()
        if not irrigator:
            return
        irrigator_id, name = irrigator
        self.confirm_then(
            f"Stop [b]{name}[/b] now?", lambda c: c.stop_irrigator(irrigator_id), lambda r: r.get("message", ""), "Stop"
        )

    def action_check(self) -> None:
        """Run the scheduled check for this cluster now (auto-run may water)."""
        self.confirm_then(
            "Run the scheduled check for this cluster now?\nIf it irrigates automatically it may water.",
            lambda c: c.check(self.cluster_id),
            lambda r: f"Check: {r.get('action')}" + (f" — {r['notes']}" if r.get("notes") else ""),
            "Check",
        )

    def action_log_manual(self) -> None:
        """Record a watering done by hand so cooldown and learning see it; nothing is actuated."""
        irrigator = self._irrigator()
        if not irrigator:
            return
        irrigator_id, name = irrigator
        self.form_then(
            f"Log a manual watering — {name}",
            [Field("minutes", "Minutes", "int", required=True), Field("notes", "Notes")],
            lambda v: lambda c: c.log_manual(irrigator_id, v["minutes"], v["notes"]),
            "Manual watering logged",
            submit_label="Log",
            note="Records an event you did by hand (feeds cooldown + learning). Nothing is actuated.",
        )

    # ── CRUD (contextual on the active tab) ──────────────────────────────

    def action_new(self) -> None:
        """Add a row to the active tab's resource (plant, sensor, window or irrigator)."""
        handler = {
            "tab-plants": self._new_plant,
            "tab-sensors": self._new_sensor,
            "tab-windows": self._new_window,
            "tab-overview": self._attach_irrigator,
        }.get(self.active_tab)
        if handler is None:
            self.notify("Nothing to add here — try the Plants, Sensors, Windows or Overview tab.")
            return
        handler()

    def _new_plant(self) -> None:
        """Add-plant form for this cluster."""
        cid = self.cluster_id
        self.form_then(
            "Add plant",
            resources.plant_fields(),
            lambda v: lambda c: c.add_plant(cid, **v),
            lambda r: f"Added {r.get('species')}",
            submit_label="Add",
            note="Blank care fields stay blank — press P afterwards to fill them from the plant DB.",
        )

    def _new_sensor(self) -> None:
        """Add-sensor form; the plant picker lists this cluster's plants."""
        cid = self.cluster_id
        self.form_then(
            "Add sensor",
            resources.sensor_fields(None, self.status.get("plants", [])),
            lambda v: lambda c: c.add_sensor(cid, **v),
            lambda r: f"Added sensor {r.get('name')}",
            submit_label="Add",
        )

    def _new_window(self) -> None:
        """Add-window form; a blank weekday mask means every day."""
        cid = self.cluster_id
        self.form_then(
            "Add irrigation window",
            resources.window_fields(),
            lambda v: (
                lambda c: c.add_window(
                    cid, v["start_hour"], v["end_hour"], v["weekday_mask"] or ALL_WEEKDAYS, v["label"]
                )
            ),
            "Window added",
            submit_label="Add",
        )

    def _attach_irrigator(self) -> None:
        """Attach-irrigator form, refused when the cluster already has one (0:1)."""
        cid = self.cluster_id
        if self.summary and self.summary.irrigator_id is not None:
            self.notify("This cluster already has an irrigator — press u to edit it.", severity="warning")
            return
        self.form_then(
            "Attach irrigator",
            resources.irrigator_fields(),
            lambda v: lambda c: c.add_irrigator(cid, **v),
            lambda r: f"Attached {r.get('name')}",
            submit_label="Attach",
        )

    def action_edit(self) -> None:
        """Edit the selected row of the active tab, or the irrigator / config."""
        handler = {
            "tab-plants": self._edit_plant,
            "tab-sensors": self._edit_sensor,
            "tab-windows": self._edit_window,
            "tab-overview": self._edit_irrigator,
            "tab-config": self._edit_config,
        }.get(self.active_tab)
        if handler is None:
            self.notify("Nothing to edit here — try Plants, Sensors, Windows, Overview or Config.")
            return
        handler()

    def _edit_plant(self) -> None:
        """Edit form for the plant under the cursor."""
        cid = self.cluster_id
        plant = self._selected("#plants-table", self.status.get("plants", []))
        if plant:
            self.form_then(
                f"Edit plant #{plant['id']}",
                resources.plant_fields(plant),
                lambda v: lambda c: c.update_plant(cid, plant["id"], **v),
                "Plant updated",
            )

    def _edit_sensor(self) -> None:
        """Edit form for the sensor under the cursor."""
        cid = self.cluster_id
        sensor = self._selected("#sensors-table", self.detail.get("sensors", []))
        if sensor:
            self.form_then(
                f"Edit sensor #{sensor['id']}",
                resources.sensor_fields(sensor, self.status.get("plants", [])),
                lambda v: lambda c: c.update_sensor(cid, sensor["id"], **v),
                "Sensor updated",
            )

    def _edit_window(self) -> None:
        """Edit form for the window under the cursor."""
        cid = self.cluster_id
        window = self._selected("#windows-table", self.detail.get("windows", []))
        if window:
            self.form_then(
                f"Edit window #{window['id']}",
                resources.window_fields(window),
                lambda v: lambda c: c.update_window(cid, window["id"], **v),
                "Window updated",
            )

    def _edit_irrigator(self) -> None:
        """Edit form for the cluster's irrigator, or a hint to attach one."""
        cid = self.cluster_id
        irrigator = self.detail.get("irrigator")
        if not irrigator:
            self.notify("No irrigator — press n to attach one.", severity="warning")
            return
        self.form_then(
            f"Edit irrigator — {irrigator['name']}",
            resources.irrigator_fields(irrigator),
            lambda v: lambda c: c.update_irrigator(cid, **v),
            "Irrigator updated",
        )

    def _edit_config(self) -> None:
        """Edit form for the cluster's own config overrides (globals live on Settings)."""
        cid = self.cluster_id
        self.form_then(
            "Edit irrigation config",
            resources.config_fields(self.detail.get("config")),
            lambda v: lambda c: c.set_config(cid, **v),
            "Config saved",
            note=(
                "Blank = keep the current value. Global defaults live on the Settings screen (o).\n"
                + resources.AUTO_RUN_HINT
            ),
        )

    def action_delete(self) -> None:
        """Delete the selected row of the active tab, or detach the irrigator."""
        handler = {
            "tab-plants": self._delete_plant,
            "tab-sensors": self._delete_sensor,
            "tab-windows": self._delete_window,
            "tab-overview": self._detach_irrigator,
        }.get(self.active_tab)
        if handler is None:
            self.notify("Nothing to delete here — use D to delete the whole cluster.")
            return
        handler()

    def _delete_plant(self) -> None:
        """Archive the plant under the cursor after confirmation."""
        cid = self.cluster_id
        plant = self._selected("#plants-table", self.status.get("plants", []))
        if plant:
            self.confirm_then(
                f"Archive plant [b]{plant['species']}[/b]? Restore it from Archived (A).",
                lambda c: c.delete_plant(cid, plant["id"]),
                "Plant archived",
                "Archive",
            )

    def _delete_sensor(self) -> None:
        """Archive the sensor under the cursor after confirmation (its readings stay)."""
        cid = self.cluster_id
        sensor = self._selected("#sensors-table", self.detail.get("sensors", []))
        if sensor:
            self.confirm_then(
                f"Archive sensor [b]{sensor['name']}[/b]? Its readings are kept. Restore it from Archived (A).",
                lambda c: c.delete_sensor(cid, sensor["id"]),
                "Sensor archived",
                "Archive",
            )

    def _delete_window(self) -> None:
        """Delete the window under the cursor after confirmation."""
        cid = self.cluster_id
        window = self._selected("#windows-table", self.detail.get("windows", []))
        if window:
            self.confirm_then(
                f"Delete window {window['start_hour']:02d}–{window['end_hour']:02d}h?",
                lambda c: c.delete_window(cid, window["id"]),
                "Window deleted",
                "Delete",
            )

    def _detach_irrigator(self) -> None:
        """Detach the cluster's irrigator after confirmation."""
        cid = self.cluster_id
        irrigator = self._irrigator()
        if irrigator:
            self.confirm_then(
                f"Detach irrigator [b]{irrigator[1]}[/b] from this cluster?",
                lambda c: c.delete_irrigator(cid),
                "Irrigator detached",
                "Detach",
            )

    def _selected(self, table_id: str, rows: list[dict[str, Any]]) -> dict[str, Any] | None:
        """The row of ``rows`` under the cursor of ``table_id``, or ``None`` after a warning toast."""
        key = selected_key(self.query_one(table_id, DataTable))
        row = next((r for r in rows if str(r["id"]) == key), None)
        if row is None:
            self.notify("Select a row first.", severity="warning")
        return row

    def action_move(self) -> None:
        """Move the selected plant to another cluster (Plants) or the selected sensor to a plant (Sensors)."""
        tab = self.active_tab
        plants = self.status.get("plants", [])
        if tab == "tab-plants":
            plant = self._selected("#plants-table", plants)
            if plant:
                self.run_worker(moves.move_plant(self, plant), group="act")
        elif tab == "tab-sensors":
            sensor = self._selected("#sensors-table", self.detail.get("sensors", []))
            if sensor:
                self.run_worker(moves.move_sensor(self, sensor, plants), group="act")
        else:
            self.notify("Nothing to move here — try the Plants or Sensors tab.")

    def action_archive(self) -> None:
        """Open the archived plants and sensors; the tables reload when it closes."""
        self.app.push_screen(ArchiveScreen(self.cluster_id), lambda _: self.reload())

    def action_plant_sync(self) -> None:
        """Refresh this cluster's plant care data from the curated plant DB, after confirmation.

        Confirmation is asked because the sync rewrites the plants' care data.
        """
        self.confirm_then(
            "Sync this cluster's plants with the plant DB?\nTheir care data is updated from it.",
            lambda c: c.sync_plants(cluster_id=self.cluster_id),
            lambda r: f"Plant DB sync: {r.get('synced', 0)} updated, {len(r.get('errors', []))} errors",
            "Sync",
        )

    def action_edit_cluster(self) -> None:
        """Edit the cluster's name, location and environment."""
        cluster = self.status.get("cluster")
        if cluster:
            self.form_then(
                "Edit cluster",
                resources.cluster_fields(cluster),
                lambda v: lambda c: c.update_cluster(self.cluster_id, **v),
                "Cluster updated",
            )

    def action_delete_cluster(self) -> None:
        """Delete the cluster with everything in it, then return to the dashboard."""
        name = self.summary.name if self.summary else f"#{self.cluster_id}"

        def _after(ok: bool | None) -> None:  # noqa: FBT001 — Textual passes the dismiss result positionally
            if ok:
                self.run_worker(self._delete_cluster(), group="act")

        self.app.push_screen(
            ConfirmScreen(
                f"[b red]Delete cluster {name}[/b red] with all its plants, sensors and irrigator?", "Delete"
            ),
            _after,
        )

    async def _delete_cluster(self) -> None:
        """Delete the cluster; on success leave its screen and refresh the dashboard."""
        if await self.gh.api(lambda c: c.delete_cluster(self.cluster_id)) is not None:
            self.notify("Cluster deleted")
            self.app.pop_screen()
            self.gh.action_refresh()

    def action_export_stats(self) -> None:
        """Write the last 30 days of stats as CSV into the working directory."""
        self.run_worker(self._export_stats(), group="act")

    async def _export_stats(self) -> None:
        """Write the 30-day stats CSV as ``greenhouse-<cluster-slug>-stats-30d.csv`` in the cwd."""
        csv = await self.gh.api(lambda c: c.stats_export(self.cluster_id, days=30))
        if csv is None:
            return
        slug = re.sub(r"[^a-z0-9]+", "-", (self.summary.name if self.summary else str(self.cluster_id)).lower()).strip(
            "-"
        )
        path = Path.cwd() / f"greenhouse-{slug}-stats-30d.csv"
        await asyncio.to_thread(path.write_text, csv, encoding="utf-8")
        self.notify(f"Exported {path}")
