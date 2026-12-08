# Claude Managed Agents local setup guide

How to point a real Claude Managed Agents session at your local PostHog, so you can test the workload authorization grant (WAG) exchange and the MCP server end to end.
The code lives in `posthog/workload_identity/` (the `claude_managed_agents` provider and `exchange_workload_authorization_grant`).

Prerequisites:

- A Claude organization with WAG enabled. Anthropic gives it an issuer URL, `https://identity.anthropic.com/issuers/<issuer id>`.
- An Anthropic API key for that organization.
- `cloudflared` (`brew install cloudflared`), or another tunnel.

## How requests flow

```text
Claude session ──MCP──▶ MCP tunnel ──▶ MCP server :8787
                                          │ (protected resource metadata names PostHog as the authorization server)
Anthropic ──POST /oauth/token/ (WAG)──▶ PostHog tunnel ──▶ Caddy :8010 ──▶ Django
                                          ◀── PostHog workload access token (acts as the policy's service account)
```

- Anthropic's servers call both the MCP server and the token endpoint, so both need public URLs.
- The OAuth proxy (`oauth.posthog.com`) is not involved: the local MCP server names local PostHog as its authorization server.
- Anthropic sends no client authentication with the grant. The trust policy is the only thing that admits it.

## 1. Start two tunnels

```sh
cloudflared tunnel --no-autoupdate --http-host-header localhost --url http://localhost:8010  # PostHog
cloudflared tunnel --no-autoupdate --url http://localhost:8787                               # MCP server
```

The dev Caddy only answers requests for `Host: localhost` and returns an empty 200 for any other host, so the PostHog tunnel must rewrite the host header.
Quick tunnel URLs change on every start. A new URL means repeating steps 2, 3 and 5.

## 2. Point PostHog and the MCP server at the tunnels

In the root `.env`:

```sh
SITE_URL=<PostHog tunnel>                          # the grant's audience and the aud_tenant host
ID_JAG_ALLOWED_RESOURCES=<MCP tunnel>/mcp          # the grant's resource must be allowed
MCP_SERVER_URL=<MCP tunnel>/mcp                    # fills the setup snippet in the policy form
EXTRA_CSRF_TRUSTED_ORIGINS=http://localhost:8010   # keeps the app usable on localhost
```

In `services/mcp/.env`:

```sh
POSTHOG_PUBLIC_URL=<PostHog tunnel>
```

`bin/start-mcp-server` sets `POSTHOG_API_BASE_URL` to `SITE_URL` when `SITE_URL` is not localhost.
Restart the stack. If the MCP server is not in your `hogli` selection, run it separately with `bin/start-mcp-server`.

## 3. Create the Claude side

Every call needs `x-api-key`, `anthropic-version: 2023-06-01` and `anthropic-beta: managed-agents-2026-04-01`.

1. `POST /v1/vaults` with `{"display_name": "PostHog local"}`.
2. `POST /v1/vaults/<vault id>/credentials` with the body from the policy form's setup snippet:
   `{"auth": {"type": "wag", "mcp_server_url": "<MCP tunnel>/mcp", "aud_tenant": "<PostHog tunnel>/project/<project id>"}}`.
3. `POST /v1/agents` with an `mcp_servers` entry `{"type": "url", "name": "posthog", "url": "<MCP tunnel>/mcp"}` and a tool `{"type": "mcp_toolset", "mcp_server_name": "posthog"}`.
4. `POST /v1/environments` with a name.

Note the agent ID for the policy condition.

## 4. Create the trust policy

1. Turn on the `workload-authorization-grant` and `service-accounts` flags in local PostHog.
   Server-side flag checks evaluate against the self-capture team, so set them there too when it differs from your project.
2. In **Project settings > Trusted workloads**, add a policy with the Claude Managed Agents provider:
   - Issuer ID: the `iss_...` part of the issuer URL.
   - Condition: `agent_id` = the agent from step 3, or a workspace.
   - Service account: pick one or create it inline.
   - Scopes: what the agent needs, for example `project:read` and `dashboard:read`.

## 5. Run a session

1. `POST /v1/sessions` with `{"agent": "<agent id>", "environment_id": "<environment id>", "vault_ids": ["<vault id>"]}`.
2. Open `GET /v1/sessions/<session id>/events/stream` before you send the message.
3. `POST /v1/sessions/<session id>/events` with a `user.message` event, for example "List my PostHog dashboards".

Claude asks for permission before each MCP tool call.
The session goes idle with stop reason `requires_action`, and waits until you send a `user.tool_confirmation` event with `"result": "allow"` for each `event_ids` entry.

## Troubleshooting

- A refused grant logs `workload_authorization_grant_rejected` with an `error_code` in the backend log.
- `aud_tenant` must be `SITE_URL` plus `/project/<id>`. A different host or project is refused before PostHog fetches Anthropic's keys.
- An empty 200 from the PostHog tunnel means the host header is not rewritten.
- A grant is single use and lives for 45 seconds, so you cannot replay one by hand.
