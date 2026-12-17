# GlanosMCP

> [!IMPORTANT]
> **License / Access Required**
>
> To use the Glanos anonymization.ai MCP server, you need a valid **API token** and **Base URL**.
>
> To obtain your credentials, please contact **license@glanos.de**.
>
> Once you have received your token and Base URL, you can proceed with the installation and usage instructions below.
> Further information can be found at https://www.glanos.de/anonymization-ai/

A multi-tenant MCP server, built with [FastMCP](https://gofastmcp.com), that
exposes the tools of the `glanos_anonymization.tool` module
(`GlanosAnonymizationTools`, library version 2.24+) as MCP tools. The tools are
taken from the library's `definitions()`, so new library tools show up here
automatically after a version bump.

The server has two modes, chosen with `GLANOS_AUTH_MODE`:

- **Header mode** (default): hosted centrally for several users, each with
  their own Glanos API token and base url.
- **OIDC mode**: runs next to one anonymization.ai installation and signs users
  in with its identity provider, for MCP clients that support OAuth (see
  [OIDC mode](#oidc-mode-one-customer-installation)).

In header mode, credentials are **not** configured server-side - every request
carries its own:

| Header | Required | Description |
|---|---|---|
| `X-Glanos-Token` | yes | The calling customer's Glanos API token |
| `X-Glanos-Base-Url` | yes | The calling customer's Glanos base url |

A request without both headers is rejected with a clear MCP tool error.

## Tools

| Tool | Purpose |
|---|---|
| `anonymize` | Anonymize a text or a document (`file_base64` + `file_name`: docx, pdf, pptx, xlsx, txt, html, ...). Returns the anonymized text/document and the `session` needed to restore it, or a `fetch_key` if the document is not ready yet |
| `anonymize_with_review` | Anonymize a text or document and send it for review in the Glanos dashboard (`assignee` or `assigned_group`). Returns a `fetch_key` |
| `fetch` | Collect a document that was not ready yet (or is in review) with its `fetch_key` |
| `deanonymize` | Restore a text/document with the `session` it was anonymized with |
| `list_settings`, `get_setting`, `add_setting`, `update_setting`, `remove_setting` | Manage stored anonymization settings (mode, excluded entity types, ...) |
| `add_session`, `get_session`, `extend_session`, `remove_session` | Sessions give the same placeholders across several `anonymize` calls and allow restoring with the session alone |

`MCP_ALLOWED_TOOLS` limits which of them are offered (see
[Configuration](#configuration-operator-side)). Without it, header mode offers
all of them and OIDC mode only `anonymize` and `fetch`, so a library upgrade
cannot add tools to an OIDC installation by itself.

The tools are stateless: sessions and settings live at Glanos and belong to the
customer's token (header mode) or the signed-in user (OIDC mode), so customers
are isolated from each other and this server keeps no per-customer state. In
header mode it only caches one HTTP client per `(token, base_url)`, evicted
after `GLANOS_TENANT_IDLE_SECONDS`. The library's
usage guide is delivered to MCP clients as the server `instructions`.

## Configuration (operator-side)

All of these apply uniformly to every tenant. Anonymization behavior (mode,
excluded fields, ...) is configured via stored settings
(`add_setting` / `settings_id`) or a session.

| Variable | Required | Description |
|---|---|---|
| `GLANOS_NO_SSL_VERIFY` | no | `true` to disable TLS verification |
| `GLANOS_TENANT_IDLE_SECONDS` | no | Header mode: how long an idle tenant's cached HTTP client is kept (default: 24h) |
| `GLANOS_ALLOWED_BASE_URLS` | no | Header mode: comma-separated base urls a request may send in `X-Glanos-Base-Url` (default: any). Set it, so the server cannot be made to call other addresses on its network |
| `MCP_TRANSPORT` | no | `http` (default) or `sse` |
| `MCP_HOST` | no | Bind host (default: `0.0.0.0`) |
| `MCP_PORT` | no | Bind port (default: `8000`) |
| `MCP_PATH` | no | URL path of the MCP endpoint (default: `/mcp`) |
| `MCP_ALLOWED_TOOLS` | no | Comma-separated tools to offer (default: all in header mode, `anonymize,fetch` in OIDC mode). An unknown name stops the server |

## OIDC mode (one customer installation)

With `GLANOS_AUTH_MODE=oidc` the server runs next to **one** anonymization.ai
installation and signs users in with that installation's identity provider
(e.g. Microsoft Entra ID) instead of the `X-Glanos-*` headers. It is an OAuth
protected resource: it serves `/.well-known/oauth-protected-resource<MCP_PATH>`,
answers requests without a valid token with `401` and a discovery hint, and
checks signature, issuer, audience, expiry and scopes of every token. Each tool
call then reaches `GLANOS_BASE_URL` with the user's token as
`Authorization: Bearer`, so the API applies that user's own permissions.
Only `anonymize` and `fetch` are offered unless `MCP_ALLOWED_TOOLS` says
otherwise.

For a step-by-step setup with Microsoft Entra ID, see [INSTALL-ENTRA.md](INSTALL-ENTRA.md).

| Variable | Required | Description |
|---|---|---|
| `GLANOS_AUTH_MODE` | yes | `oidc` (default `header`) |
| `GLANOS_BASE_URL` | yes | The installation's anonymization.ai API |
| `MCP_PUBLIC_URL` | yes | Public base URL of this server, without `MCP_PATH` |
| `OIDC_ISSUER` | yes | Expected `iss` of the access tokens |
| `OIDC_JWKS_URI` | yes | Signing keys of the identity provider |
| `OIDC_AUDIENCE` | yes | Expected `aud`, comma-separated if several |
| `OIDC_REQUIRED_SCOPES` | no | Scopes every token must carry, comma-separated |
| `OIDC_SCOPES_SUPPORTED` | no | Scopes advertised to clients (default: `OIDC_REQUIRED_SCOPES`) |
| `OIDC_AUTHORIZATION_SERVER` | no | Advertised authorization server (default: `OIDC_ISSUER`) |

Entra ID example (`TENANT_ID` and `APP_ID` of the installation's app registration):

```env
GLANOS_AUTH_MODE=oidc
GLANOS_BASE_URL=http://anonymization-api:8080
MCP_PUBLIC_URL=https://anonymization.customer.com
MCP_PATH=/mcp-oidc
OIDC_ISSUER=https://login.microsoftonline.com/TENANT_ID/v2.0
OIDC_JWKS_URI=https://login.microsoftonline.com/TENANT_ID/discovery/v2.0/keys
OIDC_AUDIENCE=APP_ID
OIDC_REQUIRED_SCOPES=access
OIDC_SCOPES_SUPPORTED=https://anonymization.customer.com/mcp-oidc/access
```

MCP clients ask Entra for a token for the server's address
(`MCP_PUBLIC_URL` + `MCP_PATH`, here `https://anonymization.customer.com/mcp-oidc`).
Entra only issues it if that address is an **Application ID URI** of the app
registration, next to its `api://APP_ID`; otherwise the login fails with
`AADSTS9010010`. Add it to `identifierUris` in the app's manifest, or with the
Azure CLI, listing all of the app's URIs:

```bash
az ad app update --id APP_ID \
  --identifier-uris api://APP_ID https://anonymization.customer.com/mcp-oidc
```

The advertised scope then starts with that address, as in
`OIDC_SCOPES_SUPPORTED` above. The address must not end with `/`.

The issuer must match the token version: v2 tokens use the issuer above,
v1 tokens (the app registration's default unless
`requestedAccessTokenVersion` is `2`) use `https://sts.windows.net/TENANT_ID/`.

To run it next to the header-mode service, copy `oidc.env.example` to
`oidc.env`, fill it in and start `docker-compose.oidc.yml` as its own project:

```bash
docker compose -p glanosmcp-oidc -f docker-compose.oidc.yml up -d --build
```

It listens on `127.0.0.1:1996`. The reverse proxy must pass `MCP_PATH` and
`/.well-known/oauth-protected-resource<MCP_PATH>` to it **unchanged**; with
nginx, `proxy_pass` must not end with `/`:

```nginx
location = /mcp-oidc {
    proxy_http_version 1.1;
    proxy_buffering off;
    proxy_read_timeout 300s;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_pass http://127.0.0.1:1996;
}
location = /.well-known/oauth-protected-resource/mcp-oidc {
    proxy_set_header Host $host;
    proxy_pass http://127.0.0.1:1996;
}
```

The token is forwarded to the API unchanged, which assumes the MCP server and
the API are one OAuth resource: the audience configured here must be one the
API accepts.

## Run locally with uv

```bash
uv sync
uv run glanosmcp
```

With the default `http` transport, the server is reachable at
`http://localhost:8000/mcp`. In header mode, each client request must include
the `X-Glanos-Token` / `X-Glanos-Base-Url` headers.

## Run in Docker

```bash
docker build -t glanosmcp .
docker run --rm -p 1995:8000 glanosmcp
```

The server is then reachable at `http://localhost:1995/mcp`.

Or with docker-compose, in header mode (maps host port `1995` -> container
port `8000`, see `docker-compose.yml`; for OIDC mode see
`docker-compose.oidc.yml` above):

```bash
docker compose up -d --build
```

The server is then reachable at `http://localhost:1995/` (docker-compose sets
`MCP_PATH` to `/`). `-d` runs it in the background; drop it to see logs
directly, or use `docker compose logs -f` afterwards.


## Customer-side usage (header mode)

Customers point their MCP client at `https://<your-host>/mcp` and configure
it to send their own credentials as headers on every request, e.g. for a
client that supports custom headers in its MCP server config:

```json
{
  "mcpServers": {
    "glanos": {
      "url": "https://<your-host>/mcp",
      "headers": {
        "X-Glanos-Token": "<customer's Glanos token>",
        "X-Glanos-Base-Url": "<customer's Glanos base url>"
      }
    }
  }
}
```

Since the credentials travel as HTTP headers, serve the server over HTTPS
only. Requests without the headers are always rejected.

## License

See [LICENSE](LICENSE).
