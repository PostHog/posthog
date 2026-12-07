# Braze egress

Calls to the Braze REST API made with a customer's own Braze REST API key.
Each Braze workspace lives on one instance, such as US-01 (`rest.iad-01.braze.com`) or EU-01 (`rest.fra-01.braze.eu`), and its keys work only there.
`BRAZE_INSTANCES` in `transport.py` lists every instance, and `braze_request` reaches no other host.

## Identity

None in labels. Braze meters each workspace, and PostHog only sees the workspace's REST API key.
A fingerprint of the key would add one label value per imported workspace, so callers record without a scope.
The endpoint label is the path alone: the host names the customer's instance, and Braze passes ids as query parameters.

## Budget

None: calls are recorded, never gated (`RecordedEgressClient`).
Braze allows 250,000 requests an hour on most endpoints, and the endpoints the import reads share one such limit.
`/users/export/ids` allows 250 requests a minute for workspaces created on or after August 22, 2024, and 2,500 a minute before.
A workspace runs at most 100 segment exports at once, and one export of the same segment at a time.
The customer's own integrations and the Braze data warehouse source share these limits, and a gate here can't see either, so the caller paces itself under them and backs off on a 429.

## Lanes and callers

No lanes, because nothing is gated.
`products/messaging/backend/services/braze_client.py` is the caller, for the Workflows import from Braze. It only reads, plus starting segment exports, which Braze prepares as files and changes nothing in the workspace.

## Rate-limit headers

Braze documents `X-RateLimit-Limit`, `X-RateLimit-Remaining` and `X-RateLimit-Reset` (UTC epoch seconds) on its responses, and `X-RateLimit-Retry-After` (seconds) on some 429s.
Without a scope there is nothing to key a gauge on, so the domain declares no parser.
The caller waits out a 429 for `X-RateLimit-Retry-After`, or until `X-RateLimit-Reset` without it.
The counter is `egress_api_requests_total` with `domain="braze"`.

## Auth

`Authorization: Bearer <REST API key>`, the customer's key, which PostHog keeps only for the length of one import.
A key Braze doesn't know gets a 401. A key without the permission an endpoint needs gets a 403, `{"message": "Access Denied"}`, which doesn't name the permission.
Braze has no endpoint that lists a key's permissions, so the import's check asks each endpoint for an ID that doesn't exist and reads a 403 as a missing permission.
That assumes Braze checks the permission before it validates the request, which the docs don't say and no real workspace has confirmed yet (unverified).

## Sources

- [API basics](https://www.braze.com/docs/api/basics/): the instance list and REST hosts, bearer auth, and that permissions are only shown in the dashboard.
- [Errors and responses](https://www.braze.com/docs/api/errors/): 401 for an unknown key or the wrong instance, 403 for missing permissions, 429 when rate limited.
- [API rate limits](https://www.braze.com/docs/api/api_limits/): 250,000 requests an hour by default, the shared limit of the export, template, content block, email and subscription endpoints, the `/users/export/ids` limits, and the `X-RateLimit-*` headers, including `X-RateLimit-Retry-After`.
- [Export users by segment](https://www.braze.com/docs/api/endpoints/export/user_data/post_users_segment/): 100 concurrent exports, one export per segment at a time.
- [Export users by identifier](https://www.braze.com/docs/assets/api/openapi/users_export_ids.yaml): the 401 `Invalid API key` and 403 `Access Denied` bodies.
