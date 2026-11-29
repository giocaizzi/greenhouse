"""Move dialogs of the cluster screen: a plant to another cluster, a sensor to a plant (dated) or off every plant."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from greenhouse_cli.tui import resources
from greenhouse_cli.tui.screens.forms import Field

if TYPE_CHECKING:
    from greenhouse_cli.tui.screens.cluster import ClusterScreen


async def move_plant(screen: ClusterScreen, plant: dict[str, Any]) -> None:
    """Ask for a target among the other clusters, then move the plant there."""
    clusters = await screen.gh.api(lambda c: c.list_clusters())
    others = [c for c in (clusters or {}).get("clusters", []) if c["id"] != screen.cluster_id]
    options = [(f"{c['name']} (#{c['id']})", c["id"]) for c in others]
    if not options:
        screen.notify("No other cluster to move to.", severity="warning")
        return
    screen.form_then(
        f"Move {plant['species']}",
        [Field("target_cluster_id", "Target cluster", "select", None, options, required=True)],
        lambda v: lambda c: c.move_plant(plant["id"], v["target_cluster_id"]),
        "Plant moved",
        submit_label="Move",
    )


def _moved(response: dict[str, Any]) -> str:
    """Toast for a sensor move: detached when no assignment is left open."""
    open_rows = [a for a in response.get("assignments", []) if a.get("ended_at") is None]
    return "Sensor moved" if open_rows else "Sensor detached"


async def move_sensor(screen: ClusterScreen, sensor: dict[str, Any], plants: list[dict[str, Any]]) -> None:
    """Ask for a plant (or detach) and an optional time in the ``timezone`` preference, then move the sensor."""
    prefs = await screen.gh.api(lambda c: c.get_preferences(), quiet=True)
    tz = (prefs or {}).get("timezone")
    cid = screen.cluster_id
    screen.form_then(
        f"Move sensor {sensor['name']}",
        resources.sensor_move_fields(sensor, plants, tz),
        lambda v: (
            lambda c: c.move_sensor(
                cid, sensor["id"], None if v["plant_id"] == resources.DETACH else v["plant_id"], v["effective_at"]
            )
        ),
        _moved,
        submit_label="Move",
        note=(
            "Readings before this time stay with the old plant. "
            f"Times are in the {tz or 'UTC'} timezone; blank = now. Same plant = re-date the last move."
        ),
    )
