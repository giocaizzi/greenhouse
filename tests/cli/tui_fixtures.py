"""Seed a realistic greenhouse into the stubbed server app for TUI tests.

The TUI is exercised end-to-end against the real FastAPI app (in-memory
SQLite, fake devices — see ``tests/server/conftest.py``) so every client
method it calls is checked against the live route and response schema, not
against hand-written mocks.
"""

from __future__ import annotations

import math
import threading
import time
from dataclasses import dataclass
from http import HTTPStatus
from typing import TYPE_CHECKING, TypedDict, Unpack, cast
from urllib.parse import urlencode

from sqlalchemy.orm import Session

from greenhouse_cli.client import IrrigationClient
from greenhouse_core.models import ActivitySource, EntityType, IrrigationEvent, SensorReading
from greenhouse_core.repository import IrrigationRepository

if TYPE_CHECKING:
    from collections.abc import Callable

    import httpx
    import httpx2
    from fastapi.testclient import TestClient
    from sqlalchemy.engine import Engine

    from greenhouse_cli._client.transport import RequestOptions

# One recorded TUI request: (method, path, json body, query params).
RequestLog = tuple[str, str, object, object]
PlantSeed = tuple[str, str, float | None]  # (species, category, latest soil moisture or no probe)


class ClusterSeed(TypedDict):
    """One seeded cluster: its API fields, its plants and whether it has a pump."""

    name: str
    environment: str
    location: str | None
    plants: list[PlantSeed]
    irrigator: bool


CLUSTERS: list[ClusterSeed] = [
    {
        "name": "Living Room",
        "environment": "indoor",
        "location": "north window",
        "plants": [
            ("Monstera deliciosa", "tropical", 58.0),
            ("Nephrolepis exaltata", "fern", 38.0),
        ],
        "irrigator": True,
    },
    {
        "name": "Balcony",
        "environment": "outdoor",
        "location": None,
        "plants": [("Citrus limon", "fruit_tree", 22.0)],
        "irrigator": True,
    },
    {
        "name": "Desk",
        "environment": "indoor",
        "location": "office",
        "plants": [("Echeveria elegans", "succulent", 80.0), ("Opuntia microdasys", "cacti", None)],
        "irrigator": False,
    },
]


def _reading_series(sensor_id: int, target: float, now: int, hours: int = 48) -> list[SensorReading]:
    """A sawtooth drying curve ending at ``target`` with a watering bump every ~16h."""
    rows: list[SensorReading] = []
    for i in range(hours * 2):
        ts = now - (hours * 2 - i) * 1800
        phase = (i % 32) / 32
        moisture = target + 12 * (1 - phase) - 6 + math.sin(i / 3) * 1.5
        rows.append(
            SensorReading(
                sensor_id=sensor_id,
                timestamp=ts,
                soil_moisture=round(max(0.0, min(100.0, moisture)), 1),
                temperature=round(21 + 3 * math.sin(i / 8), 1),
                env_humidity=round(55 + 10 * math.cos(i / 10), 1),
                light=int(max(0, 4000 * math.sin(math.pi * ((ts // 3600) % 24) / 24))),
                battery_state="high",
                water_warning=False,
            )
        )
    # Pin the latest reading exactly at the target so moods are predictable.
    rows[-1].soil_moisture = target
    rows[-1].timestamp = now - 300
    return rows


def seed_greenhouse(http: TestClient, engine: Engine) -> None:
    """Create clusters, plants, sensors, irrigators, readings, events, alerts, activity."""
    now = int(time.time())
    with Session(engine) as session:
        seeder = _Seeder(http, session, now)
        for c_idx, cluster in enumerate(CLUSTERS, start=1):
            resp = http.post(
                "/api/v1/clusters",
                json={"name": cluster["name"], "environment": cluster["environment"], "location": cluster["location"]},
            )
            assert resp.status_code == HTTPStatus.CREATED, resp.text
            cid = resp.json()["id"]
            seeder.add_plants(cid, cluster["plants"])
            if cluster["irrigator"]:
                pump = {
                    "tuya_device_id": f"fake_irrigator_{c_idx:03d}",
                    "name": f"{cluster['name']} pump",
                    "type": "rainpoint.ik10pw",
                }
                seeder.add_irrigator(cid, pump)
            http.put(
                f"/api/v1/clusters/{cid}/config", json={"mode": "smart", "duration_minutes": 3, "interval_hours": 12}
            )
        _seed_inbox(IrrigationRepository(session), now)
        session.commit()


@dataclass
class _Seeder:
    """The API client, the direct DB session and the clock one seeding run shares; numbers probes globally."""

    http: TestClient
    session: Session
    now: int
    sensor_no: int = 0

    def add_plants(self, cid: int, plants: list[PlantSeed]) -> None:
        """Add the cluster's plants, each with a probe and a reading series when it has a moisture level."""
        for species, category, moisture in plants:
            resp = self.http.post(
                f"/api/v1/clusters/{cid}/plants",
                json={"species": species, "category": category, "water_needs": "medium"},
            )
            assert resp.status_code == HTTPStatus.CREATED, resp.text
            pid = resp.json()["id"]
            if moisture is None:
                continue
            self.sensor_no += 1
            resp = self.http.post(
                f"/api/v1/clusters/{cid}/sensors",
                json={
                    "tuya_device_id": f"fake_sensor_{self.sensor_no:03d}",
                    "name": f"{species.split()[0]} probe",
                    "type": "tuya.tr301z",
                    "plant_id": pid,
                },
            )
            assert resp.status_code == HTTPStatus.CREATED, resp.text
            self.session.add_all(_reading_series(resp.json()["id"], moisture, self.now))

    def add_irrigator(self, cid: int, pump: dict[str, str]) -> None:
        """Add the cluster's pump with three past automatic runs."""
        resp = self.http.post(f"/api/v1/clusters/{cid}/irrigator", json=pump)
        assert resp.status_code == HTTPStatus.CREATED, resp.text
        iid = resp.json()["id"]
        for hours_ago in (40, 24, 8):
            self.session.add(
                IrrigationEvent(
                    irrigator_id=iid,
                    timestamp=self.now - hours_ago * 3600,
                    action="start",
                    duration_minutes=3,
                    triggered_by="auto",
                    notes=None,
                )
            )


def _seed_inbox(repo: IrrigationRepository, now: int) -> None:
    """Add the two open alerts and the three activity rows."""
    repo.upsert_alert(
        "leak:sensor:3",
        ActivitySource.LEAK,
        "leak_or_stuck_valve",
        "Possible leak on Balcony",
        "Moisture kept rising 30 min after the pump stopped.",
        severity="critical",
        entity_type=EntityType.SENSOR,
        entity_id=3,
        cluster_id=2,
    )
    repo.upsert_alert(
        "battery:sensor:1",
        ActivitySource.HEALTH,
        "battery_low",
        "Low battery: Monstera probe",
        "Replace the batteries soon.",
        severity="warning",
        entity_type=EntityType.SENSOR,
        entity_id=1,
        cluster_id=1,
    )
    for i, (severity, code, message) in enumerate(
        [
            ("info", "irrigation_started", "Living Room pump ran for 3 min"),
            ("warning", "sensor_stale", "Opuntia probe has not reported in 5h"),
            ("info", "sync_completed", "Synced 4 sensors, 12 new readings"),
        ]
    ):
        repo.add_activity_event(
            ActivitySource.IRRIGATION,
            EntityType.CLUSTER,
            code,
            message,
            entity_id=1,
            severity=severity,
            timestamp=now - i * 600,
        )


class _SharedHttp:
    """The fixture's one ``TestClient``, shared by every client (and every app) a test builds.

    The TUI closes its clients' ``http`` when it exits; closing the shared test
    transport would break the next app a test starts on it, so ``close`` is a no-op.
    """

    request: Callable[..., httpx2.Response]  # set by ``tui_client_factory``; otherwise forwarded

    def __init__(self, http: TestClient) -> None:
        self._http = http

    def __getattr__(self, name: str) -> object:
        return getattr(self._http, name)

    def close(self) -> None:
        """Leave the shared transport open (the fixture owns it)."""


def tui_client_factory(
    http: TestClient, log: list[RequestLog] | None = None
) -> Callable[[str | None], IrrigationClient]:
    """Build ``IrrigationClient`` instances whose transport is the in-process app.

    The TUI legitimately issues requests concurrently from worker threads. The
    stubbed test app runs every request on ONE in-memory SQLite connection
    (``StaticPool``), which cannot serve concurrent statements — it raises
    ``sqlite3.InterfaceError`` or hands one request another's rows. The real
    server (file SQLite, ``QueuePool``) gives each request its own connection,
    so requests are serialized here to model that isolation.

    When ``log`` is given, every request the TUI makes is appended to it as
    ``(method, path, json_body, params)`` so tests can assert exact API calls.
    """
    lock = _app_locks.setdefault(id(http), threading.Lock())

    def factory(token: str | None) -> IrrigationClient:
        client = IrrigationClient(base_url="http://testserver", token=token or "")
        client.http.close()  # replaced by the shared in-process transport
        shared = _SharedHttp(http)
        original = http.request  # every request (JSON and the CSV export) goes through http.request

        def serialized(method: str, path: str, **kwargs: Unpack[RequestOptions]) -> httpx2.Response:
            if log is not None:
                log.append((method, path, kwargs.get("json"), kwargs.get("params")))
            with lock:
                response: httpx2.Response = original(method, path, **kwargs)
                return response

        shared.request = serialized
        client.http = cast("httpx.Client", shared)  # the proxy stands in for the client's own httpx.Client
        return client

    return factory


_app_locks: dict[int, threading.Lock] = {}


def writes(log: list[RequestLog]) -> list[tuple[str, str, object]]:
    """Only the mutating requests from a recorded log (drops GETs); non-empty query params ride on the path."""
    return [
        (m, f"{p}?{urlencode(cast('dict[str, str]', params))}" if params else p, body)
        for m, p, body, params in log
        if m != "GET"
    ]
