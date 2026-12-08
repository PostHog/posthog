# Outbound egress: rate limiting, observability, transport

General-purpose controls for the calls PostHog makes _out_ to third-party APIs.
Every new third-party API that PostHog code calls belongs here as a `<domain>/` package (see [Adding a new egress domain](#adding-a-new-egress-domain)), whoever owns the credential, never hand-rolled around `requests`.
A customer credential that several PostHog jobs use at the same time needs a gated domain, because pacing inside one job cannot see the others.
Data warehouse sources are the exception: each vendor keeps its own client on the sources SDK, so a new source stays a vendor-only PR.
A vendor uses a domain only through an SDK re-export, such as `slack_request`, when PostHog owns the credential or several jobs share its quota.
The `/routing-outbound-api-calls` agent skill holds the full routing table.
Three lanes, one per subpackage:

- **`limiter/`**: shared, Redis-backed budgets so every worker process draws from one limit and PostHog stays inside an external API's rate limit, with priority lanes so bulk traffic can't starve critical traffic. The budgets run on the `posthog/rate_budgets/` engine; `limiter/` adds the lanes and the decision metric.
- **`observability/`**: the metrics analog, with request volume plus the API's own rate-limit headers, on one Prometheus metric set.
- **`transport/`**: the HTTP client that composes the other two. Each request is gated _and_ recorded by construction, so no caller can bypass either.

This is _outbound_ egress: what PostHog sends.
It is unrelated to `posthog.rate_limit`, which throttles _inbound_ DRF requests from clients.
The egress limiter is for calls to third-party APIs.
A budget PostHog's own pipeline shares across pods, such as a Kafka produce rate or sends to capture, uses `posthog/rate_budgets/`, and its README has the table for choosing between the limiters.

All three lanes are domain-free.
Each third-party API is a domain under its own subpackage, and that subpackage's `README.md` holds the facts about the API: its identity, budget, lanes and callers, rate-limit headers, and auth.
`github/` is the reference domain.
Read a domain's `README.md` before changing that domain.

## Non-goals

This section records what egress does not do, and why.
Each item below was a real proposal.

**Egress does not store response data.**
The limiter keeps control state about a budget, which stays O(1) per scope and expires on its own, so its footprint does not grow with traffic.
A response body is the opposite, because its footprint tracks request volume.
The test is the entry count, not the entry size.
A small entry per URL still grows with the number of URLs, so a store of validators fails this the same way a store of bodies does.
Storing either therefore needs a size budget, an eviction policy, and a store of its own.
The shared Django cache is not that store, because it also serves the request path.
Cache what a caller needs in that caller's own cache, where the data is already smaller and better shaped than the raw response.

**Egress does not hide an API's response semantics from callers.**
A transport that replays a `304` as a `200`, or an error as an empty result, leaves the caller unable to act on what the API said.
Classify the response instead, and hand the caller a typed result it can act on.
"No call site changes" is not a reason to break this. If a caller has to know that nothing changed, change the caller.

**Egress does not decide what a caller should request.**
A caller that fetches data it does not need is a product bug, and the limiter only makes that bug cheaper to survive.
Fix the request pattern first, then measure what is left.

## Rate limiting

### Using it

A consumer identifies a budget with a limiter key shaped `{domain}:{scope}:{id}`, for example `github:installation:123`.
Go through the domain's gate, never the backing library:

```python
from posthog.egress.limiter.policies import Priority
from posthog.egress.github.limiter import consume_github_installation_sync

if not consume_github_installation_sync(installation_id, priority=Priority.BATCH, source="warehouse"):
    # Budget exhausted: back off and retry, defer, or drop. The limiter never blocks or sleeps.
    raise SomeRetryableError(...)
```

`acquire` (async) and `consume_sync` (sync, for callers outside an event loop) both return `True` if the call fits the shared budget and `False` if it would exceed it.
They are **non-blocking**: the caller decides what to do on `False`.
Each domain wraps the key construction in a thin gate like the GitHub helper above.
Hoglint's `core-package-surface` rule treats each domain's `limiter.py` as a public module, next to its `transport.py` and clients, so code outside egress imports the gate and pacing helpers from there without a ledger line.
A domain's `observability.py` stays private.

### Pacing (for callers that can wait)

Getting denied is recoverable but wasteful: the caller learns nothing about _when_ the budget frees, so it backs off blind, and the budget it already spent stays spent.
A caller that can wait (a bulk import walking pages, not a request serving a person) should instead ask how long to wait and not get denied at all:

```python
pace = get_outbound_rate_limiter().pace_seconds(key, priority=Priority.BATCH)
if pace > 0:
    ...  # the caller owns the wait; the limiter never sleeps
```

`pace_seconds` returns **0 while a window still holds more than half of that priority's allowance**, so a short run is never slowed for a budget it cannot dent.
Below that it spreads the allowance that is left over the time left in the window, which is the interval that keeps the caller admitted instead of shed.
It reads the same reserved floors admission does, so a `BATCH` caller paces off the share it may actually take, not the whole window.
A caller that keeps several calls in flight also asks `admission_interval_seconds(key, priority=...)` for the gap between admissions that fits its share of every window, and waits for whichever of the two is longer.
`pace_seconds` reads the window, so it cannot see calls the caller admitted but has not consumed yet; the interval comes from the policy alone and holds through that gap and through a store outage.

Two things it is not.
It is **advisory**: `acquire`/`consume_sync` remain the only authority on whether a call is admitted, so a bug here cannot over-admit.
And it is not a wait-for-reset: these are sliding windows, which free continuously, so waiting for a reset would idle for a whole window to get budget that was arriving all along.
A store failure answers 0 rather than raising, because pacing sits in front of every gated call and the in-memory fallback's headroom is one process's, not the shared budget's.

### Budgets (policies)

A budget is a `RatePolicy`: one or more `(count, period_seconds)` limits enforced _together_, so a policy can cap the hour and smooth per-minute bursts on the same key.
Each domain registers its policy with `register_policy(domain, provider)`.
A provider takes the full limiter key and runs at acquire time, so the budget follows settings changes and per-scope state rather than freezing at import.
Most domains use `per_minute_and_hourly_policy`, which reads a per-minute and an hourly ceiling from settings.
A domain with a documented limit over another window, such as a per-day quota, uses `per_minute_and_window_policy` and passes `window_seconds` (`86400` for a day) instead of writing its own provider.

Where the provider publishes a limit, the budget stays under it, so the caller's reactive backoff absorbs drift (clock skew, multi-process races, traffic PostHog does not count).
Where the provider publishes none, the budget is an operator ceiling on spend, meant to be raised in settings as real traffic grows.

### Priority lanes

Priority (`CRITICAL` / `NORMAL` / `BATCH`) controls how sheddable a call is when the budget gets tight.
All priorities draw from the _same_ per-key counter.
The lane only changes how much headroom must stay free for the call to be admitted (a _reserved floor_), so deferrable bulk traffic (`BATCH`) is denied before critical traffic as the budget fills, without ever splitting the budget into separate buckets.
Admission tests `n + reserve` but only consumes `n`.

Every policy gets `DEFAULT_RESERVE` unless it passes its own: `BATCH` calls are denied once 70% of a window is consumed and `NORMAL` at 90%, while `CRITICAL` may use the full budget.
A policy passes `reserve={}` only when no higher-priority traffic exists to protect, and its limiter docstring says why.
`test/test_domains.py` lists the flat domains, so a new flat policy needs a reviewed change to that list.

A denied sheddable call raises the domain's `EgressBudgetExhausted` subclass.
A denied `CRITICAL` call proceeds, and the API's own 429 is the backstop.

`EgressClient.request` and `AsyncEgressClient.request` take `priority` with no default, so every helper names a lane.
A `<domain>_request` helper defaults to a sheddable lane, because a caller that passes no lane gets the default and a `CRITICAL` call is never shed.
A caller that needs `CRITICAL` passes it explicitly. `test/test_domains.py` fails a helper whose `priority` defaults to `CRITICAL`.

### Backend

The `posthog/rate_budgets/` engine holds the budget: a sliding-window counter over Redis, shared across worker processes, O(1) memory per key, self-expiring, no background grooming.
`RatePolicy` extends the engine's `BudgetPolicy` with the reserve map and `scope_in_metrics`, and egress policies live in the engine's registry.
`OutboundRateLimiter` turns the call's priority into the engine's `hold_back` through the reserve map, calls the engine, and records the decision.
When Redis is unavailable the engine degrades to a per-process in-memory counter, shrunk by `in_memory_divider` so N processes don't together allow N× the shared limit.
That fallback is best-effort: **the consumer's reactive backoff (e.g. honoring a 429) is the real backstop**, and the limiter is a proactive smoother on top.
All library and Redis specifics live in `posthog/rate_budgets/backends.py`, so the facade and consumers stay backend-agnostic and the algorithm stays swappable.

## Egress observability

Every domain records each request through one `EgressObservability`, so request volume and the API's rate-limit headers land on one metric set, whichever subsystem made the call.
A new domain records on the shared family through `shared_egress_metrics("<domain>")` and declares no counter or gauge of its own:

- **Counter** `egress_api_requests_total`: request volume, always recorded, including errors, rate-limited responses, and transport exceptions that raise before a response. Labeled `domain, scope, method, endpoint, status_code, source`.
- **Gauges** `egress_api_rate_limit_remaining`, `egress_api_rate_limit_limit` and `egress_api_rate_limit_reset_timestamp_seconds`: last-observed budget headroom parsed from the API's response headers. Labeled `domain, scope, resource`, with no `source`, because the budget is shared across sources. They use `multiprocess_mode="mostrecent"`, so the last response any worker process saw wins. Only a domain that declares a header parser sets them, and it parses only headers the API documents.
- **Decisions** (`outbound_rate_limit_decisions_total`): one sample per limiter admission, labeled `domain, scope, source, priority, granted`. `scope` is the id segment of the limiter key, the same value the domain's request counter records, so a denial joins to the budget owner it hit. A policy opts in with `scope_in_metrics=True`, as the GitHub policies do; any other domain records an empty `scope`, so a key scoped per PostHog team adds no series per team.

The domains that shipped before the shared family keep their own metric names (for example `github_integration_api_requests_total`, labeled `<scope>, method, endpoint, status_code, source`), so existing dashboards stay valid.
The recorder fills labels by position, so `EgressMetrics` refuses a counter or gauge that declares them in another order, or a gauge whose scope label differs from the counter's.

A scope is a label value, so a record-only domain that sends a customer's token passes no scope and records an empty one, which keeps one series per endpoint instead of one per customer.
The `source` label (e.g. `integration`, `visual_review`, `warehouse`) carries per-subsystem attribution.
Endpoint labels are normalized to bound cardinality: `default_normalize_endpoint` templates out numeric ids, and a domain with other ids in its paths passes its own normalizer, so raw-URL callers don't mint one label per id.

The base transports also emit an experimental OpenTelemetry client span for every outbound request.
The span uses the shared `egress.*` attributes and the domain adds only API-specific attributes.
It records the final response host after redirects, marks HTTP error responses, and records only the
exception type when a request fails so credentials cannot enter trace attributes.
A gated call records the limiter's decision as `egress.admission.granted`, so a denied `CRITICAL` call that proceeds shows `false`; an identity-blind call has no admission attribute.

Harmonic also records `harmonic_api_request_duration_seconds` from the start of an HTTP request through response headers, and `harmonic_api_admission_wait_seconds` for waits in the bulk client's pacing loop, including time queued for the pacing lock.
The request duration excludes the local admission wait and response-body parsing.
Both are one-offs, marked as such in `harmonic/observability.py`, and request duration moves into the base clients once a second domain needs it.
The weekly Salesforce sweep allows 24 company lookups in flight; each outbound request still draws from the shared BATCH budget.

## Transport

`transport/transport.py` holds three bases:

- **`EgressClient`**: gate, request, record, for a sync domain with a budget. A subclass sets `observability`, draws from its budget in `_consume`, and names its `EgressBudgetExhausted` subclass.
  A call with no scope raises `ValueError` before it reaches the limiter or the network. A domain with identity-blind callers sets `unscoped_calls_skip_gate = True` on its client, and those calls are recorded without a gate (see `github/` and `notion/`).
- **`RecordedEgressClient`**: request and record with no gate, for an API that publishes no request limit a rate budget can model. `slack/` and `openai_auth/` use it.
- **`AsyncEgressClient`**: the gated algorithm over aiohttp. `harmonic/` uses it.

A domain exposes a `<domain>_request` helper over its client, and may add a typed client for the few endpoints its callers use (see `firecrawl/client.py`).
A domain whose callers go through a vendor SDK hooks the SDK instead (see `slack/client.py`).
Every client is token-agnostic: the caller passes its own credentials.
Response handling, such as what to do on a 403 or 429, stays with the caller.

### Callers that may wait

`transport/patient.py` holds `PatientCaller`, exported from `posthog.egress.transport`, an opt-in loop around one `<domain>_request` call for a caller that may wait: a background job, an import step, or a Temporal activity.
It waits and sends again when the budget sheds the call, retries a connection that never opened, and a 5xx only for a call that is safe to resend, with a capped, fully jittered backoff, and waits for a 429 as long as the vendor asks.
When a 429 or a 5xx asks for a wait over the policy's cap, the call fails at once with `RequestedWaitTooLong`, which carries the requested seconds, so the caller or its task retries later instead of sending inside the vendor's window.
`read_retry_after` in `transport/retry_after.py` reads that wait from `Retry-After`, as seconds or an HTTP-date.
A domain whose vendor sends its own reset header passes its own reader as `RateLimitWaits.read_wait_seconds`.
A `PatiencePolicy` sets every count and cap, and the caller passes the `sleep` it may use.
A policy with `deadline_seconds` stops with `WaitPastDeadline` when a wait would end past that many seconds from the start of the call.
A caller whose deadline spans many calls, or covers waits that the caller owns, passes a `sleep` that stops at it instead.
A redirect and any other 4xx go back to the caller at once.
A 5xx, a read timeout, or a connection dropped after the request went out is not retried either, because the vendor may have run the call, and a retry could repeat a write or spend a paid call twice. A policy for a caller whose calls are all reads, or carry the vendor's idempotency key, sets `safe_to_resend`. `max_sends` caps the sends of one call across 5xx retries and 429 waits together.
An error that leaves the loop names only the error type and the HTTP status, never the URL, a header or the body.
`PatientCaller.admit` runs only the budget waits, for a caller that wraps a typed client such as Firecrawl's `scrape`.
`read_capped_body` reads a streamed body up to a byte cap.

Do not use it in a web request: a person is waiting, so that caller sheds or fails fast instead.
The limiter itself still never sleeps.

The `vendor-api-hosts-go-through-egress` semgrep rule in `.semgrep/rules/devex/` fails CI on any string in `common/`, `ee/`, `posthog/` or `products/`, outside `posthog/egress/`, that names the API host of a domain, whatever client would send it.
So the host lives only in a private constant in the domain's `transport.py`, such as `_API_URL`, and a `<domain>_request` helper takes a path, such as `/v1/search`.
The helper joins the two with `api_url` from `transport/transport.py`, which refuses a path that does not start with `/` or that names a host.
Tests and `products/warehouse_sources/sources/**` are excluded, because standalone warehouse sources run on the customer's credentials and keep their own clients.
GitHub is the exception: warehouse sources call it on PostHog's App installations, so `github-api-hosts-in-warehouse-sources-go-through-egress` covers GitHub hosts there.
`posthog/test/repo_invariants/test_egress_vendor_host_rule.py` fails a domain whose host constant the rule does not match.
The rule leaves out `raw.githubusercontent.com`, because the Content Security Policy and public asset links name it; `posthog/test/repo_invariants/test_egress_vendor_host_rule.py` exempts that one constant.
`slack-api-calls-go-through-egress` also fails a plain Slack SDK `WebClient`, because the SDK builds the URL itself.
No rule covers another language.

The rule reads literal strings only.
It does not see a host that comes from settings, from a URL in a vendor response, or from an SDK default.
What it does guarantee is the first hop: a domain helper builds it from its private base and a checked path.
The helpers also refuse redirects, so a credentialed call never follows a `Location` to another host. The base clients raise `EgressRedirectRefused`, a `RequestException`, for a redirect answer, so callers handle it as a failed call. Two domains follow redirects on purpose: `slack_file_request` follows Slack file redirects itself and checks every hop against its host allowlist, and GitHub follows its job-log and tarball redirects, because requests drops `Authorization` on a cross-host hop and GitHub sends no other credential header.

## The one identity rule

Everything keys on the **budget owner in the external API's own id space**: for GitHub the App **installation id**, because that is what GitHub meters.
It is **never** a PostHog DB row id (`Integration.id`).
Several PostHog integration rows can point at the same installation (multiple projects, one org), and GitHub gives that installation one shared budget: key a gauge by the row and one real budget splits into N flip-flopping series; key by the installation and you get one true series.
Per-caller attribution is the `source` label's job, not the identity's.

An identity that must not reach a metric label in plain form, such as a token, is hashed first (see `browserless/`).
A caller with no identity in scope passes no scope: it records the counter only and skips both the limiter and the gauges.
A gated client refuses such a call unless it sets `unscoped_calls_skip_gate`, so a single-account domain passes a constant scope such as `"default"`.

## Shared mechanisms

A mechanism that more than one domain could use lives in the shared layer, never in a domain.
The shared layer is the base clients in `transport/transport.py`, the recorder in `observability/` and the limiter in `limiter/`.
Tracing, request timing, retries and response recording are such mechanisms.
A domain only fills the hooks the bases define: its identity, its budget, its metric names and its header parser.

A reference domain such as `github/` is the layout that the next domain copies.
Code added to it gets copied into every later domain under new names, and the domains that exist already never get it.
Add the mechanism to a base instead, so that every domain gets it with no domain code.

When only one domain can ever use something, keep it in that domain and mark it.
Put a `# One-off:` comment that says why no other domain needs it, then a `# nosemgrep: shared-mechanisms-stay-out-of-egress-and-ingress-domains` line.
That semgrep rule fails CI on tracing, on histograms, and on a counter or gauge declared outside `EgressMetrics(...)` in a domain package, so an unmarked one does not land.

## Adding a new egress domain

Add a `<domain>/` subpackage and work through this list.
The `/routing-outbound-api-calls` agent skill names the reference domain to copy and carries the decisions behind each step.

1. **Choose the base.** `EgressClient` when the API publishes a limit or bills per call, `RecordedEgressClient` when only telemetry is useful, `AsyncEgressClient` for an aiohttp client.
2. **Pick the identity** in the external API's id space (see [The one identity rule](#the-one-identity-rule)).
3. **For a gated domain, add `limiter.py`.** Register a policy (usually `per_minute_and_hourly_policy`) and a thin gate that builds the `{domain}:{scope}:{id}` key. Keep the default reserve unless no higher lane exists; a flat policy needs a docstring reason and an entry in `test/test_domains.py`.
4. **Add `observability.py`** with one `EgressObservability` built from `shared_egress_metrics("<domain>")`, so the domain records on the shared `egress_api_*` family under its own `domain` label and declares no counter or gauge. The name must match the directory, and `test/test_domains.py` fails one that does not. Always pass `endpoint_normalizer=`: `default_normalize_endpoint` when the paths carry only numeric ids, the domain's own otherwise. `test/test_domains.py` fails a shared-family domain that leaves it out. Pass a header parser only when the API documents its rate-limit headers. On the shared family, an endpoint label that carries a customer id (a slug, a sending domain, a hex id) mints series that every domain's queries pay for, so the domain's transport test asserts that two different customer URLs give the same endpoint label. A shipped domain keeps its own metric names.
5. **Add `transport.py`** with the client subclass and a `<domain>_request` helper whose `priority` defaults to a sheddable lane. `test/test_domains.py` checks every module of a domain package, so a client in `client.py` gets the same checks. A new package under `posthog/egress/` that is not a domain goes into `_SHARED_PACKAGES` there.
6. **Add `README.md`** with the sections the other domains use: Identity, Budget, Lanes and callers, Rate-limit headers, Auth, Sources. Sources links the vendor page behind each limit, cost, and header claim. `test/test_domains.py` fails without the README or its Sources section.
7. **Test the real policy** for any claim about which lane sheds first. A test that patches the gate cannot see a missing reserve.
8. **Add the host to `vendor-api-hosts-go-through-egress`**, so a raw call to the vendor fails CI. Keep the host in a private constant in `transport.py`, and let the helper take a path (see [Transport](#transport)). A domain whose host the customer configures stays out of the rule and goes into the exemption set in `posthog/test/repo_invariants/test_egress_vendor_host_rule.py`.

Keep the subpackage free of `posthog.models` imports, and remember the limiter is non-blocking: the caller owns the back-off.
