"""Remote mode: the NodeMaven LLM API tools over streamable HTTP.

For clients that connect to a hosted server instead of starting one. Each request carries
the caller's own API key in its Authorization header, as ``x-api-key <key>``,
``Bearer <key>`` or the key alone. The key is used for that request only: it is not stored,
not logged and not shared with other requests, and the server's own ``NODEMAVEN_APIKEY`` is
never used, so a request without a key cannot spend anyone else's credits.

Only ``llm_balance``, ``ask_llm`` and ``llm_results`` are served. The proxy, account and
Scraping Browser tools stay in the local (stdio) server.

    nodemaven-mcp remote --host 0.0.0.0 --port 8000 --allowed-host mcp.example.com

The server is stateless (no MCP session is kept between requests) and answers in JSON, so
it can run behind a load balancer as several copies. Put it behind HTTPS.
"""

from __future__ import annotations

import argparse
from typing import Any, Optional

from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import JSONResponse

from .server import READ_ONLY, WRITE, _version  # first: server registers products on import
from . import products  # noqa: I001

remote = MCPServer(
    name="nodemaven-llm",
    version=_version(),
    instructions=(
        "Ask ChatGPT and Gemini a question as a user in a chosen country, region or city "
        "sees it, through the NodeMaven LLM API, and get the answers with the sources they "
        "cite. ask_llm spends one credit per platform and location (refunded if that answer "
        "fails). llm_balance shows the credits left. llm_results fetches answers that were "
        "still pending and spends nothing."
    ),
)


def api_key(authorization: Optional[str]) -> Optional[str]:
    """The key from an Authorization header value: ``x-api-key <key>``, ``Bearer <key>`` or
    the key alone, which is what people paste when a client asks only for the header value."""
    if not authorization:
        return None
    parts = authorization.split()
    if parts and parts[0].lower() in ("x-api-key", "bearer"):
        parts = parts[1:]
    return parts[0] if len(parts) == 1 else None


async def _bind_key(ctx: Any, call_next: Any) -> Any:
    """Make this request's key, and only it, visible to the tools it calls."""
    headers = getattr(getattr(ctx, "request", None), "headers", None)
    key = api_key(headers.get("authorization") if headers is not None else None)
    remote_token = products.REMOTE.set(True)
    key_token = products.REQUEST_KEY.set(key)
    try:
        return await call_next(ctx)
    finally:
        products.REQUEST_KEY.reset(key_token)
        products.REMOTE.reset(remote_token)


remote.middleware.append(_bind_key)
for _tool, _title, _hints in (
    (products.llm_balance, "Check LLM API credits", READ_ONLY),
    (products.ask_llm, "Ask ChatGPT and Gemini", WRITE),
    (products.llm_results, "Get pending answers", READ_ONLY),
):
    # Clients read the title from either place.
    remote.tool(title=_title, annotations=_hints.model_copy(update={"title": _title}))(_tool)


@remote.custom_route("/health", methods=["GET"])
async def health(request: Request) -> JSONResponse:
    return JSONResponse({"status": "ok"})


def security(allowed_hosts: list[str]) -> Optional[TransportSecuritySettings]:
    """Host and Origin checks for the given public names; None leaves the SDK's default."""
    if not allowed_hosts:
        return None
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[h for name in allowed_hosts for h in (name, f"{name}:*")],
        allowed_origins=[f"https://{name}" for name in allowed_hosts],
    )


def app(path: str = "/mcp", allowed_hosts: Optional[list[str]] = None, host: str = "127.0.0.1"):
    """The ASGI app, for running under an ASGI server of your choice."""
    return remote.streamable_http_app(
        streamable_http_path=path,
        stateless_http=True,
        json_response=True,
        transport_security=security(allowed_hosts or []),
        host=host,
    )


def main(argv: Optional[list[str]] = None) -> None:
    parser = argparse.ArgumentParser(
        prog="nodemaven-mcp remote",
        description="Serve the NodeMaven LLM API tools over streamable HTTP; each request "
        "brings its own API key in the Authorization header.",
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--path", default="/mcp", help="MCP endpoint path (default /mcp)")
    parser.add_argument(
        "--allowed-host", action="append", default=[], metavar="NAME",
        help="public host name the server answers for (repeatable); turns on Host and "
        "Origin checks",
    )
    args = parser.parse_args(argv)
    remote.run(
        "streamable-http",
        host=args.host,
        port=args.port,
        streamable_http_path=args.path,
        stateless_http=True,
        json_response=True,
        transport_security=security(args.allowed_host),
    )
