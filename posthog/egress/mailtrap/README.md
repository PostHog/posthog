# Mailtrap egress

Calls to Mailtrap's account API at `https://mailtrap.io/api/...`, the paths that take no account id because the token picks the account.

## Identity

The budget owner is the Mailtrap account behind the token.
Mailtrap meters the contacts and suppressions APIs per account, and its general limit per token.
A customer can start imports in two projects with tokens for the same account, and both read it at the same time.
So the caller reads `GET /api/accounts` once and keys the gate on the account's `id`.
The caller refuses a token that lists more than one account, such as an organization token, because PostHog can't tell which account the token's reads count against, and keying them on the token would give one account two budgets.
The same value is the `scope` label on `egress_api_requests_total`. Imports are rare and short, so the series stay few.

The `GET /api/accounts` read itself comes before PostHog knows the account, so its budget is keyed on `mailtrap_token_scope(token)`, a hash of the token.
Its metrics record under the fixed scope `token`, so made-up tokens add no series.
Every call is gated: no call passes without a scope.

## Budget

Each Mailtrap API with a limit of its own gets its own policy in `limiter.py`, all keyed `<policy>:account:<scope>`:

| Policy                  | Paths                                                       | Budget               | Setting                                          |
| ----------------------- | ----------------------------------------------------------- | -------------------- | ------------------------------------------------ |
| `mailtrap_suppressions` | `/api/suppressions`                                         | 10 a minute          | `MAILTRAP_EGRESS_SUPPRESSIONS_PER_MINUTE_BUDGET` |
| `mailtrap_contacts`     | `/api/contacts` and below, such as `/api/contacts/lists`    | 200 a minute         | `MAILTRAP_EGRESS_CONTACTS_PER_MINUTE_BUDGET`     |
| `mailtrap`              | everything else, such as `/api/accounts` and `/api/domains` | 150 every 10 seconds | `MAILTRAP_EGRESS_PER_10_SECONDS_BUDGET`          |

Each budget is Mailtrap's documented limit.
Mailtrap meters the general limit per token, so keying it on the account is stricter when one account has several tokens.
Mailtrap also counts every request against the per-token limit, the contacts and suppressions reads included, so a contacts or suppressions call draws on its own policy and on `mailtrap` too. Pacing waits for the tighter of the two.
The customer's own scripts and the data warehouse Mailtrap source (`products/warehouse_sources/sources/mailtrap/`) draw on the same account limits without going through this gate, so the caller still honors a 429.

## Lanes and callers

The default reserve applies, so a `BATCH` call is shed once 70% of a window is spent.
No call runs `CRITICAL`, because every call sends a customer's token.

The caller is `MailtrapClient` in `products/messaging/backend/services/mailtrap_client.py`, with `source="messaging_provider_import"`, when a customer imports from Mailtrap into Workflows:

- `BATCH`: the import steps, which read suppressions, contacts, contact lists, templates and domains. Before each call the caller waits for the longer of `admission_interval_mailtrap` and `pace_seconds_mailtrap`. On `MailtrapEgressBudgetExhausted` it waits and tries again, a few times, then fails the step so Temporal retries it later.
- `NORMAL`: the token check, which runs inside an API request while the customer starts the import. It reads the account first, then probes each step's data on that account's budget. It makes one attempt per call and fails at once on a 429, a shed call or an error, so it never waits inside the request.

## Rate-limit headers

Mailtrap documents no rate-limit headers, so the domain has no header parser and its gauges stay empty.
Unverified: responses seen in testing carry `x-ratelimit-limit` and `x-ratelimit-remaining`, but Mailtrap's rate limit page doesn't name them, so nothing reads them.
A request past a limit gets `429 Too Many Requests`.

The domain records on the shared family: `egress_api_requests_total{domain="mailtrap"}`.
The caller's paths carry no ids, so the endpoint label uses the default normalizer.

## Auth

An `Api-Token` header holding the customer's token. The token never reaches a label.
`mailtrap_request` takes a path of plain segments under `/api/` (letters, digits, `-` and `_`, checked by `mailtrap_api_path` in `limiter.py`) and sends it to the private `_API_URL` in `transport.py`, so no setting can send the token to another host, and no dot segment or encoded character can reach an endpoint other than the one the budget was charged for.
It never follows a redirect, because the token header would go to the redirect target, and the caller fails a 3xx at once rather than retrying it.
Its session doesn't prepare the next request of a redirect either, because requests reads the whole redirect body to do that, before the caller can check the status or cap the download.
Tests point the client at a fake server with `patch.object(transport, "_API_URL", fake_url)`.
PostHog deletes the token when the import ends. Storing it stays in the product.

## Sources

- [Rate limits](https://docs.mailtrap.io/api-docs/rate-limits): 150 requests every 10 seconds per API token, 200 a minute per account for the contacts API, 10 a minute per account for the suppressions API, and `429 Too Many Requests` past a limit. No rate-limit headers are named.
- [List accounts you have access to](https://docs.mailtrap.io/api-docs/account-management/accounts/list-account-s-you-have-access-to): `GET /api/accounts`, the `Api-Token` header, each account's `id`, and that an organization token lists every account in the organization.
