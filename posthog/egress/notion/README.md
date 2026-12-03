# Notion egress

Calls to the Notion REST API at `https://api.notion.com`.

## Identity

None in the metrics.
Every call sends a customer's own Notion token, so `notion_request` passes no scope, and the counter keeps one series per endpoint instead of one per customer.

Notion meters requests per connection, and also on a separate limit that all connections of one workspace share.
A connection is the Notion principal behind one token, not a PostHog row.
The token is the closest identity PostHog holds, so a future gate would key on `scope_fingerprint(token)`.
That key covers the connection limit only, because the workspace limit also counts traffic from connections that PostHog never sees.

## Budget

None: calls are recorded, never gated (`RecordedEgressClient`).
Notion does publish a limit, but a PostHog budget cannot model it:

- The connection limit depends on the customer's Notion plan: 600 requests per minute on Business and Enterprise, 180 on every other plan. PostHog does not know the plan.
- The workspace limit is shared with every other connection in the customer's workspace, including the customer's own tools.
- The data warehouse Notion source (`products/warehouse_sources/sources/notion/`) can use the same internal integration token as a business knowledge source, so both can draw on one connection limit at the same time. Warehouse sources stay outside egress, so a gate here would not see that traffic either.

The caller paces itself and honors `Retry-After`, which is the backstop Notion asks every client to have.
Add a gate keyed on `scope_fingerprint(token)` if production shows 429s from PostHog syncs that share one token.

## Lanes and callers

No lanes, because nothing is gated.
No caller on master uses this domain.
The planned first caller is the business knowledge Notion sync proposed in [#146304](https://github.com/PostHog/posthog/pull/146304), which reads pages in the background.
The endpoints it needs are `GET /v1/users/me`, `POST /v1/search` and `GET /v1/blocks/{id}/children`.
The semgrep rule pair for `api.notion.com` lands with the PR that moves that caller onto this domain, because a rule that lands first would fail #146304 in the merge queue.

## Rate-limit headers

Notion documents `Retry-After` on a 429, as an integer number of seconds, and no rate-limit status headers.
So the domain has no header parser, and its gauges stay empty.
`notion_retry_after_seconds(response)` reads `Retry-After` for the caller.
A 429 body carries `"code": "rate_limited"` and `additional_data.rate_limit_reason`, which names the limit that was hit.
A 529 with `"code": "service_overload"` is retryable in the same way.

The domain records on the shared family: `egress_api_requests_total{domain="notion"}`, with an empty `scope`.
The endpoint label templates page, block and database ids to `{id}`.

## Auth

`notion_request` sends `Authorization: Bearer <token>` and the `Notion-Version` header, which Notion requires on every request.
The caller passes both the token and the version, because the version decides the response shape that the caller parses.
The token is the customer's internal integration token. Token storage stays in the product.

## Sources

- [Request limits](https://developers.notion.com/reference/request-limits): the per-connection budget per 60-second window by plan (600 on Business and Enterprise, 180 on other plans), the separate limit shared across a workspace's connections, the 429 `rate_limited` body with `additional_data.rate_limit_reason`, and `Retry-After` as an integer number of seconds.
- [Status codes](https://developers.notion.com/reference/status-codes): `429 rate_limited`, `529 service_overload`, and `400 missing_version`.
- [Versioning](https://developers.notion.com/reference/versioning): the `Notion-Version` header is required on all REST API requests.
- Unverified: whether Notion sends rate-limit status headers that it does not document. The pages above do not mention any.
