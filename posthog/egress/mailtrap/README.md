# Mailtrap egress

Calls to Mailtrap's account API at `https://mailtrap.io/api/...`, the paths that take no account id because the token picks the account.

## Identity

The budget owner is the Mailtrap account behind the token.
Mailtrap meters the contacts and suppressions APIs per account, and its general limit per token.
A customer can start imports in two projects with tokens for the same account, and both read it at the same time.
So the caller reads `GET /api/accounts` once and keys the gate on the account's `id`.
A token that lists more than one account, such as an organization token, is keyed on `scope_fingerprint(token)` instead, because PostHog can't tell which account the token's reads count against.
The same value is the `scope` label on `egress_api_requests_total`. Imports are rare and short, so the series stay few.

The token check is the exception.
It probes a token the customer just typed in, before PostHog knows the account, so it passes no scope, records under an empty one and draws on no budget.

## Budget

Each Mailtrap API with a limit of its own gets its own policy in `limiter.py`, all keyed `<policy>:account:<scope>`:

| Policy                  | Paths                                                       | Budget               | Setting                                          |
| ----------------------- | ----------------------------------------------------------- | -------------------- | ------------------------------------------------ |
| `mailtrap_suppressions` | `/api/suppressions`                                         | 10 a minute          | `MAILTRAP_EGRESS_SUPPRESSIONS_PER_MINUTE_BUDGET` |
| `mailtrap_contacts`     | `/api/contacts` and below, such as `/api/contacts/lists`    | 200 a minute         | `MAILTRAP_EGRESS_CONTACTS_PER_MINUTE_BUDGET`     |
| `mailtrap`              | everything else, such as `/api/accounts` and `/api/domains` | 150 every 10 seconds | `MAILTRAP_EGRESS_PER_10_SECONDS_BUDGET`          |

Each budget is Mailtrap's documented limit.
Mailtrap meters the general limit per token, so keying it on the account is stricter when one account has several tokens.
Mailtrap also counts every request against the per-token limit, the contacts and suppressions reads included, and this domain charges each call to one policy only. An import reads at a few requests a second at most, far under 150 every 10 seconds.
The customer's own scripts and the data warehouse Mailtrap source (`products/warehouse_sources/sources/mailtrap/`) draw on the same account limits without going through this gate, so the caller still honors a 429.

## Lanes and callers

The default reserve applies, so a `BATCH` call is shed once 70% of a window is spent.
No call runs `CRITICAL`, because every call sends a customer's token.

The caller is `MailtrapClient` in `products/messaging/backend/services/mailtrap_client.py`, with `source="messaging_provider_import"`, when a customer imports from Mailtrap into Workflows:

- `BATCH`: the import steps, which read suppressions, contacts, contact lists, templates and domains. Before each call the caller waits for the longer of `admission_interval_mailtrap` and `pace_seconds_mailtrap`. On `MailtrapEgressBudgetExhausted` it waits and tries again, a few times, then fails the step so Temporal retries it later.
- `NORMAL`, unscoped: the token check, which runs inside an API request while the customer starts the import.

## Rate-limit headers

Mailtrap documents no rate-limit headers, so the domain has no header parser and its gauges stay empty.
Unverified: responses seen in testing carry `x-ratelimit-limit` and `x-ratelimit-remaining`, but Mailtrap's rate limit page doesn't name them, so nothing reads them.
A request past a limit gets `429 Too Many Requests`.

The domain records on the shared family: `egress_api_requests_total{domain="mailtrap"}`.
The caller's paths carry no ids, so the endpoint label uses the default normalizer.

## Auth

An `Api-Token` header holding the customer's token. The token never reaches a label.
`mailtrap_request` takes a path under `/api/` and sends it to the private `_API_URL` in `transport.py`, so no setting can send the token to another host.
It never follows a redirect, because the token header would go to the redirect target, and the caller fails a 3xx at once rather than retrying it.
Tests point the client at a fake server with `patch.object(transport, "_API_URL", fake_url)`.
PostHog deletes the token when the import ends. Storing it stays in the product.

## Sources

- [Rate limits](https://docs.mailtrap.io/api-docs/rate-limits): 150 requests every 10 seconds per API token, 200 a minute per account for the contacts API, 10 a minute per account for the suppressions API, and `429 Too Many Requests` past a limit. No rate-limit headers are named.
- [List accounts you have access to](https://docs.mailtrap.io/api-docs/account-management/accounts/list-account-s-you-have-access-to): `GET /api/accounts`, the `Api-Token` header, each account's `id`, and that an organization token lists every account in the organization.
