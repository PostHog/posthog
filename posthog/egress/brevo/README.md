# Brevo egress

Calls to Brevo's API v3 (`https://api.brevo.com/v3`), the email and marketing tool formerly called Sendinblue.

## Identity

None. Calls pass no scope, so they record request volume only.
Brevo meters each limit per account, and the only caller holds a customer's API key for one import run without reading the account id first.

## Budget

None: calls are recorded, never gated (`RecordedEgressClient`).
The customer owns the key, and one import run at a time reads one account, so no other PostHog job shares that budget through this domain.
The Brevo data warehouse source in `products/warehouse_sources/sources/brevo/` keeps its own client, as data warehouse sources do, and can draw on the same account's limits.
The caller therefore honors every `429` and slows down when a response's `x-sib-ratelimit-remaining` reaches zero.

Brevo's documented limits for the lowest plan tier, per account:

| Endpoints                                                                                                            | Limit                                |
| -------------------------------------------------------------------------------------------------------------------- | ------------------------------------ |
| `/v3/contacts/*`                                                                                                     | 36,000 an hour and 10 a second       |
| `/v3/smtp/*`, except sends and `blockedContacts`                                                                     | 300 an hour                          |
| `GET /v3/smtp/blockedContacts`                                                                                       | 3,600,000 an hour and 1,000 a second |
| Every endpoint the table on Brevo's page doesn't name, such as `/v3/account`, `/v3/senders` and `/v3/emailCampaigns` | 100 an hour                          |

## Lanes and callers

No lanes, because nothing is gated.
`BrevoClient` in `products/messaging/backend/services/brevo_client.py` is the caller, with the source `messaging_provider_import`.
It reads a customer's domains, templates, campaigns, contacts, lists and blocked contacts when they import from Brevo into Workflows.

## Rate-limit headers

Brevo sends `x-sib-ratelimit-limit`, `x-sib-ratelimit-remaining` and `x-sib-ratelimit-reset` on every response.
The domain declares no gauges, because calls carry no account scope and one series would mix every customer's limits.
`x-sib-ratelimit-reset` is "expressed in the granularity unit (typically seconds)", so its unit is not fixed.
The caller reads it as seconds and caps the wait.
The counter is `egress_api_requests_total` with `domain="brevo"`.
The endpoint label templates numeric ids out of the path, such as a list id.

## Auth

An `api-key` header holding the customer's API key. The key never reaches a label.
`brevo_request` takes a path and adds the header itself, so the key only goes to Brevo's API host, and it never follows a redirect.

## Sources

- [Brevo API, how it works](https://developers.brevo.com/docs/how-it-works): the base URL `https://api.brevo.com/v3/`, the `api-key` header, `401` for an invalid or missing key, `403` with the code `permission_denied` for a key without access.
- [Brevo API limits](https://developers.brevo.com/docs/api-limits): the per-endpoint limits in the table above, and `429 Too Many Requests` past a limit.
- [Brevo rate limit headers](https://developers.brevo.com/docs/limit-headers): the three `x-sib-ratelimit-*` headers on every response, and the reset unit quoted above.
