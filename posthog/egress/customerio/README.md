# Customer.io egress

Calls to the Customer.io App API (`https://api.customer.io/v1/...`, or the EU host) made with a customer's own App API key.

## Identity

The budget owner is the customer's App API key.
Customer.io limits most App API endpoints to 10 requests a second, and its page doesn't say whether the limit is per key or per workspace. Unverified: the key is the only identity PostHog sees either way.
An import runs per project, so imports into several projects can hold the same key and run at the same time.
`customerio_request` keys the gate on `scope_fingerprint(api_key)`, so those imports draw on one budget.
Two keys of one workspace get two budgets, because PostHog can't tell that they share a workspace.
The same fingerprint is the `scope` label on `egress_api_requests_total`. Imports are rare and short, so the series stay few.

## Budget

`customerio:api_key:<fingerprint>` allows 5 requests a second and 300 a minute, set by `CUSTOMERIO_EGRESS_PER_SECOND_BUDGET` and `CUSTOMERIO_EGRESS_PER_MINUTE_BUDGET` (`limiter.py`).
That is half of the documented 10 requests a second, because the customer's own App API traffic shares the limit and the gate can't see it.
So the caller also backs off on a 429.
The per-second window stops imports that run at the same time from bursting past Customer.io's limit together.

## Lanes and callers

The default reserve applies, so `BATCH` calls are shed at 3 a second and 210 a minute.

`CustomerIOClient.get_customers_with_devices` in `products/messaging/backend/services/customerio_client.py` is the caller, with the source `messaging_provider_import`.
It reads the devices of imported people in the push devices step of the Workflows import from Customer.io (`products/messaging/backend/provider_imports/customerio_push_devices.py`). It only reads.

- `BATCH`: every call.

Before each call the caller waits `customerio_pace_seconds`, the longer of the window's pace and the lane's steady interval.
On `CustomerIOEgressBudgetExhausted` it waits a few seconds and tries again, a bounded number of times, then fails the step so the import retries it later.
It waits out a 429 with a growing delay, and fails a 3xx at once.

The other calls of `CustomerIOClient` don't go through this domain yet.

## Rate-limit headers

Customer.io documents no rate-limit headers and no `Retry-After`, so the domain has no header parser and its gauges stay empty.
The counter is `egress_api_requests_total` with `domain="customerio"`.
The caller's paths carry no ids, so the endpoint label uses the default normalizer.

## Auth

`Authorization: Bearer <App API key>`, the customer's key.
`customerio_request` takes a path of plain segments (letters, digits, `-` and `_`) and sends it to the private `_API_URLS` host of the key's region in `transport.py`, so no setting or caller can send the key to another host.
It never follows a redirect, because the key header would go to the redirect target.
Tests point the client at a fake server with `patch.dict(transport._API_URLS, ...)`.

## Sources

- [App API reference](https://docs.customer.io/integrations/api/app/): the US and EU base URLs, bearer auth with the App API key, "Most endpoints on this page are limited to 10 requests per second", and no rate-limit headers or `Retry-After`.
- [App API OpenAPI spec](https://docs.customer.io/files/journeys-app.json): `POST /v1/customers/attributes` returns the attributes and devices of up to 100 people by id, with the `id_type` query parameter.
