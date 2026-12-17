"""Tests of the oidc auth mode: config, the OAuth protected-resource behaviour
over HTTP, and running the tools as the signed-in user."""

import asyncio
import functools

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from fastmcp.server.auth import RemoteAuthProvider
from fastmcp.server.auth.providers.jwt import JWTVerifier, RSAKeyPair
from glanos_anonymization.tool import GlanosAnonymizationTools
from mcp.server.auth.provider import AccessToken
from starlette.testclient import TestClient

from glanosmcp import server

ISSUER = "https://login.example.com/tenant-1/v2.0"
AUDIENCE = "api://glanos-anonymization"
SCOPE = "mcp-access"
PUBLIC_URL = "https://anonymization.customer.example"
API_URL = "http://anonymization-api:8080"

ENV = {
    "GLANOS_BASE_URL": API_URL,
    "MCP_PUBLIC_URL": PUBLIC_URL,
    "OIDC_ISSUER": ISSUER,
    "OIDC_JWKS_URI": "https://login.example.com/tenant-1/discovery/v2.0/keys",
    "OIDC_AUDIENCE": AUDIENCE,
    "OIDC_REQUIRED_SCOPES": SCOPE,
}

MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "1"},
    },
}


@pytest.fixture(scope="module")
def key_pair() -> RSAKeyPair:
    return RSAKeyPair.generate()


@pytest.fixture
def http(key_pair):
    """The oidc server over HTTP, verifying tokens with the test key instead of a JWKS URL."""
    config = server.OidcConfig.from_env(ENV)
    verifier = JWTVerifier(
        public_key=key_pair.public_key,
        issuer=config.issuer,
        audience=config.audience,
        required_scopes=config.required_scopes,
    )
    auth = RemoteAuthProvider(
        token_verifier=verifier,
        authorization_servers=[config.authorization_server],
        base_url=config.public_url,
        scopes_supported=config.scopes_supported,
    )
    app = server.create_server(config, auth=auth).http_app(path="/mcp")
    with TestClient(app, base_url=PUBLIC_URL) as client:
        yield client


def _token(key_pair: RSAKeyPair, **overrides) -> str:
    claims = {"issuer": ISSUER, "audience": AUDIENCE, "scopes": [SCOPE], "subject": "user-1"}
    claims.update(overrides)
    return key_pair.create_token(**claims)


def _initialize(http: TestClient, token: str | None):
    headers = dict(MCP_HEADERS)
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    return http.post("/mcp", json=INITIALIZE, headers=headers)


# --- config -------------------------------------------------------------------


def test_config_lists_every_missing_variable():
    with pytest.raises(SystemExit, match="GLANOS_BASE_URL, MCP_PUBLIC_URL, OIDC_ISSUER"):
        server.OidcConfig.from_env({"OIDC_JWKS_URI": "x", "OIDC_AUDIENCE": "y"})


def test_config_defaults_and_lists():
    config = server.OidcConfig.from_env({**ENV, "OIDC_AUDIENCE": "a, b", "OIDC_REQUIRED_SCOPES": ""})

    assert config.audience == ["a", "b"]
    assert config.required_scopes == []
    assert config.scopes_supported == []
    assert config.authorization_server == ISSUER


def test_config_advertised_scopes_can_differ_from_required():
    config = server.OidcConfig.from_env({**ENV, "OIDC_SCOPES_SUPPORTED": f"{AUDIENCE}/{SCOPE}"})

    assert config.required_scopes == [SCOPE]
    assert config.scopes_supported == [f"{AUDIENCE}/{SCOPE}"]


# --- OAuth protected resource over HTTP ---------------------------------------


def test_protected_resource_metadata_points_to_the_identity_provider(http):
    response = http.get("/.well-known/oauth-protected-resource/mcp")

    assert response.status_code == 200
    metadata = response.json()
    assert metadata["resource"] == f"{PUBLIC_URL}/mcp"
    assert metadata["authorization_servers"] == [ISSUER]
    assert metadata["scopes_supported"] == [SCOPE]


def test_request_without_token_gets_401_with_discovery_hint(http):
    response = _initialize(http, token=None)

    assert response.status_code == 401
    assert "/.well-known/oauth-protected-resource/mcp" in response.headers["www-authenticate"]


def test_valid_token_is_accepted(http, key_pair):
    assert _initialize(http, _token(key_pair)).status_code == 200


@pytest.mark.parametrize(
    "overrides",
    [
        {"audience": "api://some-other-app"},
        {"issuer": "https://login.example.com/other-tenant/v2.0"},
        {"scopes": ["something-else"]},
        {"expires_in_seconds": -60},
    ],
    ids=["wrong-audience", "wrong-issuer", "missing-scope", "expired"],
)
def test_invalid_token_is_rejected(http, key_pair, overrides):
    assert _initialize(http, _token(key_pair, **overrides)).status_code == 401


def test_token_signed_by_another_key_is_rejected(http):
    assert _initialize(http, _token(RSAKeyPair.generate())).status_code == 401


# --- tools run as the signed-in user ------------------------------------------


def _tool_names(mcp) -> list[str]:
    async def run():
        async with Client(mcp) as client:
            return sorted(tool.name for tool in await client.list_tools())

    return asyncio.run(run())


def _call(name: str, arguments: dict):
    async def run():
        mcp = server.create_server(server.OidcConfig.from_env(ENV))
        async with Client(mcp) as client:
            return await client.call_tool(name, arguments)

    return asyncio.run(run())


def _user_token(monkeypatch, token: str = "user-access-token") -> None:
    monkeypatch.setattr(
        server,
        "get_access_token",
        lambda: AccessToken(token=token, client_id="mcp-client", scopes=[SCOPE]),
    )


def test_tool_call_without_access_token_is_rejected(monkeypatch):
    monkeypatch.setattr(server, "get_access_token", lambda: None)

    with pytest.raises(ToolError, match="Not signed in"):
        _call("fetch", {"fetch_key": "key-1"})


def test_tool_call_uses_the_users_token_and_the_fixed_api(monkeypatch):
    seen = []

    @functools.wraps(GlanosAnonymizationTools.fetch)  # keeps the tool schema
    def fetch(self, *args, **kwargs):
        seen.append((self.client.base_url, self.client.token, self.client.client.headers.get("authorization")))
        return {"text": "PERSON1"}

    monkeypatch.setattr(GlanosAnonymizationTools, "fetch", fetch)
    _user_token(monkeypatch)

    result = _call("fetch", {"fetch_key": "key-1"})

    assert seen == [(API_URL, "", "Bearer user-access-token")]
    assert result.structured_content == {"text": "PERSON1"}


def test_each_call_gets_its_own_closed_client(monkeypatch):
    instances = []

    @functools.wraps(GlanosAnonymizationTools.fetch)  # keeps the tool schema
    def fetch(self, *args, **kwargs):
        instances.append(self)
        return {"text": "PERSON1"}

    monkeypatch.setattr(GlanosAnonymizationTools, "fetch", fetch)
    _user_token(monkeypatch, "t")

    _call("fetch", {"fetch_key": "key-1"})
    _call("fetch", {"fetch_key": "key-1"})

    assert len(instances) == 2
    assert instances[0] is not instances[1]
    assert all(tools.client.client is None for tools in instances)  # closed after the call


def test_header_mode_ignores_oidc_settings():
    instructions = server.create_server().instructions
    assert "X-Glanos-Token" in instructions


# --- tool allowlist -------------------------------------------------------------


def test_oidc_mode_offers_only_anonymize_and_fetch_by_default():
    mcp = server.create_server(server.OidcConfig.from_env(ENV))

    assert _tool_names(mcp) == ["anonymize", "fetch"]
    assert "offers only these tools: anonymize, fetch" in mcp.instructions


def test_oidc_mode_allowed_tools_replace_the_default():
    mcp = server.create_server(server.OidcConfig.from_env(ENV), allowed_tools=["anonymize", "fetch", "deanonymize"])

    assert _tool_names(mcp) == ["anonymize", "deanonymize", "fetch"]


def test_tool_outside_the_allowlist_cannot_be_called(monkeypatch):
    _user_token(monkeypatch)

    with pytest.raises(ToolError, match="list_settings"):
        _call("list_settings", {})
