"""Archive screen: the archived plants and sensors of one cluster."""

from __future__ import annotations

from typing import TYPE_CHECKING

from greenhouse_cli.tui import formatting as fmt

if TYPE_CHECKING:
    from collections.abc import Iterable

    from greenhouse_cli.tui.model import ArchivedItem
    from greenhouse_cli.tui.render._rows import Row


def archived_rows(items: Iterable[ArchivedItem]) -> list[Row]:
    """Archive rows keyed ``plant-<id>`` / ``sensor-<id>``: kind, id, name, plant (sensors) and archive age."""
    return [
        (item.key, [item.kind, str(item.id), item.label, item.plant or "—", fmt.ago(item.archived_at)])
        for item in items
    ]
