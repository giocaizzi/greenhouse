"""Characterization tests for route branches that a consistency pass restructured.

Each test pins what a route does today on a line the server suite did not reach: the manual
``POST /sync`` commit, the chart-data 400/404 branches, ``create_app`` with an explicit plant-DB
path, and the stats endpoint on a cluster without an irrigator (fixed by D19: zero totals, not 500).
"""

from __future__ import annotations

from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool

import greenhouse_core
from greenhouse_server.app import create_app
from greenhouse_server.config import Settings
from greenhouse_server.deps import RepoDep, get_sync_service

if TYPE_CHECKING:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from greenhouse_core.repository import IrrigationRepository


class _RecordingSync:
    """Stand-in SyncService: writes one row through the request's repository, never commits."""

    def __init__(self, repo: IrrigationRepository) -> None:
        self._repo = repo
        self.hours: list[int] = []

    def sync_all_sensors(self, hours: int = 24) -> dict[str, object]:
        self.hours.append(hours)
        self._repo.add_cluster(name="written-by-sync")
        return {"total_synced": 3, "total_new": 2, "total_live": 1, "errors": ["sensor 9: boom"]}


def test_sync_route_commits_the_sync_writes_and_maps_the_stats(app: FastAPI, client: TestClient) -> None:
    """``POST /api/v1/sync`` passes ``hours``, commits what the sync wrote and returns the four counters."""
    calls: list[_RecordingSync] = []

    def _fake(repo: RepoDep) -> _RecordingSync:
        svc = _RecordingSync(repo)
        calls.append(svc)
        return svc

    app.dependency_overrides[get_sync_service] = _fake

    resp = client.post("/api/v1/sync", json={"hours": 6})

    assert resp.status_code == HTTPStatus.OK
    assert resp.json() == {"total_synced": 3, "total_new": 2, "total_live": 1, "errors": ["sensor 9: boom"]}
    assert [svc.hours for svc in calls] == [[6]]
    # A later request (fresh session) sees the row: the route committed it.
    assert [c["name"] for c in client.get("/api/v1/clusters").json()["clusters"]] == ["written-by-sync"]


def test_cluster_chart_data_unsupported_metric_is_400(client: TestClient) -> None:
    """Cluster chart data unsupported metric is 400."""
    resp = client.get("/api/v1/clusters/1/chart-data?metric=bogus")
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    assert resp.json() == {"detail": "Unsupported metric: bogus"}


def test_cluster_chart_data_unknown_cluster_is_404(client: TestClient) -> None:
    """Cluster chart data unknown cluster is 404."""
    resp = client.get("/api/v1/clusters/999/chart-data")
    assert resp.status_code == HTTPStatus.NOT_FOUND
    assert resp.json() == {"detail": "Cluster not found"}


def test_plant_chart_data_unknown_plant_is_404(client: TestClient) -> None:
    """Plant chart data unknown plant is 404."""
    resp = client.get("/api/v1/plants/999/chart-data")
    assert resp.status_code == HTTPStatus.NOT_FOUND
    assert resp.json() == {"detail": "Plant not found"}


@pytest.mark.usefixtures("clean_env")
def test_create_app_loads_the_plant_db_from_settings_path() -> None:
    """``Settings.plant_db_path`` set → ``app.state.plant_db`` reads that file."""
    bundled = Path(greenhouse_core.__file__).parent / "data" / "plant_database.json"
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    try:
        app = create_app(
            Settings(db_url="sqlite://", enable_scheduler=False, auth_enabled=False, plant_db_path=str(bundled)),
            engine=engine,
        )
        assert Path(app.state.plant_db.db_path) == bundled
    finally:
        engine.dispose()


def test_stats_without_irrigator_reports_zero_totals(client: TestClient) -> None:
    """D19 (was B-N2, HTTP 500): a cluster with no irrigator answers the documented shape, all zero."""
    cid = client.post("/api/v1/clusters", json={"name": "Sensors only"}).json()["id"]

    resp = client.get(f"/api/v1/clusters/{cid}/stats?days=3")

    assert resp.status_code == HTTPStatus.OK
    assert resp.json() == {
        "cluster_name": "Sensors only",
        "period_days": 3,
        "total_events": 0,
        "total_duration_minutes": 0,
        "avg_duration_minutes": 0.0,
        "frequency_per_day": 0.0,
        "events_by_type": {},
        "events_by_trigger": {},
    }
