# Installation with Microsoft Entra ID

Step-by-step setup of GlanosMCP in OIDC mode for one anonymization.ai
installation that signs users in with Microsoft Entra ID, so that MCP clients
can use it with the user's own Microsoft login.

The MCP server runs next to the installation, behind its HTTPS reverse proxy.
MCP clients find the Entra login through the server, the user signs in, and
every tool call reaches the anonymization.ai API with that user's token and
permissions. Only `anonymize` and `fetch` are offered by default.

The examples below use these values; replace them with the installation's own:

| Example value | Meaning |
|---|---|
| `TENANT_ID` | Directory (tenant) ID of the Entra tenant |
| `APP_ID` | Application (client) ID of the installation's app registration (the one anonymization.ai signs in with) |
| `anonymization.customer.com` | Host name of the installation |
| `/mcp-oidc` | Path of the MCP server on that host |

Together they give the example MCP address
`https://anonymization.customer.com/mcp-oidc`, the URL MCP clients connect to.
Write it the same way everywhere, without a trailing `/`.

## Requirements

- An anonymization.ai installation that already signs users in with Entra ID.
- On the server: Docker with Compose, and a reverse proxy (nginx below) that
  serves the installation over HTTPS. Changing the proxy needs root.
- Permission to edit the installation's app registration (owner of the app, or
  the Application Administrator role).
- Access to the Entra admin center, or the Azure CLI (`az`) on any machine.
- The redirect URI of each MCP client that will connect (from its vendor or its
  settings page).

## 1. Entra: the installation's app registration

Steps 1.2 and 1.3 can be done in the Entra admin center (App registrations →
*the app* → **Manifest**) or with the Azure CLI, after signing in with
`az login --allow-no-subscriptions`.

### 1.1 Scope

The app must expose a delegated scope that MCP clients ask for. The examples use
`access`. Check under App registrations → *the app* → **Expose an API** → Scopes.
If there is none, add one there (who can consent: admins and users; state: enabled).

### 1.2 MCP address as Application ID URI

MCP clients ask Entra for a token for the MCP address. Entra only issues it if
that address is an Application ID URI of the app; otherwise the login fails with
`AADSTS9010010`.

**Admin center:** in the **Manifest**, add the MCP address to `identifierUris`
and save:

```json
"identifierUris": [
    "api://APP_ID",
    "https://anonymization.customer.com/mcp-oidc"
],
```

**Azure CLI** (also if saving the manifest fails): list the current URIs, then set the list again with the MCP
address added. The second command replaces the whole list, so include every URI
the first one printed:

```bash
az ad app show --id APP_ID --query identifierUris
az ad app update --id APP_ID \
  --identifier-uris api://APP_ID https://anonymization.customer.com/mcp-oidc
```

If Entra rejects the address, verify the host's domain in the tenant under
**Custom domain names** first.

### 1.3 Token version

The app must issue v2 access tokens: `requestedAccessTokenVersion` under `api`
in the **Manifest** must be `2`. With the Azure CLI:

```bash
az ad app show --id APP_ID --query api.requestedAccessTokenVersion
```

## 2. Entra: one app registration per MCP client

Each MCP client gets its own app registration. Entra only
sends the login back to redirect URIs registered on the app, so one app cannot
serve several clients.

1. App registrations → **New registration**, named after the client, e.g.
   `<client>-anonymization`. Supported account types: this tenant only.
2. **Authentication** → Add a platform → add the client's redirect URI. A client
   that exchanges the login code from its own server without a client secret
   needs **Mobile and desktop applications**; **Single-page application** only
   accepts code exchange from a browser.
3. **API permissions** → Add a permission → APIs my organization uses → the
   installation's app → Delegated → the scope from step 1.1. Then
   **Grant admin consent**, so users are not asked one by one.
4. Enter the app's **Application (client) ID** in the MCP client's OAuth
   settings. The scope is read from the MCP server.

## 3. Server: configuration

On the server, clone the repository and create the settings file from the template:

```bash
git clone <repository url> glanosmcp
cd glanosmcp
cp oidc.env.example oidc.env
```

Fill in `oidc.env`:

```env
GLANOS_BASE_URL=https://anonymization.customer.com
MCP_PUBLIC_URL=https://anonymization.customer.com
MCP_PATH=/mcp-oidc
OIDC_ISSUER=https://login.microsoftonline.com/TENANT_ID/v2.0
OIDC_JWKS_URI=https://login.microsoftonline.com/TENANT_ID/discovery/v2.0/keys
OIDC_AUDIENCE=APP_ID
OIDC_REQUIRED_SCOPES=access
OIDC_SCOPES_SUPPORTED=https://anonymization.customer.com/mcp-oidc/access
```

| Setting | Value |
|---|---|
| `GLANOS_BASE_URL` | The anonymization.ai API, as reachable from the container (public or internal address) |
| `MCP_PUBLIC_URL` | `https://` + host, without path |
| `MCP_PATH` | The path; `MCP_PUBLIC_URL` + `MCP_PATH` is the MCP address from step 1.2 |
| `OIDC_ISSUER`, `OIDC_JWKS_URI` | From `TENANT_ID` |
| `OIDC_AUDIENCE` | `APP_ID` |
| `OIDC_REQUIRED_SCOPES` | The scope name from step 1.1 |
| `OIDC_SCOPES_SUPPORTED` | The MCP address + `/` + scope name |
| `MCP_ALLOWED_TOOLS` | Optional; default `anonymize,fetch` |

## 4. Server: start the container

`docker-compose.oidc.yml` publishes the server on `127.0.0.1:1996`. If that
port is taken, change it there and in step 5. Start it as its own Compose
project, so it does not interfere with a header-mode service from
`docker-compose.yml`:

```bash
docker compose -p glanosmcp-oidc -f docker-compose.oidc.yml up -d --build
```

## 5. Reverse proxy

MCP clients call two addresses: the MCP address, and
`/.well-known/oauth-protected-resource/mcp-oidc`, where they read how to log in
(RFC 9728). The second one is at the root of the host, so it needs its own
location. Both must reach the container with their path unchanged, so
`proxy_pass` must not end with `/`.

Add the following to the `server { ... }` block that serves the host over HTTPS.
It is in the site configuration of the installation, usually under
`/etc/nginx/sites-available/` or `/etc/nginx/conf.d/`; to find the file:

```bash
grep -rl "server_name.*anonymization.customer.com" /etc/nginx/
```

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

Then:

```bash
sudo nginx -t && sudo systemctl reload nginx
```

## 6. Check

1. Discovery:
   ```bash
   curl https://anonymization.customer.com/.well-known/oauth-protected-resource/mcp-oidc
   ```
   Returns JSON with `"resource": "https://anonymization.customer.com/mcp-oidc"`.
2. MCP endpoint without a token:
   ```bash
   curl -i -X POST https://anonymization.customer.com/mcp-oidc
   ```
   Returns `401` with a `www-authenticate: Bearer resource_metadata="…"` header.
3. Full login: connect an MCP client (the MCP client itself, or the
   [MCP Inspector](https://github.com/modelcontextprotocol/inspector) with the
   client ID of an app from step 2 and its redirect URI registered there), sign
   in, and call `anonymize` with a short text.
4. Logs, e.g. to see why a token was rejected:
   ```bash
   docker compose -p glanosmcp-oidc -f docker-compose.oidc.yml logs -f --timestamps
   ```

## Users

The anonymization.ai API recognizes a user who signs in through another app
(the MCP client's) by the Entra `sub` saved at their first direct login. Each
user must therefore have signed in to anonymization.ai directly at least once
before using it through an MCP client.

Access tokens last 60 to 90 minutes. MCP clients that ask for `offline_access`
renew them without a new login.

## Troubleshooting

| Symptom | Cause |
|---|---|
| Login fails with `AADSTS9010010` | The MCP address is not an Application ID URI of the app, or is written differently (trailing `/`, `http` instead of `https`). Step 1.2 |
| Login fails with `AADSTS50011` | The client's redirect URI is not registered on its app. Step 2 |
| Login fails with `AADSTS9002327` | The redirect URI is registered as Single-page application. Step 2 |
| Login fails with `AADSTS65001` or asks every user for consent | Admin consent missing. Step 2 |
| Discovery URL returns the web app's HTML | The nginx locations are missing or nginx was not reloaded. Step 5 |
| `502 Bad Gateway` | The container is not running, or listens on another port. Step 4 |
| `401` after login; logs show `issuer mismatch` or `audience mismatch` | Tokens are not v2 (step 1.3), or `OIDC_ISSUER` / `OIDC_AUDIENCE` are wrong (step 3) |
| `401` after login; logs show `missing required scopes` | `OIDC_REQUIRED_SCOPES` does not match the scope name, or the client's app lacks the permission. Steps 1.1 and 2 |
| Tool call fails with an error from the API (user not found, 401, 403) | The user has never signed in to anonymization.ai directly, or has no permission there. See Users |

## Update

```bash
git pull
docker compose -p glanosmcp-oidc -f docker-compose.oidc.yml up -d --build
```
