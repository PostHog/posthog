# PostHog docs

Reports about a docs page, sent by the `docs-report` function of posthog.com.

## Headers

- `webhook-signature` carries the signature.
- `webhook-id` carries the delivery id.
- `webhook-timestamp` carries the time of sending, in seconds.

## Signature scheme

Standard Webhooks: HMAC-SHA256 over `{webhook-id}.{webhook-timestamp}.{body}`, base64 encoded, with the prefix `v1,`.
A delivery older or newer than five minutes is refused.

## Delivery id and event type

The delivery id comes from `webhook-id`.
The event type is the `type` field of the body, which is `docs_report`.

## Apps and secrets

One app, `default`.
The secret is the Django setting `DOCS_REPORT_WEBHOOK_SECRET`, a base64 key that posthog.com holds as `DOCS_REPORT_SECRET`.
A setting that is not base64 reads as unset.

## Quirks

The signature proves that posthog.com sent the report, not who wrote it: the form is open to anyone, so the body is untrusted text.
`retry_status` is 503 because the sender shows the reader a failure on a non-2xx.
It does not send the report again by itself.
A missing secret and a bad signature both answer 403 with an empty body.

## Consumers

`knowledge_writer_docs_reports`, declared in `products/knowledge_writer/backend/webhook_consumers.py`.

See the [Endpoints table](../README.md#endpoints).
