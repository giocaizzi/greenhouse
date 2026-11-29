"""Archived plants and sensors of one cluster: restore them, or purge them for good."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, ClassVar

from textual.binding import Binding, BindingType
from textual.containers import Vertical
from textual.widgets import Footer, Header, Static

from greenhouse_cli.tui import render
from greenhouse_cli.tui.model import ArchivedItem, archived_items
from greenhouse_cli.tui.screens.base import DataScreen
from greenhouse_cli.tui.table import DataTable
from greenhouse_cli.tui.widgets import refill, selected_key

if TYPE_CHECKING:
    from textual.app import ComposeResult


class ArchiveScreen(DataScreen):
    """The cluster's archived plants and sensors — ``R`` restores, ``del`` purges (after confirmation)."""

    AUTO_REFRESH = False
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("escape", "dismiss", "Back"),
        Binding("R", "restore", "Restore"),
        Binding("delete", "purge", "Purge"),
    ]

    def __init__(self, cluster_id: int) -> None:
        """Show cluster ``cluster_id``'s archive; the rows arrive on the first load."""
        super().__init__()
        self.cluster_id = cluster_id
        self._items: dict[str, ArchivedItem] = {}

    def compose(self) -> ComposeResult:
        """Lay out the hint line and the archive table."""
        yield Header(show_clock=True)
        with Vertical():
            yield Static(id="archive-hint", classes="hint")
            yield DataTable(id="archive-table", cursor_type="row", zebra_stripes=True)
        yield Footer()

    def on_mount(self) -> None:
        """Declare the archive table columns."""
        self.query_one("#archive-table", DataTable).add_columns("Kind", "ID", "Name", "Plant", "Archived")

    async def load(self) -> None:
        """Fetch the cluster's plants and sensors, archived ones included, and list the archived rows."""
        cid = self.cluster_id
        plants, sensors = await asyncio.gather(
            self.gh.api(lambda c: c.list_plants(cid, include_archived=True)),
            self.gh.api(lambda c: c.list_sensors(cid, include_archived=True)),
        )
        if plants is None or sensors is None or not self.showing:
            return
        items = archived_items(plants, sensors)
        self._items = {i.key: i for i in items}
        refill(self.query_one("#archive-table", DataTable), render.archived_rows(items))
        self.query_one("#archive-hint", Static).update(
            "[dim]R restore · del purge for good (asks first) · esc back[/dim]"
            if items
            else "[dim]Nothing archived — del on the Plants or Sensors tab archives a row.[/dim]"
        )

    def _selected_item(self) -> ArchivedItem | None:
        """The archived row under the cursor, or ``None`` after a warning toast."""
        item = self._items.get(selected_key(self.query_one("#archive-table", DataTable)) or "")
        if item is None:
            self.notify("Select a row first.", severity="warning")
        return item

    def action_restore(self) -> None:
        """Restore the selected row; a restored plant's sensors stay unlinked."""
        item = self._selected_item()
        if item is None:
            return
        cid = self.cluster_id
        if item.kind == "plant":
            self.run_worker(
                self.act(
                    lambda c: c.restore_plant(cid, item.id),
                    f"Restored {item.label} — its sensors stay unlinked: move them back with M on Sensors",
                ),
                group="act",
            )
        else:
            self.run_worker(
                self.act(lambda c: c.restore_sensor(cid, item.id), f"Restored sensor {item.label}"), group="act"
            )

    def action_purge(self) -> None:
        """Delete the selected row for good, after confirmation."""
        item = self._selected_item()
        if item is None:
            return
        cid = self.cluster_id
        if item.kind == "plant":
            self.confirm_then(
                f"Permanently delete plant [b]{item.label}[/b] and its health history? This cannot be undone.",
                lambda c: c.delete_plant(cid, item.id, purge=True),
                "Plant purged",
                "Purge",
            )
        else:
            self.confirm_then(
                f"Permanently delete sensor [b]{item.label}[/b] and all its readings? This cannot be undone.",
                lambda c: c.delete_sensor(cid, item.id, purge=True),
                "Sensor purged",
                "Purge",
            )
