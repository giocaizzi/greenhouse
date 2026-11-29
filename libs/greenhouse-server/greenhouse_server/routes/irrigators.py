"""Irrigator CRUD + control routes."""

from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, status

from greenhouse_core.models import Irrigator
from greenhouse_core.schemas import (
    CreateIrrigatorRequest,
    IrrigatorActionResponse,
    IrrigatorListResponse,
    IrrigatorResponse,
    LogManualRequest,
    LogManualResponse,
    StartIrrigatorRequest,
    SuccessResponse,
    UpdateIrrigatorRequest,
)
from greenhouse_server.deps import (
    DeviceRegistryDep,
    HealthMonitorDep,
    NtfyNotifierDep,
    RepoDep,
    require_cluster,
    require_cluster_irrigator,
    require_irrigator,
)
from greenhouse_server.services.inventory import (
    DeviceIdExistsError,
    DeviceSpec,
    IrrigatorCapacity,
    IrrigatorExistsError,
    UnknownDeviceTypeError,
    create_irrigator,
    keep_masked_device_secrets,
    require_known_device_type,
)
from greenhouse_server.services.manual_control import (
    ManualActionError,
    ManualStart,
    manual_log,
    manual_start,
    manual_stop,
)

router = APIRouter(tags=["irrigators"])


@router.get("/irrigators", response_model=IrrigatorListResponse, summary="List irrigators across all clusters")
def list_all_irrigators(
    repo: RepoDep,
    cluster_id: Annotated[int | None, Query(description="Restrict results to a specific cluster")] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    cursor: Annotated[int | None, Query(description="Id cursor — return rows with id > cursor")] = None,
) -> IrrigatorListResponse:
    """List every irrigator across all clusters with optional cluster filter and cursor pagination.

    Args:
        cluster_id: Restrict to a single cluster.
        limit: Page size (default 100, max 500).
        cursor: Id-based cursor — pass the previous response's ``next_cursor``
            to fetch the next page.

    Returns:
        The page of irrigators plus a ``next_cursor`` (None when the page was
        not full and there are no more rows to fetch).
    """
    rows = repo.list_all_irrigators(filter_cluster_id=cluster_id, limit=limit, after_id=cursor)
    next_cursor = rows[-1].id if len(rows) == limit else None
    return IrrigatorListResponse(
        irrigators=[IrrigatorResponse.model_validate(r) for r in rows],
        next_cursor=next_cursor,
    )


@router.post(
    "/clusters/{cluster_id}/irrigator",
    response_model=IrrigatorResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Register the cluster's irrigator",
)
def add_irrigator(
    cluster_id: int, request: CreateIrrigatorRequest, repo: RepoDep, registry: DeviceRegistryDep
) -> Irrigator | None:
    """Register the Tuya irrigator for a cluster.

    A cluster has at most one irrigator (strict 0:1). Registering a second one
    is rejected.

    Args:
        cluster_id: Cluster the irrigator belongs to.
        request: Tuya device ID, irrigator name, type (the device model key,
            e.g. `rainpoint.ik10pw`),
            optional config dict, and optional `reservoir_l` /
            `flow_rate_l_per_min` capacity used for vacation rationing.

    Returns:
        The newly created irrigator.

    Raises:
        HTTPException: 404 if the cluster does not exist, 409 if the cluster
            already has an irrigator or the Tuya device ID is already
            registered, 422 if `type` is not a registered irrigator model key
            (the detail lists the known keys).
    """
    require_cluster(repo, cluster_id)
    try:
        irrigator_id = create_irrigator(
            repo,
            cluster_id,
            DeviceSpec(request.tuya_device_id, request.name, request.type, request.config or {}),
            registry=registry,
            capacity=IrrigatorCapacity(request.reservoir_l, request.flow_rate_l_per_min),
        )
    except UnknownDeviceTypeError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    except IrrigatorExistsError:
        raise HTTPException(status_code=409, detail="Cluster already has an irrigator") from None
    except DeviceIdExistsError:
        raise HTTPException(status_code=409, detail="Device ID already exists") from None
    repo.commit()
    return repo.get_irrigator(irrigator_id)


@router.get(
    "/clusters/{cluster_id}/irrigator",
    response_model=IrrigatorResponse,
    summary="Get the cluster's irrigator",
)
def get_irrigator(cluster_id: int, repo: RepoDep) -> Irrigator:
    """Fetch the cluster's single irrigator.

    Args:
        cluster_id: Cluster whose irrigator to fetch.

    Returns:
        The cluster's irrigator record (a stored `local_key` reads as `••••••••`).

    Raises:
        HTTPException: 404 if the cluster has no irrigator.
    """
    return require_cluster_irrigator(repo, cluster_id)


@router.put(
    "/clusters/{cluster_id}/irrigator",
    response_model=IrrigatorResponse,
    summary="Update the cluster's irrigator",
)
def update_irrigator(
    cluster_id: int, request: UpdateIrrigatorRequest, repo: RepoDep, registry: DeviceRegistryDep
) -> Irrigator | None:
    """Partially update the metadata of the cluster's irrigator.

    Only fields present in the request body are modified; omitted fields are
    left unchanged. An explicit `null` clears an optional field and is
    ignored for a required one; `config: null` clears the whole config,
    `local_key` included. A `config` object replaces the stored one; its
    `local_key` and `device_ip` are masked as `••••••••` in every response,
    and sending that mask back keeps the stored value.

    Args:
        cluster_id: Cluster whose irrigator to update.
        request: Fields to update — any subset of `name`, `type`, `config`,
            `reservoir_l`, and `flow_rate_l_per_min`.

    Returns:
        The updated irrigator (its `local_key` masked).

    Raises:
        HTTPException: 404 if the cluster has no irrigator, 422 if a changed
            `type` is not a registered irrigator model key.
    """
    irrigator = require_cluster_irrigator(repo, cluster_id)
    if request.type is not None:
        try:
            require_known_device_type(registry, "irrigator", request.type, stored=irrigator.type)
        except UnknownDeviceTypeError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
    fields = request.model_dump(exclude_unset=True)
    if fields.get("config"):
        fields["config"] = keep_masked_device_secrets(fields["config"], irrigator.config)
    updated = repo.update_irrigator(irrigator.id, **fields)
    repo.commit()
    return updated


@router.delete(
    "/clusters/{cluster_id}/irrigator",
    response_model=SuccessResponse,
    summary="Delete the cluster's irrigator",
)
def delete_irrigator(cluster_id: int, repo: RepoDep) -> SuccessResponse:
    """Delete the cluster's irrigator and all its historical events.

    This operation is irreversible.

    Args:
        cluster_id: Cluster whose irrigator to delete.

    Returns:
        `{"success": true}` on successful deletion.

    Raises:
        HTTPException: 404 if the cluster has no irrigator.
    """
    irrigator = require_cluster_irrigator(repo, cluster_id)
    repo.delete_irrigator(irrigator.id)
    repo.commit()
    return SuccessResponse(success=True)


@router.post("/irrigators/{irrigator_id}/start", response_model=IrrigatorActionResponse)
def start_irrigator(  # noqa: PLR0913 — one parameter per injected dependency: FastAPI reads them from the signature
    irrigator_id: int,
    request: StartIrrigatorRequest,
    *,
    repo: RepoDep,
    registry: DeviceRegistryDep,
    notifier: NtfyNotifierDep,
    health_monitor: HealthMonitorDep,
) -> IrrigatorActionResponse:
    """Manually start an irrigator through its device adapter.

    Side effects: actuates physical hardware, records a `start` irrigation
    event with `triggered_by="manual"` and arms the 30-min post-watering
    leak / stuck-valve check (as every real watering does). Bypasses the
    smart-decision engine, including an open leak hold, but not the
    device-health gate: an open no-water, rain or offline alarm refuses the
    start unless `force=true`, which overrides that gate only and logs a
    warning activity row.

    Args:
        irrigator_id: Irrigator to actuate.
        request: Optional `minutes` for run duration and `force`.

    Returns:
        `success=True` and the adapter's start message.

    Raises:
        HTTPException: 404 if the irrigator is unknown, 422 if `minutes`
            is below 1, 409 if the device health blocks the start (without
            `force`), the cluster daily cap or max-events-per-day
            limit would be exceeded or the global dry run (`dry_run_global`
            preference) is on — the dry-run refusal is logged and no pump starts, 503
            if Tuya credentials are missing or the irrigator model has no
            adapter, 502 if the device fails to start, 500 if the start could
            not be recorded (the irrigator is stopped again).
    """
    irrigator = require_irrigator(repo, irrigator_id)
    run = ManualStart(request.minutes, via="API", force=request.force)
    try:
        output = manual_start(repo, registry, notifier, irrigator, run, health_monitor=health_monitor)
    except ManualActionError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from None
    return IrrigatorActionResponse(success=True, message=output)


@router.post("/irrigators/{irrigator_id}/stop", response_model=IrrigatorActionResponse)
def stop_irrigator(
    irrigator_id: int, repo: RepoDep, registry: DeviceRegistryDep, notifier: NtfyNotifierDep
) -> IrrigatorActionResponse:
    """Manually stop a running irrigator through its device adapter.

    Side effects: actuates physical hardware and records a `stop` irrigation
    event with `triggered_by="manual"` (the same action automatic and
    emergency stops record).

    Args:
        irrigator_id: Irrigator to stop.

    Returns:
        `success=True` and the adapter's stop message.

    Raises:
        HTTPException: 404 if the irrigator is unknown, 503 if Tuya
            credentials are missing or the irrigator model has no adapter,
            502 if the device fails to stop.
    """
    irrigator = require_irrigator(repo, irrigator_id)
    try:
        output = manual_stop(repo, registry, notifier, irrigator, via="API")
    except ManualActionError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from None
    return IrrigatorActionResponse(success=True, message=output)


@router.post("/irrigators/{irrigator_id}/log-manual", response_model=LogManualResponse)
def log_manual(
    irrigator_id: int, request: LogManualRequest, repo: RepoDep, notifier: NtfyNotifierDep
) -> LogManualResponse:
    """Record a manually executed irrigation that did not go through the API.

    Useful when the user watered by hand but wants the learning engine and
    history to know about it. No hardware is actuated.

    Args:
        irrigator_id: Irrigator the manual run is attributed to.
        request: Duration in minutes plus optional notes.

    Returns:
        `success=True` and the id of the recorded irrigation event.

    Raises:
        HTTPException: 404 if the irrigator is unknown, 409 if the cluster
            daily cap or max-events-per-day limit would be exceeded.
    """
    irrigator = require_irrigator(repo, irrigator_id)
    try:
        event_id = manual_log(repo, notifier, irrigator, request.minutes, request.notes)
    except ManualActionError as e:
        raise HTTPException(status_code=e.status_code, detail=e.detail) from None
    return LogManualResponse(success=True, event_id=event_id)
