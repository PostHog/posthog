# Notion egress

Calls to the Notion REST API at `https://api.notion.com`.

## Identity

The budget owner is the Notion connection behind one token.
Notion meters requests per connection, and a connection is the Notion principal behind one token, not a PostHog row.
Business knowledge stores one token per source and claims syncs per team, so two sources in different projects can hold the same token and sync at the same time.
`notion_request` keys the gate on `scope_fingerprint(token)`, so those syncs draw on one budget, and a rotated token gets a new key.
The same fingerprint is the `scope` label on `egress_api_requests_total`, so the counter keeps one hashed series set per connected token.

The token check is the exception and passes `token_check=True`.
It probes Notion with a token the customer just typed in, which PostHog stores only if the check passes.
A scope keeps its series for the life of the process, so a fingerprint per rejected token would grow the registry without a bound.
One fixed scope for all checks would instead let a caller who submits bogus tokens spend the check budget of every tenant.
So the check passes no scope, like GitLab's integration probe: it records under an empty scope and draws on no budget.
The per-key throttle on creating a Notion source bounds how often it runs.

Notion also meters every connection of a workspace on a separate shared limit.
The key covers the connection limit only, because the workspace limit also counts traffic from connections that PostHog never sees.

## Budget

`notion:connection:<fingerprint>` allows 180 requests per minute, set by `NOTION_EGRESS_PER_MINUTE_BUDGET` (`limiter.py`).
Notion has no hourly limit, so the policy has no hourly window.

- 180 is the per-connection limit on every plan below Business. Business and Enterprise allow 600. PostHog cannot see the customer's plan, so the budget assumes the lowest one.
- The workspace limit is shared with every other connection in the customer's workspace, including the customer's own tools. The gate cannot see that traffic.
- The data warehouse Notion source (`products/warehouse_sources/sources/notion/`) can use the same internal integration token as a business knowledge source. Warehouse sources stay outside egress, so the gate does not see that traffic either.

So the caller still paces itself and honors `Retry-After` on a 429.

## Lanes and callers

The default reserve applies. No call runs `CRITICAL`, because every call sends a customer's token and a never-shed lane would make the budget advisory.

The caller is the business knowledge Notion source (`products/business_knowledge/backend/notion.py`, `source="business_knowledge"`):

- `BATCH`: the background sync, through `POST /v1/search` and `GET /v1/blocks/{id}/children`.
- `NORMAL`: the token check through `GET /v1/users/me`, which runs inside an API request while the customer connects the token.

The caller paces itself, retries 429 and 5xx responses through `PatientCaller`, and stops at the sync's deadline.
When Notion asks for a wait longer than ten minutes (`NOTION_MAX_RETRY_AFTER_SECONDS`), the request fails at once and the sync ends with an error, because a send inside that window fails again.
On `NotionEgressBudgetExhausted` it waits a few seconds and tries again, for up to two budget windows or until the deadline. Those waits spend none of its HTTP retries, because a shed means the budget is spent, not that Notion failed.

The `vendor-api-hosts-go-through-egress` semgrep rule fails any string outside `posthog/egress/` that names `api.notion.com`.
The data warehouse Notion source is excluded, because warehouse sources keep their own clients.

## Rate-limit headers

Notion documents `Retry-After` on a 429, as an integer number of seconds, and no rate-limit status headers.
So the domain has no header parser, and its gauges stay empty.
The shared `read_retry_after` in `transport/retry_after.py` reads it, so the domain has no reader of its own.
A 429 body carries `"code": "rate_limited"` and `additional_data.rate_limit_reason`, which names the limit that was hit.
A 529 with `"code": "service_overload"` is retryable in the same way.

The domain records on the shared family: `egress_api_requests_total{domain="notion"}`, with the token's fingerprint as `scope`.
The endpoint label templates the segment after `pages`, `blocks`, `databases` and `users` (except `users/me`) to `{id}`, whatever its shape, and any other UUID segment too.

## Auth

`notion_request` sends `Authorization: Bearer <token>` and the `Notion-Version` header, which Notion requires on every request.
The caller passes both the token and the version, because the version decides the response shape that the caller parses.
`notion_request` refuses a path that does not start with `/v1/`, and never follows a redirect, because the token header would go to the redirect target.
The token is the customer's internal integration token. Token storage stays in the product.

## Sources

- [Request limits](https://developers.notion.com/reference/request-limits): the per-connection budget per 60-second window by plan (600 on Business and Enterprise, 180 on other plans), the separate limit shared across a workspace's connections, the 429 `rate_limited` body with `additional_data.rate_limit_reason`, and `Retry-After` as an integer number of seconds.
- [Status codes](https://developers.notion.com/reference/status-codes): `429 rate_limited`, `529 service_overload`, and `400 missing_version`.
- [Versioning](https://developers.notion.com/reference/versioning): the `Notion-Version` header is required on all REST API requests.
- Unverified: whether Notion sends rate-limit status headers that it does not document. The pages above do not mention any.
