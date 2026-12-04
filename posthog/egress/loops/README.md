# Loops egress

Calls to the Loops REST API (`https://app.loops.so/api/v1/...`) made with a customer's own Loops API key.

## Identity

None in labels. Loops meters each Loops team, and PostHog only sees the team's API key.
A fingerprint of the key would add one label value per imported account, so callers record without a scope.

## Budget

None: calls are recorded, never gated (`RecordedEgressClient`).
Loops allows 10 requests per second per team on most endpoints, and 60 requests per rolling minute on the content
endpoints (`/v1/transactional-emails/*`, `/v1/email-messages/*`, `/v1/campaigns/*` and others).
The customer's own sending and the Loops warehouse source share that limit, and a gate here can't see either, so the
caller paces itself under both limits and backs off on a 429.

## Lanes and callers

No lanes, because nothing is gated.
`products/messaging/backend/services/loops_client.py` is the caller, for the Workflows import from Loops. It only
reads.

## Rate-limit headers

Loops documents `x-ratelimit-limit` and `x-ratelimit-remaining` on every response, and no `Retry-After`.
Without a scope there is nothing to key a gauge on, so the domain declares no parser.
The counter is `egress_api_requests_total` with `domain="loops"`.

## Auth

`Authorization: Bearer <API key>`, the customer's key, which PostHog keeps only for the length of one import.

## Sources

- [Loops API reference, introduction](https://loops.so/docs/api-reference/intro): base URL, bearer auth, 10 requests
  per second per team, 60 per rolling minute for the content endpoints, the `x-ratelimit-limit` and
  `x-ratelimit-remaining` headers, and a 429 when the limit is passed. No `Retry-After` is documented.
- [Test API key](https://loops.so/docs/api-reference/api-key): `GET /v1/api-key` and its 401 for a bad key.
