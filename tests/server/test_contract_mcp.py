"""Characterization: the MCP tool surface published at ``/mcp``.

``FastMCP.from_fastapi`` derives the tools once, at mount time, from the app's OpenAPI
document and keeps the server on ``app.state.mcp`` (the transport app is
``app.state.mcp_http``):

- ``await mcp.list_tools()`` — the ``fastmcp`` tools; ``tool.to_mcp_tool()`` is the exact
  ``tools/list`` wire form (name = operationId = route function name, description = route
  docstring, ``inputSchema`` = path/query params + request body, ``outputSchema`` = the
  2xx ``response_model``, title and hints from ``mcp_annotations``);
- the method and path of each tool come from the OpenAPI document, by operationId.

The golden ``contracts/mcp_tools.json`` keeps the order FastMCP produces (within a path,
methods are grouped differently from the OpenAPI order). The bearer-token gate (401/503 +
detail strings + accept path) is pinned by ``tests/server/test_mcp.py``; this module adds
what that file leaves open: the exact JSON bodies across every mounted method, the
non-Bearer scheme, the ``WWW-Authenticate`` header on every 401, and that every read-only
tool's result conforms to its ``outputSchema``.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

import jsonschema
import pytest
from fastapi.testclient import TestClient
from fastmcp import Client

from golden import assert_golden, install_offline_weather
from server import test_contract_web_html as _web
from server.conftest import TEST_MCP_TOKEN, _make_stubbed_app

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from fastapi import FastAPI
    from fastmcp.tools import Tool
    from time_machine import Traveller

    from server.test_contract_web_html import MakeClient

# sha256 of the name-sorted, key-sorted ``exclude_none`` tool dump, first recorded at the
# original baseline (main @ a1b2622, hence "PHASE0"); re-recorded only by
# reviewed behavior-change commits (`fix(drift|consistency): …`) or description-only doc-contract
# commits (`docs(api): …`) that also regenerate the golden.
PHASE0_MCP_TOOLS_SHA256 = (
    "f50df6c390503b2ba7d977e39f33a37a4b83c650b57a97c7bd559d958ddaaea9"  # gitleaks:allow — content hash, not a secret
)

_TOKEN = TEST_MCP_TOKEN
MCP_TOOL_COUNT = 87  # one tool per /api/v1 operation
MIN_CONFORMANCE_CHECKS = 30  # the seeded greenhouse serves well over this many read-only tools


@pytest.fixture
def mcp_app(clean_env: Path) -> Iterator[FastAPI]:
    """An app with real auth and offline weather, for inspecting its MCP surface."""
    del clean_env  # requested only for its side effect
    application, engine = _make_stubbed_app(bypass_auth=False)
    install_offline_weather(application)
    yield application
    engine.dispose()


# Shared fixtures (pytest collects fixtures bound to module attributes).
make_client = _web.make_client
web_env = _web.web_env


def _list_tools(app: FastAPI) -> list[Tool]:
    return asyncio.run(app.state.mcp.list_tools())


def _tool_dumps(tools: list[Tool]) -> list[dict[str, Any]]:
    """The ``tools/list`` wire form of each tool (camelCase keys)."""
    return [t.to_mcp_tool().model_dump(mode="json", by_alias=True, exclude_none=True) for t in tools]


def _surface(app: FastAPI) -> dict[str, object]:
    mcp = app.state.mcp
    operations = {
        op["operationId"]: {"method": method, "path": path}
        for path, item in app.openapi()["paths"].items()
        for method, op in item.items()
    }
    tools = _list_tools(app)
    return {
        "server": {"name": mcp.name, "instructions": mcp.instructions},
        "tools": _tool_dumps(tools),
        "operation_map": {tool.name: operations[tool.name] for tool in tools},
    }


def test_mcp_surface_matches_golden(mcp_app: FastAPI) -> None:
    """Server metadata, every tool (name/description/inputSchema/outputSchema) and the method/path map."""
    text = json.dumps(_surface(mcp_app), indent=1, ensure_ascii=False) + "\n"
    assert_golden("contracts/mcp_tools.json", text)


def test_mcp_tools_match_phase0_baseline_fingerprint(mcp_app: FastAPI) -> None:
    """MCP tools match phase0 baseline fingerprint."""
    tools = sorted(_tool_dumps(_list_tools(mcp_app)), key=lambda t: t["name"])
    blob = json.dumps(tools, sort_keys=True, indent=1)
    assert hashlib.sha256(blob.encode()).hexdigest() == PHASE0_MCP_TOOLS_SHA256


def test_tools_list_over_the_protocol_serves_every_tool(mcp_app: FastAPI) -> None:
    """The protocol-level ``tools/list`` answer is the same set of tools, as wire dumps."""

    async def list_over_the_protocol() -> list[Any]:
        async with Client(mcp_app.state.mcp) as client:
            tools: list[Any] = await client.list_tools()
            return tools

    served = asyncio.run(list_over_the_protocol())
    assert len(served) == MCP_TOOL_COUNT
    by_name = {d["name"]: d for d in _tool_dumps(_list_tools(mcp_app))}
    assert {t.name for t in served} == set(by_name)
    for tool in served:
        assert tool.model_dump(mode="json", by_alias=True, exclude_none=True) == by_name[tool.name]


def test_tool_names_are_operation_ids_one_to_one(mcp_app: FastAPI) -> None:
    """Tool names are operation IDs one to one (order is FastMCP's, not OpenAPI's)."""
    op_ids = [op["operationId"] for item in mcp_app.openapi()["paths"].values() for op in item.values()]
    names = [t.name for t in _list_tools(mcp_app)]
    assert len(names) == MCP_TOOL_COUNT
    assert set(names) == set(op_ids)
    assert len(set(names)) == len(names)


def _sample_arguments(tool: Tool) -> dict[str, object]:
    """Arguments for a read-only call: id 1 for every required integer, a placeholder for any other."""
    properties = tool.parameters.get("properties", {})
    required = tool.parameters.get("required", [])
    return {name: 1 if properties[name].get("type") == "integer" else "x" for name in required}


def test_read_only_tool_results_conform_to_their_output_schema(make_client: MakeClient, web_env: Traveller) -> None:
    """Every read-only tool's structured result on the seeded greenhouse validates against its ``outputSchema``.

    The MCP SDK does not validate server output, so a response model that drifts from what
    the route returns would only surface in a strict client. Calls that the seed cannot
    serve (a 404 for a missing id) are tool errors and are skipped, but most tools must serve.
    """
    del web_env  # requested only for its side effect
    app, _ = make_client(mcp_token=_TOKEN)
    read_only = [t for t in _list_tools(app) if t.annotations is not None and t.annotations.read_only_hint]

    async def call_all() -> dict[str, dict[str, Any]]:
        served: dict[str, dict[str, Any]] = {}
        async with Client(app.state.mcp) as client:
            for tool in read_only:
                result = await client.call_tool(tool.name, _sample_arguments(tool), raise_on_error=False)
                if not result.is_error and result.structured_content is not None:
                    served[tool.name] = result.structured_content
        return served

    served = asyncio.run(call_all())
    checked = 0
    for tool in read_only:
        if tool.name in served and tool.output_schema:
            jsonschema.validate(served[tool.name], tool.output_schema)
            checked += 1
    assert checked >= MIN_CONFORMANCE_CHECKS, f"only {checked} read-only tools served a checkable result"


# --- auth gate: only what tests/server/test_mcp.py does not already pin ------


@pytest.fixture
def gated_client(clean_env: Path) -> Iterator[TestClient]:
    """A client on an app whose MCP endpoint requires the contract token."""
    del clean_env  # requested only for its side effect
    application, engine = _make_stubbed_app(bypass_auth=True, mcp_token=_TOKEN)
    install_offline_weather(application)
    yield TestClient(application, raise_server_exceptions=False)
    engine.dispose()


@pytest.fixture
def unconfigured_client(clean_env: Path) -> Iterator[TestClient]:
    """A client on an app with no MCP token configured (the endpoint fails closed)."""
    del clean_env  # requested only for its side effect
    application, engine = _make_stubbed_app(bypass_auth=True, mcp_token=None)
    install_offline_weather(application)
    yield TestClient(application, raise_server_exceptions=False)
    engine.dispose()


_BAD_HEADERS: dict[str, dict[str, str]] = {
    "missing": {},
    "wrong-token": {"Authorization": "Bearer not-the-token"},
    "basic-scheme": {"Authorization": f"Basic {_TOKEN}"},
    "empty-bearer": {"Authorization": "Bearer "},
}


@pytest.mark.parametrize("method", ["GET", "POST", "DELETE"])
@pytest.mark.parametrize("header_case", sorted(_BAD_HEADERS))
def test_mcp_401_carries_www_authenticate_header(gated_client: TestClient, method: str, header_case: str) -> None:
    """An MCP 401 carries ``WWW-Authenticate: Bearer`` through to the client.

    ``require_mcp_token`` raises 401 with ``WWW-Authenticate: Bearer`` and the JSON branch
    of the global HTTPException handler keeps ``exc.headers``, so the client receives it.
    """
    resp = gated_client.request(method, "/mcp", headers=_BAD_HEADERS[header_case])
    assert resp.status_code == HTTPStatus.UNAUTHORIZED
    assert resp.json() == {"detail": "Invalid MCP token"}
    assert resp.headers["content-type"] == "application/json"
    assert resp.headers["www-authenticate"] == "Bearer"


@pytest.mark.parametrize("method", ["GET", "POST", "DELETE"])
@pytest.mark.parametrize("headers", [{}, {"Authorization": f"Bearer {_TOKEN}"}])
def test_mcp_503_body_when_token_unset_on_every_method(
    unconfigured_client: TestClient, method: str, headers: dict[str, str]
) -> None:
    """MCP 503 body when token unset on every method."""
    resp = unconfigured_client.request(method, "/mcp", headers=headers)
    assert resp.status_code == HTTPStatus.SERVICE_UNAVAILABLE
    assert resp.json() == {"detail": "MCP auth not configured"}
    assert "www-authenticate" not in resp.headers
