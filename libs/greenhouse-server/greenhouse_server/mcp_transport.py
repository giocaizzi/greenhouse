"""MCP server and its stateless Streamable HTTP transport, mounted at ``/mcp`` by ``app._mount_mcp``."""

from typing import TYPE_CHECKING

from fastapi import FastAPI, Request, Response
from fastmcp import FastMCP

from greenhouse_server.mcp_annotations import annotate_tool

if TYPE_CHECKING:
    from fastmcp.server.http import StarletteWithLifespan
    from starlette.types import ASGIApp, Receive, Scope, Send

MCP_INSTRUCTIONS = (
    "Smart plant irrigation system — manage clusters, plants, sensors, "
    "irrigators, configs; run smart-irrigation decisions; read history, "
    "stats, and learning reports."
)


def build_mcp(app: FastAPI, mcp_token: str | None) -> "tuple[FastMCP, StarletteWithLifespan]":
    """Build the MCP server from ``app``'s OpenAPI document and its transport app.

    Tool calls re-enter ``app`` in process; the inner client sends the configured MCP token (the
    caller's own ``Authorization`` and ``Cookie`` are never forwarded, and no other client header
    is), which ``require_user`` accepts as the ``mcp`` principal. Every option is explicit so a
    ``FASTMCP_*`` environment variable cannot change the security surface.
    """
    headers = {"Authorization": f"Bearer {mcp_token}"} if mcp_token else {}
    mcp = FastMCP.from_fastapi(
        app,
        name="greenhouse",
        instructions=MCP_INSTRUCTIONS,
        httpx_client_kwargs={"headers": headers},
        forward_client_headers=False,
        mcp_component_fn=annotate_tool,
        mask_error_details=False,
    )
    transport = mcp.http_app(path="/mcp", stateless_http=True, json_response=False, host_origin_protection=False)
    return mcp, transport


class _TransportResponse(Response):
    """A response that hands the raw ASGI call to the MCP transport."""

    def __init__(self, transport: "ASGIApp") -> None:
        super().__init__()  # FastAPI reads .background
        self._transport = transport

    async def __call__(self, scope: "Scope", receive: "Receive", send: "Send") -> None:
        """Delegate the whole ASGI exchange to the transport."""
        await self._transport(scope, receive, send)


async def handle_mcp_streamable_http(request: Request) -> Response:
    """Pass a request that cleared `require_mcp_token` to the MCP transport."""
    return _TransportResponse(request.app.state.mcp_http)
