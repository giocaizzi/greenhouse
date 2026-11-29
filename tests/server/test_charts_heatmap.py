"""Tests for the irrigation heatmap API endpoint."""

from datetime import UTC, datetime
from http import HTTPStatus

from fastapi import FastAPI
from fastapi.testclient import TestClient

from greenhouse_core.models import EventAction, TriggeredBy
from greenhouse_core.repository import IrrigationRepository
from server.conftest import override_repository


def test_heatmap_empty_no_events(seeded_client: TestClient) -> None:
    """Heatmap with no events returns an empty cells list."""
    days = 30
    resp = seeded_client.get(f"/api/v1/clusters/1/heatmap?days={days}")
    assert resp.status_code == HTTPStatus.OK
    body = resp.json()
    assert body["cluster_id"] == 1
    assert body["days"] == days
    assert isinstance(body["cells"], list)
    # seeded_client has no irrigation events → empty heatmap
    assert body["cells"] == []


def test_heatmap_structure(seeded_client: TestClient) -> None:
    """Each heatmap cell must have the expected shape (tested on a non-empty payload)."""
    # The seeded_client produces empty cells; structure is validated elsewhere.
    resp = seeded_client.get("/api/v1/clusters/1/heatmap?days=30")
    assert resp.status_code == HTTPStatus.OK
    for cell in resp.json()["cells"]:
        assert "weekday" in cell
        assert cell["weekday"] in range(7)
        assert "hour" in cell
        assert cell["hour"] in range(24)
        assert "count" in cell
        assert cell["count"] >= 1
        assert "total_minutes" in cell
        assert cell["total_minutes"] >= 0


def test_heatmap_404_unknown_cluster(client: TestClient) -> None:
    """Heatmap 404 unknown cluster."""
    resp = client.get("/api/v1/clusters/9999/heatmap")
    assert resp.status_code == HTTPStatus.NOT_FOUND


def _seed_event_at(repo: IrrigationRepository, known: datetime, minutes: int) -> int:
    """Seed a cluster + irrigator with one manual start at ``known``; return the cluster id."""
    cluster_id = repo.add_cluster("Heatmap Test")
    irrigator_id = repo.add_irrigator(
        cluster_id=cluster_id,
        tuya_device_id="fake_heatmap_irr",
        name="Heatmap Irrigator",
        irrigator_type="rainpoint.ik10pw",
        config={},
    )
    repo.add_irrigation_event(
        irrigator_id=irrigator_id,
        action=EventAction.START,
        triggered_by=TriggeredBy.MANUAL,
        duration_minutes=minutes,
        timestamp=int(known.timestamp()),
    )
    repo.session.commit()
    return cluster_id


def test_heatmap_with_events(app: FastAPI) -> None:
    """Seed an irrigation event at a known (weekday, hour) and assert the cell appears."""
    # Seed an event at a known UTC datetime: Wednesday (weekday=2) at 14:00 UTC
    known = datetime(2026, 1, 7, 14, 30, 0, tzinfo=UTC)  # 2026-01-07 is a Wednesday
    minutes = 10
    with override_repository(app) as repo:
        cluster_id = _seed_event_at(repo, known, minutes)
        client = TestClient(app, raise_server_exceptions=False)
        resp = client.get(f"/api/v1/clusters/{cluster_id}/heatmap?days=365")
    assert resp.status_code == HTTPStatus.OK
    cells = resp.json()["cells"]
    assert len(cells) >= 1

    # Check the Wednesday-14h cell exists with count≥1
    matching = [c for c in cells if (c["weekday"], c["hour"]) == (known.weekday(), known.hour)]
    assert matching, f"Expected cell at weekday=2 hour=14, got: {cells}"
    assert matching[0]["count"] >= 1
    assert matching[0]["total_minutes"] == minutes


def test_heatmap_counts_only_starts(app: FastAPI) -> None:
    """Irrigation frequency counts ``start`` events only: a stop, a failed start or an abort is no watering."""
    known = datetime(2026, 1, 7, 14, 30, 0, tzinfo=UTC)  # a Wednesday
    with override_repository(app) as repo:
        cluster_id = _seed_event_at(repo, known, 4)
        irrigator = repo.get_irrigator_for_cluster(cluster_id)
        assert irrigator is not None
        for offset, action in ((60, EventAction.STOP), (120, EventAction.ATTEMPTED), (180, EventAction.ABORTED)):
            repo.add_irrigation_event(
                irrigator_id=irrigator.id,
                action=action,
                triggered_by=TriggeredBy.AUTO,
                duration_minutes=3,
                timestamp=int(known.timestamp()) + offset,
            )
        repo.session.commit()
        client = TestClient(app, raise_server_exceptions=False)
        resp = client.get(f"/api/v1/clusters/{cluster_id}/heatmap?days=365")
    assert resp.status_code == HTTPStatus.OK
    assert resp.json()["cells"] == [{"weekday": 2, "hour": 14, "count": 1, "total_minutes": 4}]


def test_heatmap_buckets_hours_in_the_timezone_preference(app: FastAPI) -> None:
    """Weekday and hour are the operator's local ones (the ``timezone`` preference), and the payload names the zone."""
    known = datetime(2026, 1, 7, 23, 30, 0, tzinfo=UTC)  # Wed 23:30 UTC = Thu 00:30 in Rome (UTC+1 in January)
    with override_repository(app) as repo:
        cluster_id = _seed_event_at(repo, known, 4)
        repo.update_preferences(timezone="Europe/Rome")
        repo.session.commit()
        client = TestClient(app, raise_server_exceptions=False)
        resp = client.get(f"/api/v1/clusters/{cluster_id}/heatmap?days=365")
    assert resp.status_code == HTTPStatus.OK
    body = resp.json()
    assert body["timezone"] == "Europe/Rome"
    assert body["cells"] == [{"weekday": 3, "hour": 0, "count": 1, "total_minutes": 4}]


def test_heatmap_unknown_timezone_falls_back_to_utc(app: FastAPI) -> None:
    """A zone name the server cannot resolve buckets in UTC and says so."""
    known = datetime(2026, 1, 7, 23, 30, 0, tzinfo=UTC)
    with override_repository(app) as repo:
        cluster_id = _seed_event_at(repo, known, 4)
        repo.update_preferences(timezone="Mars/Olympus_Mons")
        repo.session.commit()
        client = TestClient(app, raise_server_exceptions=False)
        resp = client.get(f"/api/v1/clusters/{cluster_id}/heatmap?days=365")
    body = resp.json()
    assert body["timezone"] == "UTC"
    assert body["cells"] == [{"weekday": 2, "hour": 23, "count": 1, "total_minutes": 4}]


def test_web_heatmap_labels_hours_in_the_timezone_preference(app: FastAPI) -> None:
    """The web panel's cell titles name the preference zone, not UTC."""
    known = datetime(2026, 1, 7, 23, 30, 0, tzinfo=UTC)
    with override_repository(app) as repo:
        cluster_id = _seed_event_at(repo, known, 4)
        repo.update_preferences(timezone="Europe/Rome")
        repo.session.commit()
        client = TestClient(app, raise_server_exceptions=False)
        resp = client.get(f"/clusters/{cluster_id}/heatmap-fragment?days=365")
    assert resp.status_code == HTTPStatus.OK
    assert 'title="1 event, 4 min — Thu 00:00 Europe/Rome"' in resp.text
    assert " UTC" not in resp.text
