"""FastMCP server exposing the tools of glanos_anonymization.tool.GlanosAnonymizationTools
(anonymize, anonymize_with_review, fetch, deanonymize, settings and session
management) as MCP tools.

The tools themselves are taken from GlanosAnonymizationTools.definitions(),
so new tools of the library show up here without code changes.

MCP_ALLOWED_TOOLS limits which tools are offered. An oidc installation offers
only anonymize and fetch unless configured otherwise, so a library upgrade
cannot add tools there by itself; an unknown tool name stops the server.

Two auth modes, chosen with GLANOS_AUTH_MODE:

header (default)
    Hosted for several Glanos tenants at once. Every request carries its own
    X-Glanos-Token / X-Glanos-Base-Url headers; there is no server-side
    fallback, so a request without them is rejected. GLANOS_ALLOWED_BASE_URLS
    restricts which base urls a request may name, so the server cannot be made
    to call other addresses (SSRF); without it every base url is accepted. One
    GlanosAnonymizationTools instance is cached per (token, base_url) pair
    only to reuse its HTTP connection; idle entries are evicted after
    GLANOS_TENANT_IDLE_SECONDS.

oidc
    Runs inside one customer installation, next to its anonymization.ai API,
    for MCP clients that sign users in with OAuth. The server
    is an OAuth protected resource (RFC 9728): it publishes its metadata,
    answers unauthenticated requests with 401 and accepts only JWT access
    tokens of the configured identity provider (signature, issuer, audience,
    expiry, scopes). The user's access token is then sent to the
    installation's API as "Authorization: Bearer", so the API applies that
    user's own permissions. This forwarding assumes the MCP server and the API
    are one OAuth resource: the token's audience must be one the API accepts.

Configuration is read from environment variables (see README.md):
    GLANOS_AUTH_MODE             optional - header | oidc (default: header)
    GLANOS_NO_SSL_VERIFY         optional - "true" to disable TLS verification
    GLANOS_TENANT_IDLE_SECONDS   optional - header mode, default 86400 (24h)
    GLANOS_ALLOWED_BASE_URLS     optional - header mode, comma-separated base urls a request
                                            may name (default: any)
    MCP_TRANSPORT                optional - http | sse (default: http)
    MCP_HOST                     optional - default 0.0.0.0
    MCP_PORT                     optional - default 8000
    MCP_PATH                     optional - URL path of the endpoint, default /mcp
    MCP_ALLOWED_TOOLS            optional - comma-separated tools to offer (default: all
                                            in header mode, anonymize,fetch in oidc mode)

  oidc mode only:
    GLANOS_BASE_URL              required - the installation's anonymization.ai API
    MCP_PUBLIC_URL               required - public base URL of this server, without MCP_PATH
    OIDC_ISSUER                  required - expected "iss" of the access tokens
    OIDC_JWKS_URI                required - signing keys of the identity provider
    OIDC_AUDIENCE                required - expected "aud", comma-separated if several
    OIDC_REQUIRED_SCOPES         optional - scopes every token must carry, comma-separated
    OIDC_SCOPES_SUPPORTED        optional - scopes advertised to clients, comma-separated
                                            (default: OIDC_REQUIRED_SCOPES)
    OIDC_AUTHORIZATION_SERVER    optional - advertised authorization server (default: OIDC_ISSUER)
"""

import dataclasses
import functools
import os
import threading
import time
from collections.abc import Callable, Collection, Mapping
from typing import Any

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.auth import AuthProvider, RemoteAuthProvider
from fastmcp.server.auth.providers.jwt import JWTVerifier
from fastmcp.server.dependencies import get_access_token, get_http_headers
from glanos_anonymization import GlanosAPIError, GlanosClientError
from glanos_anonymization.tool import GlanosAnonymizationTools

TOKEN_HEADER = "x-glanos-token"
BASE_URL_HEADER = "x-glanos-base-url"

AUTH_MODE_HEADER = "header"
AUTH_MODE_OIDC = "oidc"

DEFAULT_TENANT_IDLE_SECONDS = 24 * 60 * 60

# Tools an oidc installation offers when MCP_ALLOWED_TOOLS is not set
DEFAULT_OIDC_TOOLS = ("anonymize", "fetch")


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

    allowed = _allowed_base_urls()
    if allowed and base_url.rstrip("/") not in allowed:
        raise ToolError(f"The Glanos base url '{base_url}' is not allowed on this server.")

    return _tenant_cache.get(token, base_url)


def _allowed_base_urls() -> set[str]:
    """Exact matches only (a trailing slash aside): a prefix match would also let
    e.g. https://a.example.evil.com through for https://a.example."""
    return {url.rstrip("/") for url in _csv(os.environ.get("GLANOS_ALLOWED_BASE_URLS"))}


def _csv(value: str | None) -> list[str]:
    return [item.strip() for item in (value or "").split(",") if item.strip()]


@dataclasses.dataclass(frozen=True)
class OidcConfig:
    """Settings of the oidc auth mode; see the module docstring."""

    base_url: str
    public_url: str
    issuer: str
    jwks_uri: str
    audience: list[str]
    required_scopes: list[str]
    scopes_supported: list[str]
    authorization_server: str

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> "OidcConfig":
        required = ("GLANOS_BASE_URL", "MCP_PUBLIC_URL", "OIDC_ISSUER", "OIDC_JWKS_URI", "OIDC_AUDIENCE")
        missing = [name for name in required if not env.get(name)]
        if missing:
            raise SystemExit(f"GLANOS_AUTH_MODE=oidc needs these environment variables: {', '.join(missing)}")

        required_scopes = _csv(env.get("OIDC_REQUIRED_SCOPES"))
        return cls(
            base_url=env["GLANOS_BASE_URL"],
            public_url=env["MCP_PUBLIC_URL"],
            issuer=env["OIDC_ISSUER"],
            jwks_uri=env["OIDC_JWKS_URI"],
            audience=_csv(env["OIDC_AUDIENCE"]),
            required_scopes=required_scopes,
            scopes_supported=_csv(env.get("OIDC_SCOPES_SUPPORTED")) or required_scopes,
            authorization_server=env.get("OIDC_AUTHORIZATION_SERVER") or env["OIDC_ISSUER"],
        )

    def build_auth(self) -> AuthProvider:
        verifier = JWTVerifier(
            jwks_uri=self.jwks_uri,
            issuer=self.issuer,
            audience=self.audience,
            required_scopes=self.required_scopes or None,
        )
        return RemoteAuthProvider(
            token_verifier=verifier,
            authorization_servers=[self.authorization_server],
            base_url=self.public_url,
            scopes_supported=self.scopes_supported or None,
            resource_name="Glanos Anonymization",
        )


def _resolve_user_tools(base_url: str) -> GlanosAnonymizationTools:
    """oidc mode: tools that call the installation's API as the signed-in user.

    The FastMCP auth layer has already validated the token before any tool
    runs. A fresh instance per call keeps one user's Authorization header out
    of every other user's requests; the caller closes it.
    """
    access_token = get_access_token()
    if access_token is None:
        raise ToolError("Not signed in.")

    # The library sends its token as the ?token= query parameter. The API
    # checks an "Authorization: Bearer" header first, so the user's access
    # token goes there and the library token stays empty.
    tools = GlanosAnonymizationTools(token="", base_url=base_url, no_ssl_verify=_no_ssl_verify())
    tools.client.client.headers["Authorization"] = f"Bearer {access_token.token}"
    return tools


def _call_tool(tools: GlanosAnonymizationTools, name: str, args: tuple, kwargs: dict) -> dict[str, Any]:
    try:
        return getattr(tools, name)(*args, **kwargs)
    except GlanosAPIError as exc:
        raise ToolError(f"HTTP {exc.status_code}: {exc.api_message or 'request failed'}") from exc
    except (GlanosClientError, ValueError) as exc:
        raise ToolError(str(exc)) from exc


def _for_tenant(name: str, template: Callable[..., dict[str, Any]]) -> Callable[..., dict[str, Any]]:
    """header mode: wrap a library tool method so that it runs on the calling
    tenant's GlanosAnonymizationTools instance. functools.wraps makes FastMCP
    derive the tool schema from the library method's signature."""

    @functools.wraps(template)
    def run(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return _call_tool(_resolve_tenant_tools(), name, args, kwargs)

    return run


def _for_user(name: str, template: Callable[..., dict[str, Any]], base_url: str) -> Callable[..., dict[str, Any]]:
    """oidc mode: like _for_tenant, but runs as the signed-in user."""

    @functools.wraps(template)
    def run(*args: Any, **kwargs: Any) -> dict[str, Any]:
        tools = _resolve_user_tools(base_url)
        try:
            return _call_tool(tools, name, args, kwargs)
        finally:
            tools.close()

    return run


def create_server(
    oidc: OidcConfig | None = None,
    auth: AuthProvider | None = None,
    allowed_tools: Collection[str] | None = None,
) -> FastMCP:
    """header mode without `oidc`; oidc mode with an OidcConfig. `auth`
    replaces the provider built from the OidcConfig (used by the tests).
    `allowed_tools` limits the offered tools; by default header mode offers
    every library tool and oidc mode DEFAULT_OIDC_TOOLS."""
    # Only used to read the tool definitions; the constructor does no network
    # I/O and the credentials are never used.
    template = GlanosAnonymizationTools(token="template", base_url="https://template.invalid")
    try:
        definitions = template.definitions()
    finally:
        template.close()

    available = [name for name, _, _ in definitions]
    if allowed_tools is None:
        allowed_tools = available if oidc is None else DEFAULT_OIDC_TOOLS
    unknown = sorted(set(allowed_tools) - set(available))
    if unknown:
        raise SystemExit(
            f"MCP_ALLOWED_TOOLS names unknown tools: {', '.join(unknown)}. "
            f"Available: {', '.join(available)}"
        )
    offered = [name for name in available if name in allowed_tools]

    if oidc is None:
        instructions = (
            "Every request must carry 'X-Glanos-Token' and 'X-Glanos-Base-Url' HTTP "
            "headers identifying the caller's Glanos tenant. Sessions and settings "
            "belong to that tenant."
        )
    else:
        instructions = (
            "The tools run as the signed-in user. Sessions and settings belong to "
            "that user's Glanos account."
        )

    if len(offered) < len(available):
        # The usage guide describes every library tool
        instructions += (
            f" This server offers only these tools: {', '.join(offered)}. "
            "Skip any step of the guide below that needs another tool."
        )

    mcp = FastMCP(
        name="Glanos Anonymization",
        instructions=instructions + "\n\n" + GlanosAnonymizationTools.usage_guide,
        auth=(auth or oidc.build_auth()) if oidc is not None else None,
    )

    for name, description, method in definitions:
        if name not in offered:
            continue
        run = _for_tenant(name, method) if oidc is None else _for_user(name, method, oidc.base_url)
        mcp.tool(name=name, description=description)(run)

    return mcp


def main() -> None:
    auth_mode = os.environ.get("GLANOS_AUTH_MODE", AUTH_MODE_HEADER)
    allowed_tools = _csv(os.environ.get("MCP_ALLOWED_TOOLS")) or None
    if auth_mode == AUTH_MODE_HEADER:
        mcp = create_server(allowed_tools=allowed_tools)
    elif auth_mode == AUTH_MODE_OIDC:
        mcp = create_server(OidcConfig.from_env(), allowed_tools=allowed_tools)
    else:
        raise SystemExit(f"Unsupported GLANOS_AUTH_MODE '{auth_mode}': use 'header' or 'oidc'.")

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
