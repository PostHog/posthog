# Loops egress

Calls to the Loops REST API (`https://app.loops.so/api/v1/...`) made with a customer's own Loops API key.

## Identity

The budget owner is the customer's Loops API key.
Loops meters each Loops team, and the key is the only identity PostHog sees.
An import runs per project, so imports into several projects can hold the same key and run at the same time.
`loops_request` keys the gate on `scope_fingerprint(api_key)`, so those imports draw on one budget.
Two keys of one Loops team get two budgets, because PostHog can't tell that they share a team.
The same fingerprint is the `scope` label on `egress_api_requests_total`, so the counter keeps one hashed series set per imported key.

The key check is the exception and passes `key_check=True`.
It probes Loops with a key the customer just typed in.
A scope keeps its series for the life of the process, so a fingerprint per rejected key would grow the registry without a bound.
So the check passes no scope: it records under an empty scope and draws on no budget.

## Budget

`loops:api_key:<fingerprint>` allows 40 requests per minute, set by `LOOPS_EGRESS_PER_MINUTE_BUDGET` (`limiter.py`).
Loops allows 10 requests per second per team on most endpoints, and 60 requests per rolling minute on the content endpoints (`/v1/transactional-emails/*`, `/v1/email-messages/*`, `/v1/campaigns/*` and others).
Most import requests go to the content endpoints, so the budget stays under 60.
The customer's own sending and the Loops warehouse source share the Loops limit, and the gate can't see either, so the caller also paces itself and backs off on a 429.

## Lanes and callers

The default reserve applies, so `BATCH` calls are shed at 28 a minute.

`products/messaging/backend/services/loops_client.py` is the caller, for the Workflows import from Loops. It only reads.

- `BATCH`: every import request.
- No lane: the key checks, which pass `key_check=True` while the customer starts an import.

The caller paces itself at 30 requests a minute and waits out a 429.
On `LoopsEgressBudgetExhausted` it waits a few seconds and tries again, for up to two budget windows.

## Rate-limit headers

Loops documents `x-ratelimit-limit` and `x-ratelimit-remaining` on every response, and no `Retry-After`.
The domain declares no parser, so its gauges stay empty.
The counter is `egress_api_requests_total` with `domain="loops"`.
The endpoint label templates the id after `email-messages` to `{id}`.

## Auth

`Authorization: Bearer <API key>`, the customer's key, which PostHog keeps only for the length of one import.
`loops_request` refuses a path that does not start with `/v1/`, and never follows a redirect, because the key header would go to the redirect target.
The host is a private constant in `transport.py`, so the key only goes to `app.loops.so` over TLS.
The `vendor-api-hosts-go-through-egress` semgrep rule flags a raw call to that host outside this package.

## Sources

- [Loops API reference, introduction](https://loops.so/docs/api-reference/intro): base URL, bearer auth, 10 requests
  per second per team, 60 per rolling minute for the content endpoints, the `x-ratelimit-limit` and
  `x-ratelimit-remaining` headers, and a 429 when the limit is passed. No `Retry-After` is documented.
- [Test API key](https://loops.so/docs/api-reference/api-key): `GET /v1/api-key` and its 401 for a bad key.
