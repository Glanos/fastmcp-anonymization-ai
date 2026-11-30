"""FastMCP server exposing the tools of glanos_anonymization.tool.GlanosAnonymizationTools
(anonymize, anonymize_with_review, fetch, deanonymize, settings and session
management) as MCP tools for multiple Glanos tenants.

This server is meant to be hosted for several users at once, each with
their own Glanos token and base url.

The tools are stateless: sessions and settings live on the Glanos side and
are bound to the customer's token, so this server keeps no per-customer
state. One GlanosAnonymizationTools instance is cached per (token, base_url)
pair only to reuse its HTTP connection; idle entries are evicted after
GLANOS_TENANT_IDLE_SECONDS.

The tools themselves are taken from GlanosAnonymizationTools.definitions(),
so new tools of the library show up here without code changes.

Configuration is read from environment variables (see README.md):
    GLANOS_NO_SSL_VERIFY        optional - "true" to disable TLS verification
    GLANOS_TENANT_IDLE_SECONDS  optional - default 86400 (24h)
    MCP_TRANSPORT                optional - http | sse (default: http)
    MCP_HOST                     optional - default 0.0.0.0
    MCP_PORT                     optional - default 8000
    MCP_PATH                     optional - URL path of the endpoint, default /mcp

Credentials are only ever taken from the request headers; there is no
server-side fallback, so a request without them is rejected.
"""

import functools
import os
import threading
import time
from collections.abc import Callable
from typing import Any

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_http_headers
from glanos_anonymization import GlanosAPIError, GlanosClientError
from glanos_anonymization.tool import GlanosAnonymizationTools

TOKEN_HEADER = "x-glanos-token"
BASE_URL_HEADER = "x-glanos-base-url"

DEFAULT_TENANT_IDLE_SECONDS = 24 * 60 * 60


def _no_ssl_verify() -> bool:
    return os.environ.get("GLANOS_NO_SSL_VERIFY", "").lower() in ("1", "true", "yes")


class TenantToolsCache:
    """Caches one GlanosAnonymizationTools instance per (token, base_url)
    pair. Thread-safe, since FastMCP runs sync tool functions in a thread
    pool and multiple tenants may call in concurrently."""

    def __init__(self, idle_seconds: int) -> None:
        self._idle_seconds = idle_seconds
        self._lock = threading.Lock()
        self._entries: dict[tuple[str, str], tuple[GlanosAnonymizationTools, float]] = {}

    def get(self, token: str, base_url: str) -> GlanosAnonymizationTools:
        key = (token, base_url)
        now = time.monotonic()

        with self._lock:
            self._evict_idle(now)

            entry = self._entries.get(key)
            if entry is not None:
                tools, _ = entry
                self._entries[key] = (tools, now)
                return tools

            tools = GlanosAnonymizationTools(
                token=token,
                base_url=base_url,
                no_ssl_verify=_no_ssl_verify(),
            )
            self._entries[key] = (tools, now)
            return tools

    def _evict_idle(self, now: float) -> None:
        stale_keys = [
            key for key, (_, last_used) in self._entries.items()
            if now - last_used > self._idle_seconds
        ]
        for key in stale_keys:
            tools, _ = self._entries.pop(key)
            tools.close()

    def close_all(self) -> None:
        with self._lock:
            for tools, _ in self._entries.values():
                tools.close()
            self._entries.clear()


_tenant_cache = TenantToolsCache(
    idle_seconds=int(os.environ.get("GLANOS_TENANT_IDLE_SECONDS", DEFAULT_TENANT_IDLE_SECONDS)),
)


def _resolve_tenant_tools() -> GlanosAnonymizationTools:
    headers = get_http_headers()
    token = headers.get(TOKEN_HEADER)
    base_url = headers.get(BASE_URL_HEADER)

    if not token or not base_url:
        raise ToolError(
            f"Missing Glanos credentials. Send the '{TOKEN_HEADER}' and "
            f"'{BASE_URL_HEADER}' HTTP headers with your request."
        )

    return _tenant_cache.get(token, base_url)


def _for_tenant(name: str, template: Callable[..., dict[str, Any]]) -> Callable[..., dict[str, Any]]:
    """Wrap a library tool method so that it runs on the calling tenant's
    GlanosAnonymizationTools instance. functools.wraps makes FastMCP derive
    the tool schema from the library method's signature."""

    @functools.wraps(template)
    def run(*args: Any, **kwargs: Any) -> dict[str, Any]:
        tools = _resolve_tenant_tools()
        try:
            return getattr(tools, name)(*args, **kwargs)
        except GlanosAPIError as exc:
            raise ToolError(f"HTTP {exc.status_code}: {exc.api_message or 'request failed'}") from exc
        except (GlanosClientError, ValueError) as exc:
            raise ToolError(str(exc)) from exc

    return run


def create_server() -> FastMCP:
    mcp = FastMCP(
        name="Glanos Anonymization",
        instructions=(
            "Every request must carry 'X-Glanos-Token' and 'X-Glanos-Base-Url' HTTP "
            "headers identifying the caller's Glanos tenant. Sessions and settings "
            "belong to that tenant.\n\n" + GlanosAnonymizationTools.usage_guide
        ),
    )

    # Only used to read the tool definitions; the constructor does no network
    # I/O and the credentials are never used.
    template = GlanosAnonymizationTools(token="template", base_url="https://template.invalid")
    try:
        for name, description, method in template.definitions():
            mcp.tool(name=name, description=description)(_for_tenant(name, method))
    finally:
        template.close()

    return mcp


def main() -> None:
    mcp = create_server()

    transport = os.environ.get("MCP_TRANSPORT", "http")
    if transport not in ("http", "sse"):
        raise SystemExit(f"Unsupported MCP_TRANSPORT '{transport}': use 'http' or 'sse'.")

    try:
        mcp.run(
            transport=transport,
            host=os.environ.get("MCP_HOST", "0.0.0.0"),
            port=int(os.environ.get("MCP_PORT", "8000")),
            path=os.environ.get("MCP_PATH", "/mcp"),
        )
    finally:
        _tenant_cache.close_all()


if __name__ == "__main__":
    main()
