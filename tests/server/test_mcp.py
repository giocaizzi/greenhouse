"""Smoke tests for the MCP interface mounted at /mcp."""

import ast
import asyncio
from http import HTTPStatus
from pathlib import Path
from typing import Any

import httpx2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.tools import Tool
from fastmcp.utilities.asgi_transport import StreamingASGITransport, run_asgi_lifespan
from mcp import MCPError
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool
from starlette.routing import Mount, Route

from fake_devices import FakeIrrigatorAdapter, FakeSensorAdapter
from greenhouse_core.devices import DeviceRegistry
from greenhouse_server.app import create_app
from greenhouse_server.config import Settings
from greenhouse_server.deps import get_device_gateway, get_device_registry
from greenhouse_server.mcp_annotations import TOOL_TITLES
from server.conftest import TEST_ADMIN_PASSWORD, TEST_AUTH_SECRET, TEST_MCP_TOKEN, app_of

MAX_TOOL_NAME_LENGTH = 64  # Claude.ai connectors reject longer tool names
FASTMCP_NAME_LIMIT = 56  # FastMCP truncates a longer operationId, which would silently rename the tool


def _tools(app: FastAPI) -> list[Tool]:
    """The tools the ``FastMCP`` server publishes."""
    return asyncio.run(app.state.mcp.list_tools())


def _operations(app: FastAPI) -> dict[str, tuple[str, str]]:
    """Map each OpenAPI operationId to its (lower-case HTTP method, path)."""
    return {
        op["operationId"]: (method, path)
        for path, item in app.openapi()["paths"].items()
        for method, op in item.items()
    }


def test_mcp_endpoint_is_mounted(app: FastAPI) -> None:
    """The MCP server must be mounted at /mcp."""
    paths = [route.path for route in app.routes if isinstance(route, Mount | Route)]
    assert any(path.startswith("/mcp") for path in paths), f"/mcp not found in routes: {paths}"


def test_mcp_does_not_leak_web_routes(app: FastAPI) -> None:
    """Web routes must stay out of the OpenAPI schema (and therefore out of MCP tools)."""
    schema = app.openapi()
    paths = list(schema.get("paths", {}).keys())
    assert paths, "OpenAPI schema unexpectedly empty"
    assert all(p.startswith("/api/v1") for p in paths), (
        f"Non-API paths leaked into the OpenAPI schema (would become MCP tools): {paths}"
    )


def test_mcp_exposes_every_api_operation_as_a_tool(app: FastAPI) -> None:
    """Every /api/v1 operation surfaces as exactly one MCP tool with an input schema."""
    tools = _tools(app)
    names = [tool.name for tool in tools]
    operations = set(_operations(app))
    assert len(names) == len(set(names)), "duplicate MCP tool names"
    assert set(names) == operations, (
        f"MCP tool coverage drifted from the OpenAPI schema:\n"
        f"  in schema, not in MCP: {operations - set(names)}\n"
        f"  in MCP, not in schema: {set(names) - operations}"
    )
    for tool in tools:
        assert tool.parameters is not None, f"MCP tool {tool.name} has no input schema"


def test_mcp_tool_names_fit_within_the_limits(app: FastAPI) -> None:
    """Every operationId is a tool name, within FastMCP's 56-character cut and Claude.ai's 64.

    Claude.ai connectors enforce a hard 64-char limit on tool names and reject the entire
    tools/list when any name exceeds it. FastMCP truncates a name past 56 characters (and cuts
    at ``__``), which would silently rename the tool, so an operationId that no longer equals its
    tool name fails here at CI time instead of shipping.
    """
    operations = _operations(app)
    names = {tool.name for tool in _tools(app)}
    too_long = [name for name in operations if len(name) > FASTMCP_NAME_LIMIT]
    assert not too_long, f"operationIds over {FASTMCP_NAME_LIMIT} characters would be truncated: {too_long}"
    assert FASTMCP_NAME_LIMIT <= MAX_TOOL_NAME_LENGTH
    assert names == set(operations), "a tool name differs from its operationId"


def test_mcp_every_tool_has_a_title_and_a_behaviour_hint(app: FastAPI) -> None:
    """Every tool carries its ``TOOL_TITLES`` title and a ``readOnlyHint`` or ``destructiveHint``.

    claude.ai groups connector tools and decides auto-approval from these; a tool
    without them falls back to the spec defaults (an untitled destructive write).
    FastMCP only logs an exception raised by the component hook, and fills a missing title
    from the tool name, so the title is compared with ``TOOL_TITLES`` rather than checked for
    presence.
    """
    tools = _tools(app)
    assert {tool.name for tool in tools} <= set(TOOL_TITLES), "a tool has no TOOL_TITLES entry"
    unannotated = [
        tool.name
        for tool in tools
        if tool.title != TOOL_TITLES[tool.name]
        or tool.annotations is None
        or tool.annotations.title != TOOL_TITLES[tool.name]
        or (tool.annotations.read_only_hint is None and tool.annotations.destructive_hint is None)
    ]
    assert not unannotated, "MCP tools missing a title or behaviour hint:\n  " + "\n  ".join(unannotated)


def test_mcp_tool_hints_follow_the_route_method(app: FastAPI) -> None:
    """GET tools are read-only, DELETE tools destructive, and no write claims to be read-only."""
    operations = _operations(app)
    for tool in _tools(app):
        method = operations[tool.name][0]
        hints = tool.annotations
        assert hints is not None, tool.name
        if method == "get":
            assert hints.read_only_hint is True, tool.name
        else:
            assert hints.read_only_hint is False, tool.name
        if method == "delete":
            assert hints.destructive_hint is True, tool.name


@pytest.mark.parametrize("name", ["irrigate", "check_all", "check_single", "start_irrigator", "bulk_stop_all"])
def test_mcp_actuating_posts_are_destructive(app: FastAPI, name: str) -> None:
    """POSTs that put water on plants or stop every irrigator always need the user's confirmation."""
    tool = next(t for t in _tools(app) if t.name == name)
    assert tool.annotations is not None
    assert tool.annotations.destructive_hint is True


def test_mcp_every_api_route_has_a_response_model(app: FastAPI) -> None:
    """Every /api/v1 endpoint declares a response_model, so its MCP tool has an ``outputSchema``.

    FastMCP builds a tool's ``outputSchema`` from the route's 2xx response model; routes that
    return raw dicts (no response_model) get none. CSV export (binary download) is exempt.

    This is the load-bearing assertion for the MCP interface: untyped routes
    produce MCP tools an LLM cannot reason about safely.
    """
    binary_exempt_paths = {"/api/v1/clusters/{cluster_id}/stats/export"}
    operations = _operations(app)

    untyped = [
        (tool.name, operations[tool.name][1])
        for tool in _tools(app)
        if operations[tool.name][1] not in binary_exempt_paths and not tool.output_schema
    ]

    assert not untyped, (
        "These MCP tools are missing a typed response schema (add response_model= to the route):\n  "
        + "\n  ".join(f"{name}  →  {path}" for name, path in untyped)
    )


def test_every_api_route_has_a_docstring() -> None:
    """Every `@router.*` endpoint must carry a docstring.

    FastMCP uses the route's docstring (and only it) as the MCP tool
    description an LLM sees when choosing tools — undocumented endpoints
    give the LLM only a function name to go on, which leads to wrong tool
    selection. This is enforced statically by walking the route source so
    that adding a new endpoint without a docstring breaks CI before it
    ever ships.
    """
    route_dir = Path(__file__).resolve().parents[2] / "libs/greenhouse-server/greenhouse_server/routes"
    missing = []
    for path in sorted(route_dir.glob("*.py")):
        if path.name == "__init__.py":
            continue
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            on_router = any(
                isinstance(d, ast.Call)
                and isinstance(d.func, ast.Attribute)
                and isinstance(d.func.value, ast.Name)
                and d.func.value.id == "router"
                for d in node.decorator_list
            )
            if on_router and not ast.get_docstring(node):
                missing.append(f"{path.name}::{node.name}")
    assert not missing, "API endpoints missing a docstring:\n  " + "\n  ".join(missing)


def test_mcp_request_bodies_carry_their_field_schemas(app: FastAPI) -> None:
    """Pydantic request-body fields appear in the MCP tool's inputSchema.

    Endpoints with a Pydantic request body must surface those fields in the MCP
    tool's inputSchema, so an LLM client knows the call shape.
    """
    operations = _operations(app)

    body_carrying_paths = {
        "/api/v1/clusters": "name",
        "/api/v1/clusters/{cluster_id}/plants": "species",
        "/api/v1/clusters/{cluster_id}/sensors": "tuya_device_id",
        "/api/v1/clusters/{cluster_id}/irrigator": "tuya_device_id",
        "/api/v1/clusters/{cluster_id}/config": "mode",
        "/api/v1/clusters/{cluster_id}/irrigate": "dry_run",
        "/api/v1/sync": "hours",
        "/api/v1/irrigators/{irrigator_id}/log-manual": "minutes",
    }

    by_path: dict[str, set[str]] = {}
    for tool in _tools(app):
        by_path.setdefault(operations[tool.name][1], set()).update(tool.parameters.get("properties", {}))

    for path, expected_field in body_carrying_paths.items():
        props = by_path.get(path, set())
        assert expected_field in props, (
            f"MCP tool for {path} missing request-body field {expected_field!r}; got {sorted(props)!r}"
        )


# --- /mcp bearer-token auth ---------------------------------------------------


_VALID_TOKEN = TEST_MCP_TOKEN


def _build_mcp_client(*, mcp_token: str | None) -> TestClient:
    """Build a TestClient bound to a fresh app configured with the given MCP token.

    Auth is fully wired (secret key + an admin bootstrap) so we can test how
    `require_user` behaves on the inner /api/v1 routes when the MCP transport's
    client sends the MCP bearer header — including the negative case where a
    JWT-decode failure must still return 401, not 503.
    """
    engine = create_engine("sqlite://", echo=False, connect_args={"check_same_thread": False}, poolclass=StaticPool)
    settings = Settings(
        db_url="sqlite://",
        enable_scheduler=False,
        mcp_token=mcp_token,
        auth_enabled=True,
        auth_secret_key=TEST_AUTH_SECRET,
        auth_admin_username="mcp-test-admin",
        auth_admin_password=TEST_ADMIN_PASSWORD,
    )
    application = create_app(settings, engine=engine)

    fake_irrigator = FakeIrrigatorAdapter()
    fake_sensor = FakeSensorAdapter()
    registry = DeviceRegistry()
    registry.register_irrigator("rainpoint.ik10pw", lambda: fake_irrigator)
    registry.register_sensor("tuya.tr301z", lambda: fake_sensor)
    application.dependency_overrides[get_device_registry] = lambda: registry
    application.dependency_overrides[get_device_gateway] = lambda: None

    return TestClient(application, raise_server_exceptions=False)


@pytest.fixture
def mcp_client_with_token() -> TestClient:
    """Client backed by an app with `mcp_token` set — the normal deployment path."""
    return _build_mcp_client(mcp_token=_VALID_TOKEN)


@pytest.fixture
def mcp_client_unconfigured() -> TestClient:
    """Client backed by an app with `mcp_token=None` — the fail-closed default."""
    return _build_mcp_client(mcp_token=None)


def test_mcp_rejects_request_without_authorization_header(mcp_client_with_token: TestClient) -> None:
    """Hitting /mcp without an Authorization header must 401, never pass through."""
    resp = mcp_client_with_token.get("/mcp")
    assert resp.status_code == HTTPStatus.UNAUTHORIZED, resp.text
    assert resp.json()["detail"] == "Invalid MCP token"


def test_mcp_rejects_request_with_wrong_token(mcp_client_with_token: TestClient) -> None:
    """A bearer token that doesn't match the configured value must 401."""
    resp = mcp_client_with_token.get("/mcp", headers={"Authorization": "Bearer not-the-right-token"})
    assert resp.status_code == HTTPStatus.UNAUTHORIZED, resp.text
    assert resp.json()["detail"] == "Invalid MCP token"


def test_mcp_accepts_request_with_correct_token(mcp_client_with_token: TestClient) -> None:
    """With the correct bearer token the MCP auth gate is transparent.

    With the correct bearer token, the auth gate is transparent — the request
    reaches the MCP transport (whose handling of a bare GET isn't auth's concern).
    We assert only that the response is not 401/503, i.e. auth did not block it.
    """
    resp = mcp_client_with_token.get("/mcp", headers={"Authorization": f"Bearer {_VALID_TOKEN}"})
    assert resp.status_code not in (HTTPStatus.UNAUTHORIZED, HTTPStatus.SERVICE_UNAVAILABLE), (
        f"Valid token was rejected by the auth layer (status={resp.status_code}): {resp.text}"
    )


def test_mcp_returns_503_when_token_setting_is_unset(mcp_client_unconfigured: TestClient) -> None:
    """With no MCP token configured, /mcp fails closed with 503.

    Fail-closed: with no MCP token configured, /mcp must NOT silently be open —
    every request, with or without an Authorization header, gets 503.
    """
    resp = mcp_client_unconfigured.get("/mcp")
    assert resp.status_code == HTTPStatus.SERVICE_UNAVAILABLE, resp.text
    assert resp.json()["detail"] == "MCP auth not configured"

    # Even with what would have been a valid token, an unconfigured server must 503.
    resp = mcp_client_unconfigured.get("/mcp", headers={"Authorization": f"Bearer {_VALID_TOKEN}"})
    assert resp.status_code == HTTPStatus.SERVICE_UNAVAILABLE, resp.text


# --- end-to-end tool invocation through the MCP transport --------------------
#
# Regression for the bug fixed in fix(auth): an MCP `tools/call` would 401 because the inner
# `/api/v1` call carries the static MCP token and `require_user` only knew how to decode JWTs.
# The schema-only tests above pass even when tools/call is broken, so these drive real tool
# calls: in process through the FastMCP server, and over HTTP through the `/mcp` auth gate in
# both protocol eras.


async def _call_in_process(app: FastAPI, tool_name: str) -> dict[str, object] | None:
    """Call ``tool_name`` on the FastMCP server in process (no HTTP, no outer gate)."""
    async with Client(app.state.mcp) as client:
        result = await client.call_tool(tool_name)
    payload: dict[str, object] | None = result.structured_content
    return payload


def test_mcp_tool_invocation_reaches_inner_endpoint(mcp_client_with_token: TestClient) -> None:
    """The inner /api/v1 call carries the configured MCP token and is served, not 401.

    Picks the `list_clusters` tool because it's a pure GET with no path/body
    params, so failure modes here are pinned to auth — not to argument
    marshalling. With an empty DB it must return an object with an empty ``clusters`` list.
    """
    app = app_of(mcp_client_with_token)
    assert asyncio.run(_call_in_process(app, "list_clusters")) == {"clusters": []}


def test_mcp_tool_invocation_runs_as_the_mcp_principal(mcp_client_with_token: TestClient) -> None:
    """The inner call is authenticated as the synthetic ``mcp`` principal (audit attribution)."""
    app = app_of(mcp_client_with_token)
    payload = asyncio.run(_call_in_process(app, "whoami"))
    assert payload is not None
    assert payload["username"] == "mcp"


async def _call_over_http(app: FastAPI, *, token: str, mode: str) -> dict[str, object] | None:
    """Call ``list_clusters`` through the ``/mcp`` route (auth gate, lifespan, transport)."""

    def client_factory(
        headers: dict[str, str] | None = None,
        timeout: httpx2.Timeout | None = None,
        auth: httpx2.Auth | None = None,
        **kwargs: Any,  # noqa: ANN401 — the SDK also passes client options such as follow_redirects
    ) -> httpx2.AsyncClient:
        return httpx2.AsyncClient(
            transport=StreamingASGITransport(app), headers=headers, timeout=timeout, auth=auth, **kwargs
        )

    transport = StreamableHttpTransport(url="http://testserver/mcp", auth=token, httpx_client_factory=client_factory)
    async with run_asgi_lifespan(app), Client(transport, mode=mode) as client:
        result = await client.call_tool("list_clusters")
    payload: dict[str, object] | None = result.structured_content
    return payload


@pytest.mark.parametrize("mode", ["2026-07-28", "legacy"])
def test_mcp_http_session_serves_a_tool_call_in_both_protocol_eras(
    mcp_client_with_token: TestClient, mode: str
) -> None:
    """A valid token completes a handshake and a tool call over HTTP, in the modern and legacy era."""
    app = app_of(mcp_client_with_token)
    assert asyncio.run(_call_over_http(app, token=_VALID_TOKEN, mode=mode)) == {"clusters": []}


def test_mcp_http_session_rejects_a_wrong_token(mcp_client_with_token: TestClient) -> None:
    """A wrong bearer never reaches the MCP transport: the client's connect fails."""
    app = app_of(mcp_client_with_token)
    with pytest.raises(MCPError):
        asyncio.run(_call_over_http(app, token="not-the-right-token", mode="2026-07-28"))  # noqa: S106 — fake token


def test_api_rejects_a_garbage_bearer_directly(mcp_client_with_token: TestClient) -> None:
    """A garbage bearer on /api/v1 still gets 401.

    A header that is neither a valid JWT nor the MCP token must 401 at `/api/v1` — the
    MCP-token short-circuit must not accidentally accept arbitrary bearers.
    """
    resp = mcp_client_with_token.get("/api/v1/clusters", headers={"Authorization": "Bearer not-the-real-token"})
    assert resp.status_code == HTTPStatus.UNAUTHORIZED, resp.text
