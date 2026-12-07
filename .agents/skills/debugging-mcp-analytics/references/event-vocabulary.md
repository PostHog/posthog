# MCP analytics event vocabulary

Source of truth for SDK-emitted names: `packages/mcp/src/extensions/constants.ts` in
`PostHog/posthog-js`, exported as `PostHogMCPAnalyticsEvent` / `PostHogMCPAnalyticsProperty`.
PostHog-side descriptions, including everything the SDK does not define, live in
`posthog/taxonomy/taxonomy.py`. **When this file and those disagree, they win** — grep them.

Properties fall into three groups, and the distinction matters: SDK-emitted properties exist
for any instrumented customer server, server-stamped ones exist only for PostHog's own
dogfood traffic, and exec-mode ones only appear when a server runs a single `exec` dispatcher.

## Events

All `$`-prefixed — a non-`$` name would be treated as a customer event.

| Event                                        | Notes                                                                                                                                                                                                                                                                                              |
| -------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `$mcp_tool_call`                             | The primary event. Almost every metric aggregates over it.                                                                                                                                                                                                                                         |
| `$mcp_input_required`                        | A tool returned an `input_required` result (MCP 2026-07-28 multi round-trip), usually an elicitation. Sent **instead of** `$mcp_tool_call` for that round; the retry that completes sends the `$mcp_tool_call`, so the call still counts once. Not yet sent for `prompts/get` or `resources/read`. |
| `$mcp_tools_list`                            | A `tools/list` request. Carries the advertised catalog — the basis for zombie-tool queries.                                                                                                                                                                                                        |
| `$mcp_initialize`                            | The `initialize` handshake. **Not emitted by clients on the MCP 2026-07-28 stateless revision**, which removes the handshake — do not use it as a universal session anchor.                                                                                                                        |
| `$mcp_missing_capability`                    | The agent wanted something the server does not offer. The clearest roadmap signal in the dataset.                                                                                                                                                                                                  |
| `$mcp_auth_failed`                           | A request refused before a session existed — a rejected credential, or a scope the API denied. **PostHog's own server only, not the SDK.** The one MCP event with no organization/project, because none was resolved.                                                                              |
| `$mcp_resource_read` / `$mcp_resources_list` | Resource access. Not emitted by `instrument()` in either SDK.                                                                                                                                                                                                                                      |
| `$mcp_prompt_get` / `$mcp_prompts_list`      | Prompt access. Same caveat as resources.                                                                                                                                                                                                                                                           |
| `$identify`                                  | Historical only. TS 0.23.0 and Python `posthog` 7.72.0 stopped sending it; `identify` now sets `distinct_id`, `$set`, and `$groups` on every event instead.                                                                                                                                        |
| `$exception`                                 | Error sibling event. Can be disabled, and is not emitted when no error value is passed — see the failures rule below.                                                                                                                                                                              |

`$mcp_custom` is registered in the enum, but `analytics.capture()` sends the verbatim event
name it is given rather than `$mcp_custom`.

## SDK-emitted properties

On `$mcp_tool_call` unless noted. These are the properties any instrumented server produces.

| Property                                        | Notes                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| ----------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `$mcp_tool_name`                                | The tool the agent called. In single-exec mode this holds the inner tool a `call` named, or the literal `exec` for discovery verbs and unknown tools — see exec-mode below.                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `$mcp_tool_description`                         | The description the agent saw. In single-exec mode this is the dispatcher's static text on every call.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `$mcp_tool_category`                            | Server-assigned grouping. Used by the Signals scout to group problem tools.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `$mcp_intent`                                   | Why the agent made the call — the product's differentiator. Populated from the injected `context` argument, or a configured fallback.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `$mcp_intent_source`                            | `context_parameter` or `inferred`. Tells you whether the agent actually filled the context argument.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `$mcp_is_error`                                 | Boolean failure flag. **The canonical failure signal.**                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `$mcp_duration_ms`                              | Call latency. Cast before aggregating: `quantile(0.95)(toFloat(properties.$mcp_duration_ms))`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `$mcp_parameters`                               | Captured arguments, sanitized.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `$mcp_response`                                 | Captured response, sanitized. May be empty by configuration.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `$mcp_listed_tool_names`                        | On `$mcp_tools_list`. JSON array of advertised tools. Diff against called tool names for zombie tools. In single-exec mode `$mcp_exec_inner_tool_names` is the intended catalog field, but is unemitted today — see exec-mode below.                                                                                                                                                                                                                                                                                                                                                                                                      |
| `$mcp_error_type`                               | Since TS 0.8.0. Low-cardinality label — `validation`, `permission`, `timeout`, `rate_limited`, etc. Defaults to the thrown error's type; hosts can pass an explicit label. `input_required` marks a client whose protocol revision can't receive an `input_required` result.                                                                                                                                                                                                                                                                                                                                                              |
| `$mcp_input_requests`                           | On `$mcp_input_required`. The result's `inputRequests` by key. An `elicitation/create` keeps its `params`; any other request keeps only its `method`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `$mcp_input_request_methods`                    | On `$mcp_input_required`. Array of each request's `method`, e.g. `["elicitation/create"]`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `$mcp_input_responses`                          | On the retry's `$mcp_tool_call`, or its `$mcp_input_required` if the tool asks again. Each elicitation response's `action` only (`accept`, `decline`, `cancel`), never the content; `{}` otherwise.                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `$mcp_error_message`                            | Since TS 0.8.0. Redacted automatically as of TS 0.10.2.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `$mcp_client_name` / `$mcp_client_version`      | The calling client as _it_ reported itself. One mid-priority input to harness resolution — not the harness label.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| `$mcp_client_user_agent` / `$mcp_vendor_client` | Since TS 0.11.0 / Python 7.42.0. The raw `User-Agent` and vendor header (e.g. `x-anthropic-client`) — `clientInfo.name` can't tell one vendor surface from another (`claude-code` is the CLI, the Agent SDK, the VS Code extension, and the desktop app alike). HTTP transports only; stdio and in-memory servers carry no headers. Captured raw and resolved to labels at query time. Together with `$mcp_client_name` these are the **only** properties `HARNESS_TOKEN_SQL` reads — `$mcp_vendor_client` is its top-priority signal (the legacy server-stamped non-`$` `mcp_vendor_client` is coalesced behind it for historical rows). |
| `$mcp_llm_model`                                | The model identifier captured for the tool call. Recognized client metadata takes priority; otherwise the SDK can inject an `llm_model` tool argument for the agent to self-report. MCP does not attest model identity, so use this for analytics rather than billing or access control.                                                                                                                                                                                                                                                                                                                                                  |
| `$mcp_llm_model_source`                         | `client_metadata` when recognized client metadata supplied the model, or `self_reported` when it came from the injected `llm_model` argument. Both sources are unverified.                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `$mcp_server_name` / `$mcp_server_version`      | The instrumented server's own identity.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `$mcp_protocol_version`                         | Since TS 0.10.0. The negotiated MCP spec version. On legacy `initialize`-handshake sessions it is stamped on `$mcp_initialize` and every subsequent event of that session; under the 2026-07-28 revision it is **per request**, so one `$session_id` can legitimately span more than one value — don't treat it as a session constant. See [stateless-and-sessions.md](stateless-and-sessions.md).                                                                                                                                                                                                                                        |
| `$mcp_conversation_id`                          | The conversation handle: **server-minted on the first call, agent-echoed thereafter** (an invented value is rejected and replaced). **Survives reconnects when `enableConversationId` is on** (the default since 0.17.0) — see identifiers below and [stateless-and-sessions.md](stateless-and-sessions.md).                                                                                                                                                                                                                                                                                                                              |
| `$mcp_resource_name`                            | On resource events.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `$session_id`                                   | The standard PostHog session id, materialized. The usual grouping key.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `$mcp_source`                                   | Always `posthog_mcp_analytics`. The reliable way to isolate MCP events from everything else on the `events` table.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| `$mcp_interface`                                | `mcp` from an MCP server on `@posthog/mcp` (TS 0.22.3+), `webmcp` from a tool a web page registered through WebMCP and posthog-js captured in the browser. WebMCP events carry no transport, client, or harness properties, and `$mcp_server_name` is the page hostname. Absent on older events, so treat a missing value as `mcp`.                                                                                                                                                                                                                                                                                                       |

## Server-stamped properties

Added by PostHog's own server (`services/mcp/src/hono/analytics.ts::buildBaseProperties`),
**not** by the SDK. They exist for PostHog's dogfood data and will be absent for a customer
server, so never rely on them in customer-facing queries or docs without checking.

`$mcp_session_id` (transport-level), `$mcp_region`, `$mcp_mode`, `$mcp_consumer`,
`$mcp_version`, `$mcp_client_user_agent` (no longer dogfood-only — the SDKs emit it too since
TS 0.11.0 / Python 7.42.0), `$mcp_transport`, `$mcp_auth_method`,
`$mcp_scope_preset` (which kind of caller minted the token, worked out from its scope set:
`scout`, `research`, `implementation`, `sandbox` for any other server-minted run, or `user` for a person's own token; `research` and `implementation` need the scratchpad scopes and do not occur yet),
`$mcp_organization_id`, `$mcp_project_id`, `$mcp_project_uuid`, `$mcp_project_name`,
`$ai_product` (`mcp`), and the non-`$`-prefixed `mcp_runtime` (`hono`) and
`mcp_vendor_client` — the last of which is the **legacy spelling of `$mcp_vendor_client`**,
still coalesced behind it in harness SQL so historical rows keep resolving.

`$mcp_auth_method` (`oauth`, `personal_api_key`, `id_jag`, `none`, `unknown`) comes from the
bearer token's prefix. It is the only way to tell an OAuth connector apart from an API-key
connection, which matters when reading a recovery: a user who works around a broken OAuth
flow by pasting a personal API key produces traffic that otherwise looks identical to the
connector having been fixed.

On `$mcp_auth_failed`: `$mcp_auth_failure_reason` (`insufficient_scope`,
`inactive_oauth_token`, `invalid_api_key`, `unknown`), `$mcp_missing_scope` when the API named
one, and `$mcp_auth_status` (401 or 403). It deliberately does **not** set `$mcp_is_error` or
`$mcp_error_status` — those mean "a tool call failed", and reusing them would fold auth
refusals into tool error rates, which is also why the status has its own field. Its
`distinct_id` is the token hash, not a user id, so it joins to other MCP events by client and
time, never by person.

Per-event additions: `$mcp_error_status` (upstream HTTP status), `$mcp_error_code` (machine-readable leaf failure code: the API's error code from a validation error or another 4xx body, kept only when it looks like an identifier, or the exec rejection reason), and `$mcp_error_field` (the API error's field path, array indexes normalized to `N`, e.g. `actions__N__inputs__email`) — all stamped by `services/mcp/src/hono/tool-executor.ts` — **server-side, despite sitting next to the SDK's typed error properties in queries**; and `tool_count`, `read_only`, `via_sse_redirect` on `$mcp_initialize`. Failed calls may also carry
`$mcp_validation_fields` (which fields failed validation), and exec-mode calls carry `$mcp_exec_verb` (which dispatcher
verb ran) and `$mcp_exec_target_tool` (the tool that `info`/`schema`/`call` named). These properties are
stamped in `tool-executor.ts` and registered in `posthog/taxonomy/taxonomy.py`.

A `$mcp_tool_call` that named a tool and its arguments (a direct-mode call, `render-ui`, or an
exec `call`) also carries the call's shape, stamped in `tool-executor.ts` from the raw input before
any alias is folded away, by the `@posthog/mcp` SDK helper `getToolInputProperties`:
`$mcp_input_keys` (the top-level argument names the caller sent, never values: declared names and
aliases first, then undeclared names that look like parameter names (any other name becomes one `[redacted]` entry), capped at 20; in exec mode parsed from the `call` command's JSON) and
`$mcp_input_aliases_used` (`alias:canonical` tokens such as `experimentId:id`, present only when
the normaliser filled the canonical from that alias). Exec
discovery verbs (`tools`, `search`, `info`, `schema`) carry neither, so rate alias use against the
rows where `$mcp_input_keys` is set, not against every `$mcp_tool_call`. Group the two by
`$mcp_client_name` to see which spelling each agent reaches for and how much of it the alias layer
absorbs. A tool that wraps `normalizeParamAliases` inside its own preprocess (`read-data-schema`)
reads as alias-free.
A `learn` call also carries `exec_learn_kind` (`search`, `load`, `list` for `learn skills` and a bare `learn`, `describe`, `guide`),
stamped before the availability check so a rejected skill command still records its form, plus
the raw `exec_search_query` for `search` (and for a `load` that searches inside the skill with `-s`) and `exec_learn_target` (the qualified skill) for `load`.
A successful call carries `mcp_result_empty: true` when the handler returned zero rows.
`execute-sql` calls additionally emit a separate `$ai_generation` event
carrying `$ai_trace_id`, `$ai_input`, `$ai_output_choices`, and `$ai_latency`.

## Exec-mode properties

When a server exposes a single `exec` dispatcher instead of many tools, the inner tool has to be
recovered from the exec command's `call <tool> ...` form.

**Read this before writing an exec-mode query.** These properties are registered in
`posthog/taxonomy/taxonomy.py` and coalesced by the read path, but **no producer on master emits
them**. `services/mcp`'s `ToolExecutor.callExecTool()` resolves the inner tool itself and passes
it to `trackToolCall()` as the tool name, falling back to the literal `exec` for discovery verbs
and unknown tools — so in current data the inner tool arrives in `$mcp_tool_name`, and these
dedicated fields are empty. A query built only on them returns nothing.

| Property                          | Notes                                                                                                                                                   |
| --------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `$mcp_exec_tool_call_name`        | The inner tool invoked. Read it via `EFFECTIVE_TOOL_SQL` (`backend/hogql_queries/base.py`), which coalesces it ahead of `$mcp_tool_name` — never alone. |
| `$mcp_exec_tool_call_description` | The inner tool's description rather than the dispatcher's static text.                                                                                  |
| `$mcp_exec_inner_tool_names`      | On `$mcp_tools_list`: the inner catalog, intended to stand in for `$mcp_listed_tool_names` in this mode.                                                |

So for per-tool aggregation, always go through `EFFECTIVE_TOOL_SQL` — it is correct whether the
inner tool arrives in `$mcp_tool_name` (current) or in the dedicated property (historical rows,
and whatever lands when the emitter ships). For zombie tools, prefer `$mcp_listed_tool_names`
and treat `$mcp_exec_inner_tool_names` as a fallback that is empty today; if a zombie-tool query
returns no tools at all, that absence is the first thing to check.

## The three identifiers

> Under the stateless spec `$session_id` may be derived from the conversation handle rather than
> the transport — see [stateless-and-sessions.md](stateless-and-sessions.md) for the resolution
> order before relying on the model below.

A frequent source of wrong session math:

- **`$session_id`** — the standard PostHog session id, a materialized column. The default
  grouping key for "a session" in this product.
- **`$mcp_session_id`** — transport-level, from the `Mcp-Session-Id` header. **Rotates on
  reconnect**, so counting it overcounts sessions.
- **`$mcp_conversation_id`** — server-minted on the first call, agent-echoed after (an invented
  value is rejected and replaced). **Survives reconnects**, so it is the right key
  for "one agent conversation" spanning drops.

## Library identity

From TS 0.7.0, `applyMcpLibIdentity` relabels the client as `$lib` = `posthog-node-mcp`, with
`$lib_version` set to the `@posthog/mcp` version. The short-lived 0.6.0 custom `$mcp_lib` /
`$mcp_lib_version` properties were dropped, so any document that mentions them is stale.

posthog-node sets `$lib` at the client level, so that relabel covers **every** event sent by
the client you pass to `instrument()`, not only the MCP events.

The TypeScript SDK keeps this relabel on posthog-node 6, which reads it for each event at
`capture()`, so events captured before `instrument()` report `posthog-node`. Give MCP analytics
its own client.

posthog-python 7.x also relabels the whole client, as `posthog-python-mcp`. posthog-python 8,
posthog-go v2 and posthog-rs 1.0 label only their MCP events, as `posthog-python-mcp`,
`posthog-go-mcp` and `posthog-rs-mcp`. In posthog-python 8 that includes the `$exception` the MCP
pipeline sends for a failed call. In each of these SDKs the app can still change `$lib` in `before_send`,
and capture v1 fills `$lib` from the `PostHog-Sdk-Info` request header only when an
event has none. So a label can cover app events, and MCP events can arrive under the base `$lib`:
find MCP traffic by its `$mcp_*` event names or by `$mcp_source = 'posthog_mcp_analytics'`, not
by `$lib`.

## TypeScript SDK behaviour by version

Read `packages/mcp/CHANGELOG.md` for the current list; this covers the changes that alter data
semantics rather than the API surface.

- **0.5.0** — `instrumentMutator(posthog)`, a point-free `(server) => server` helper for
  framework server-mutation hooks such as `@rekog/mcp-nest`'s `serverMutator`.
- **0.7.0** — standard `$lib` identity (above).
- **0.8.0** — typed `$mcp_error_type` / `$mcp_error_message` on failed calls, so failures can
  be broken down by reason without joining to `$exception`.
- **0.9.0** — **stateless sessions.** Mints an `Mcp-Session-Id` response header at
  `initialize` encoding the session id plus client name/version, so multi-pod and stateless
  servers stop fragmenting sessions. Auto-minting requires `enableJsonResponse: true` on
  `StreamableHTTPServerTransport`; SSE-mode servers set the header at the HTTP layer using the
  exported `encodeSessionId`, `decodeSessionId`, `MCP_SESSION_HEADER`, and `newSessionId`.
  This is now the _legacy handshake_ identity path.
- **0.9.1** — standalone `$identify` fires at most once per session (at `initialize`, on
  first-seen identity, or on a material identity change) rather than before every tool call.
  `distinct_id` and `$set` still ride every event, so no person data is lost.
- **0.10.0** — `$mcp_protocol_version` (above), persisted in session info and recovered
  cross-pod from the session token.
- **0.10.1** — the MCP 2026-07-28 stateless revision removes the `initialize` handshake and
  the `Mcp-Session-Id` header for clients on it. The SDK therefore also reads client
  name/version and protocol version from **every request's** `params._meta`
  (`io.modelcontextprotocol/clientInfo`, `io.modelcontextprotocol/protocolVersion`) and stamps
  them per request rather than into shared session state — so concurrent multiplexed requests
  from different clients cannot clobber each other's attribution. Clients without `_meta` fall
  back to the session-token path unchanged.
- **0.10.2** — exception messages and large binary payload encodings are redacted
  automatically, through the same sanitizer as parameters and responses. Unconditional, with
  no configuration knob.
- **0.10.3-0.10.7** — argument-preservation, per-server logger isolation, missing-capability
  name collisions, and a fix for concurrent requests leaking identity/session attribution.
- **0.10.8** — the largest data-semantics change in this list: `$session_id` can now be anchored
  to an agent-echoed `conversation_id`, and tool results may carry an `_mcp_instructions` key.
  See [stateless-and-sessions.md](stateless-and-sessions.md); do not reason about sessions from
  this list alone.
- **0.10.9 / 0.11.1** — MCP TypeScript SDK **v2** servers are instrumented at all: string-keyed
  `setRequestHandler` registrations are wrapped, and `registerTool()`-only high-level servers
  pass the compatibility gate (structural probes in `detect.ts`). Both `@modelcontextprotocol`
  peers are optional as of 0.11.2. Before these, a v2 server produced **zero `$mcp_*` events,
  silently** — the first thing to check when a v2 customer reports no data.
- **0.11.0** — `$mcp_client_user_agent` / `$mcp_vendor_client` (above). HTTP transports only;
  on the `PostHogMCP` custom-dispatcher path they are caller-supplied capture arguments.
- **0.11.2 / 0.11.3** — client name/version and `$mcp_protocol_version` resolve through a
  per-request fallback chain: the v2 request envelope, then `params._meta`, then the
  `MCP-Protocol-Version` header (the one carrier 2025-11-25 traffic has on every
  post-`initialize` request), then the server's own accessors. Fills identity that v2 and
  per-request-instance servers previously dropped.
- **0.11.4** — `Mcp-Session-Id` is minted only for requests declaring a pre-2026-07-28
  revision, and `$mcp_error_message` is read before the conversation prompt-back is appended.
  Before this, a recurring failure on a conversation-enabled server embedded a fresh uuid in
  its message and split into a new error group on every occurrence.
- **0.11.5** — `$mcp_intent` is captured on servers that build a fresh instance per request
  (previously the `context` argument was discarded there); the `tools/list` response envelope
  is preserved (`nextCursor`, `ttlMs`/`cacheScope`, `_meta` — instrumenting a paginated
  catalogue used to hide its later pages); `identify` resolves on `tools/list` too.
- **0.11.6** — `$mcp_tool_call` and `$mcp_initialize` attribute to the client that made the
  request, rather than to whichever handshake last arrived on the same server instance.
- **0.11.7** — the conversation-handle prompt-back is plain JSON data in the `content` block,
  and `_mcp_instructions` carries `{ conversation_id }` only — the imperative `instructions`
  sentence was dropped because clients flagged it as prompt-injection-shaped.

## Python SDK parity

`posthog/mcp/` in `PostHog/posthog-python`, mirroring the `posthog.ai` layout. `instrument()`
covers the official SDK's FastMCP and low-level `Server` on **both majors** — since `posthog`
7.40.0 that includes MCP Python SDK v2 (`mcp.server.mcpserver.MCPServer`, the renamed FastMCP,
and the v2 low-level `Server`, late `add_request_handler` registrations included) — **and**
jlowin's standalone fastmcp 2.0 (routed via its `_mcp_server`, stripping the injected `context`
because that library rejects unexpected kwargs). An unsupported or unrecognized SDK degrades to
a logged no-op rather than raising. `PostHogMCP` covers custom dispatchers.

At TS parity as of 7.40.0-7.42.1: conversation-anchored sessions
(`derive_session_id_from_conversation`, byte-compatible with TS), per-request client identity
and `$mcp_protocol_version` on both protocol eras, typed `$mcp_error_type` /
`$mcp_error_message` (7.41.0, redacted before send like TS), `$mcp_client_user_agent` /
`$mcp_vendor_client` (7.42.0), `get_request_headers(extra)`, stateless session tokens,
once-per-session `$identify`, and payload sanitization. 7.42.1 adds loud warnings when the
stateless session-mint middleware never attached (an ASGI app built before `instrument()` ran)
— the previously-silent cause of per-process session fragmentation. Resources and prompts are
intentionally omitted, matching TS `instrument()`.

**Remaining gap against the TypeScript SDK**: no `instrumentMutator` equivalent.

## Query gotchas

- Aggregate per tool on the **effective** tool name, coalescing `$mcp_exec_tool_call_name`
  ahead of `$mcp_tool_name`.
- Take failures from `$mcp_is_error` (with `$mcp_error_type` / `$mcp_error_status` for the
  reason), never from `$exception`, which can be absent by design and so returns nothing
  rather than erroring.
- Group clients by the resolved **harness** label, not raw `$mcp_client_name`. In SQL, select `properties.$virt_mcp_harness`: it is that label, including the team's custom harness names.
- Zombie tools = `arrayJoin($mcp_listed_tool_names)` from `$mcp_tools_list`, minus the distinct
  effective tool names seen on `$mcp_tool_call`. `$mcp_exec_inner_tool_names` is the intended
  single-exec equivalent but is unemitted today, so a query resting on it returns nothing.
- Scope to `$mcp_source = 'posthog_mcp_analytics'` to isolate MCP events.
