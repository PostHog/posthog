# PostHog docs

Pings that a docs feedback scout run recorded its findings, sent by a CDP webhook destination on `$scout_structured_output`.

## Headers

- `webhook-signature` carries the signature.
- `webhook-id` carries the delivery id.
- `webhook-timestamp` carries the time of sending, in seconds.

## Signature scheme

Standard Webhooks: HMAC-SHA256 over `{webhook-id}.{webhook-timestamp}.{body}`, base64 encoded, with the prefix `v1,`.
A delivery older or newer than five minutes is refused.

## Delivery id and event type

The delivery id comes from `webhook-id`.
The event type is the `type` field of the body, which is `docs_feedback_ready`.
The body also carries the scout's `run_id`.

## Apps and secrets

One app, `default`.
The secret is the Django setting `DOCS_REPORT_WEBHOOK_SECRET`: base64 keys, newest first and comma-separated (`<new>,<old>`).
A ping signed with any of the keys verifies, so the CDP destination can move to a new key while Django still accepts the old one.
An entry that is not base64 is skipped, and a setting with no valid entry reads as unset.

## Quirks

The ping carries no findings: the consumer reads the scout's record through Signals, so the body only names a run.
`retry_status` is 503 so the destination sends the ping again.
A missing secret and a bad signature both answer 403 with an empty body.
The endpoint sits behind `DocsFeedbackWebhookThrottle`, a per-IP cap from `posthog.rate_limit` that runs before verification.

## Consumers

`knowledge_writer_docs_feedback`, declared in `products/knowledge_writer/backend/webhook_consumers.py`.

See the [Endpoints table](../README.md#endpoints).
