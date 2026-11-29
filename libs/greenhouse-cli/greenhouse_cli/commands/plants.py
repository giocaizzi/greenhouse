"""Plant management commands."""

from operator import methodcaller
from typing import Annotated

import typer

from greenhouse_cli.commands._helpers import (
    ArchivedOpt,
    ClusterFilterOpt,
    ClusterOpt,
    HelpOnBareGroup,
    PurgeOpt,
    YesOpt,
    call,
    output,
)

plant_app = typer.Typer(help="Manage plants", no_args_is_help=True, cls=HelpOnBareGroup)

# Option types of the add/update pair; each flag comes from its parameter name (--temp-min, --notes, …).
LevelOpt = Annotated[str | None, typer.Option(help="low/medium/high")]
TextOpt = Annotated[str | None, typer.Option()]
NumberOpt = Annotated[float | None, typer.Option()]
SoilTargetOpt = Annotated[
    str | None, typer.Option(help='The plant\'s own soil band "min-max" %, e.g. 30-50 (overrides the plant DB)')
]


@plant_app.command("add")
def plant_add(  # noqa: PLR0913 — one parameter per CLI option/argument: Typer has no option groups
    ctx: typer.Context,
    species: Annotated[str, typer.Argument(help="Species name")],
    *,
    cluster: ClusterOpt,
    category: TextOpt = None,
    water_needs: LevelOpt = None,
    light_needs: LevelOpt = None,
    temp_min: NumberOpt = None,
    temp_max: NumberOpt = None,
    humidity_min: NumberOpt = None,
    humidity_max: NumberOpt = None,
    soil_target: SoilTargetOpt = None,
    notes: TextOpt = None,
) -> None:
    """Add a plant to a cluster."""
    data = call(
        ctx,
        lambda c: c.add_plant(
            cluster,
            species=species,
            category=category,
            water_needs=water_needs,
            light_needs=light_needs,
            ideal_temp_min=temp_min,
            ideal_temp_max=temp_max,
            ideal_humidity_min=humidity_min,
            ideal_humidity_max=humidity_max,
            soil_moisture_target=soil_target,
            notes=notes,
        ),
    )
    output(data)


@plant_app.command("list")
def plant_list(
    ctx: typer.Context,
    cluster: ClusterFilterOpt = None,
    *,
    archived: ArchivedOpt = False,
) -> None:
    """List plants."""
    if cluster is not None:
        output(call(ctx, lambda c: c.list_plants(cluster, include_archived=archived)))
    else:
        clusters = call(ctx, lambda c: c.list_clusters())
        for cl in clusters["clusters"]:
            plants = call(ctx, methodcaller("list_plants", cl["id"], include_archived=archived))
            if plants["plants"]:
                output({"cluster": cl["name"], "plants": plants["plants"]})


@plant_app.command("sync")
def plant_sync(
    ctx: typer.Context,
    plant_id: Annotated[int | None, typer.Option(help="Sync specific plant")] = None,
    cluster: Annotated[int | None, typer.Option(help="Sync plants in cluster")] = None,
) -> None:
    """Sync plants with evidence-based care data."""
    output(call(ctx, lambda c: c.sync_plants(plant_id=plant_id, cluster_id=cluster)))


@plant_app.command("move")
def plant_move(
    ctx: typer.Context,
    plant_id: Annotated[int, typer.Argument(help="Plant ID to move")],
    to_cluster: Annotated[int, typer.Option("--to-cluster", help="Target cluster ID")],
) -> None:
    """Move a plant to a different cluster.

    Plant identity, health history, and learning profile follow the plant.
    Decision logs, irrigation events, and alerts stay with the original cluster.
    """
    output(call(ctx, lambda c: c.move_plant(plant_id, to_cluster)))


@plant_app.command("update")
def plant_update(  # noqa: PLR0913 — one parameter per CLI option/argument: Typer has no option groups
    ctx: typer.Context,
    plant_id: Annotated[int, typer.Argument(help="Plant ID")],
    *,
    cluster: Annotated[int, typer.Option(help="Cluster the plant belongs to")],
    species: TextOpt = None,
    category: TextOpt = None,
    water_needs: LevelOpt = None,
    light_needs: LevelOpt = None,
    temp_min: NumberOpt = None,
    temp_max: NumberOpt = None,
    humidity_min: NumberOpt = None,
    humidity_max: NumberOpt = None,
    soil_target: SoilTargetOpt = None,
    notes: TextOpt = None,
) -> None:
    """Patch plant metadata. Only the supplied fields are sent."""
    output(
        call(
            ctx,
            lambda c: c.update_plant(
                cluster,
                plant_id,
                species=species,
                category=category,
                water_needs=water_needs,
                light_needs=light_needs,
                ideal_temp_min=temp_min,
                ideal_temp_max=temp_max,
                ideal_humidity_min=humidity_min,
                ideal_humidity_max=humidity_max,
                soil_moisture_target=soil_target,
                notes=notes,
            ),
        )
    )


@plant_app.command("restore")
def plant_restore(
    ctx: typer.Context,
    plant_id: Annotated[int, typer.Argument(help="Plant ID")],
    *,
    cluster: Annotated[int, typer.Option(help="Cluster the plant belongs to")],
) -> None:
    """Bring an archived plant back with its history; move its former sensors back with `sensor move`."""
    output(call(ctx, lambda c: c.restore_plant(cluster, plant_id)))


@plant_app.command("delete")
def plant_delete(
    ctx: typer.Context,
    *,
    plant_id: Annotated[int, typer.Argument(help="Plant ID")],
    cluster: Annotated[int, typer.Option(help="Cluster the plant belongs to")],
    purge: PurgeOpt = False,
    yes: YesOpt = False,
) -> None:
    """Archive a plant (restore undoes it); --purge deletes an archived one and its health history for good."""
    if not yes:
        verb = "Permanently delete" if purge else "Archive"
        typer.confirm(f"{verb} plant {plant_id} in cluster {cluster}?", abort=True)
    output(call(ctx, lambda c: c.delete_plant(cluster, plant_id, purge=purge)))
