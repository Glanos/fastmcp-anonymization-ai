import asyncio

import httpx
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from glanos_anonymization import GlanosAPIError, GlanosClientError
from glanos_anonymization.tool import GlanosAnonymizationTools

from glanosmcp import server

HEADERS = {server.TOKEN_HEADER: "token-a", server.BASE_URL_HEADER: "https://a.example"}


def _library_tool_names() -> list[str]:
    tools = GlanosAnonymizationTools(token="t", base_url="https://t.invalid")
    try:
        return [name for name, _, _ in tools.definitions()]
    finally:
        tools.close()


def _call(name: str, arguments: dict):
    async def run():
        async with Client(server.create_server()) as client:
            return await client.call_tool(name, arguments)

    return asyncio.run(run())


class FakeTenantTools:
    """Stands in for a tenant's GlanosAnonymizationTools: records calls, or raises."""

    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.calls: list[tuple[str, dict]] = []

    def list_settings(self, **kwargs):
        self.calls.append(("list_settings", kwargs))
        if self.error is not None:
            raise self.error
        return {"items": [], "total": 0}


@pytest.fixture
def tenant(monkeypatch):
    """Sends the credential headers and routes every tool call to a FakeTenantTools."""
    fake = FakeTenantTools()
    requested: list[tuple[str, str]] = []

    def get(token, base_url):
        requested.append((token, base_url))
        return fake

    monkeypatch.setattr(server, "get_http_headers", lambda: dict(HEADERS))
    monkeypatch.setattr(server._tenant_cache, "get", get)
    fake.requested = requested
    return fake


def test_registers_every_library_tool():
    async def run():
        async with Client(server.create_server()) as client:
            return [tool.name for tool in await client.list_tools()]

    assert sorted(asyncio.run(run())) == sorted(_library_tool_names())


def test_instructions_contain_header_hint_and_usage_guide():
    instructions = server.create_server().instructions
    assert "X-Glanos-Token" in instructions
    assert "X-Glanos-Base-Url" in instructions
    assert GlanosAnonymizationTools.usage_guide in instructions
    assert "offers only" not in instructions


def test_allowed_tools_limit_header_mode_too():
    mcp = server.create_server(allowed_tools=["fetch", "anonymize"])

    async def run():
        async with Client(mcp) as client:
            return [tool.name for tool in await client.list_tools()]

    assert sorted(asyncio.run(run())) == ["anonymize", "fetch"]
    assert "offers only these tools: anonymize, fetch" in mcp.instructions


def test_unknown_allowed_tool_stops_the_server():
    with pytest.raises(SystemExit, match="unknown tools: anonymise"):
        server.create_server(allowed_tools=["anonymise", "fetch"])


def test_call_without_headers_is_rejected():
    # The in-memory client sends no HTTP headers
    with pytest.raises(ToolError, match="Missing Glanos credentials"):
        _call("list_settings", {})


def test_call_is_dispatched_to_the_tenant_from_the_headers(tenant):
    result = _call("list_settings", {"query": "Default", "limit": 5})

    assert tenant.requested == [("token-a", "https://a.example")]
    assert tenant.calls[0][0] == "list_settings"
    assert tenant.calls[0][1]["query"] == "Default"
    assert tenant.calls[0][1]["limit"] == 5
    assert result.structured_content == {"items": [], "total": 0}


def test_base_url_outside_the_allowlist_is_rejected(tenant, monkeypatch):
    monkeypatch.setenv("GLANOS_ALLOWED_BASE_URLS", "https://b.example")

    with pytest.raises(ToolError, match="'https://a.example' is not allowed"):
        _call("list_settings", {})
    assert tenant.requested == []


def test_base_url_on_the_allowlist_is_accepted(tenant, monkeypatch):
    # A trailing slash on either side does not matter
    monkeypatch.setenv("GLANOS_ALLOWED_BASE_URLS", "https://b.example, https://a.example/")

    _call("list_settings", {})
    assert tenant.requested == [("token-a", "https://a.example")]


def test_allowlist_needs_an_exact_match(tenant, monkeypatch):
    monkeypatch.setenv("GLANOS_ALLOWED_BASE_URLS", "https://a.example.evil.com,https://a.example/api")

    with pytest.raises(ToolError, match="not allowed"):
        _call("list_settings", {})


def test_api_error_becomes_tool_error_with_status(tenant):
    response = httpx.Response(
        404,
        json={"message": "setting not found"},
        request=httpx.Request("GET", "https://a.example"),
    )
    tenant.error = GlanosAPIError("not found", response=response)

    with pytest.raises(ToolError, match="HTTP 404: setting not found"):
        _call("list_settings", {})


def test_client_error_becomes_tool_error(tenant):
    tenant.error = GlanosClientError("something went wrong")

    with pytest.raises(ToolError, match="something went wrong"):
        _call("list_settings", {})


def test_cache_reuses_tools_per_tenant():
    cache = server.TenantToolsCache(idle_seconds=60)
    try:
        a = cache.get("token-a", "https://a.example")
        assert cache.get("token-a", "https://a.example") is a
        assert cache.get("token-b", "https://a.example") is not a
        assert cache.get("token-a", "https://b.example") is not a
    finally:
        cache.close_all()


def test_cache_evicts_and_closes_idle_tools(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(server.time, "monotonic", lambda: now[0])
    cache = server.TenantToolsCache(idle_seconds=60)
    try:
        old = cache.get("token-a", "https://a.example")
        now[0] += 61
        new = cache.get("token-a", "https://a.example")

        assert new is not old
        assert old.client.client is None  # closed
        assert new.client.client is not None
    finally:
        cache.close_all()


def test_close_all_closes_every_tenant():
    cache = server.TenantToolsCache(idle_seconds=60)
    a = cache.get("token-a", "https://a.example")
    b = cache.get("token-b", "https://b.example")

    cache.close_all()

    assert a.client.client is None
    assert b.client.client is None
