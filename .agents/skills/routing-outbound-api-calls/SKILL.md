---
name: routing-outbound-api-calls
description: >
  Use before adding or changing Python code that calls a third-party HTTP API from PostHog (a vendor
  REST call, a vendor SDK client, a scraping or enrichment service), and before adding or changing a
  domain under posthog/egress/: its budget, priority lanes, identity, metrics, or rate-limit headers.
  Routes the call to an existing egress domain, a new gated domain, or a new record-only domain, says
  when a data warehouse source uses egress at all, names the reference domain to copy, and lists the
  tests that catch a missing priority reserve.
  Trigger terms: egress, outbound API, third-party API, vendor client, new vendor, customer token,
  shared token, rate limit, 429, Retry-After, budget, priority lane, BATCH, reserve, EgressClient,
  RecordedEgressClient, github_request.
---

# Routing outbound API calls

`posthog/egress/` owns every outbound third-party API call outside the data warehouse sources, whoever owns the credential, and the shared budgets those sources draw on.
[`posthog/egress/README.md`](../../../posthog/egress/README.md) is the reference for the mechanisms, and each domain's own `README.md` holds the facts about that API.
This skill holds the procedure and the traps.

## Route first

| Situation                                                                                                                                              | Route                                                                                                                                                                                                                                                                                                                                                                                                                   |
| ------------------------------------------------------------------------------------------------------------------------------------------------------ | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| A vendor calls PostHog (an inbound webhook)                                                                                                            | `/adding-inbound-webhooks`                                                                                                                                                                                                                                                                                                                                                                                              |
| A secret-URL webhook (a Slack incoming webhook, an interactivity `response_url`)                                                                       | Out of scope. The URL is the credential, so it must never become a metric label.                                                                                                                                                                                                                                                                                                                                        |
| Throttling requests that reach PostHog's own API                                                                                                       | `posthog/rate_limit.py`, not egress                                                                                                                                                                                                                                                                                                                                                                                     |
| A budget that needs burst capacity, refunds, or a real per-caller `Retry-After`                                                                        | `/using-redis-token-buckets`                                                                                                                                                                                                                                                                                                                                                                                            |
| A data warehouse source under `products/warehouse_sources/sources/<vendor>/`                                                                           | Keep the client in the vendor folder, built on the sources SDK, so the PR stays vendor-only. Use egress only when PostHog owns the credential or several PostHog jobs share the quota. Then the vendor imports the domain's helper from the SDK, as `slack_request` is imported. The domain or the SDK re-export lands first in its own PR, and the data warehouse team decides. See `/implementing-warehouse-sources`. |
| A warehouse source outside the vendor folders calls an API that has a domain                                                                           | Call `<domain>_request` with a tracked session whose adapter retries are off (`make_tracked_session(retry=Retry(total=0))`), as the GitHub source does, and retry above that call. Adapter retries would resend after admission, outside the budget and the metrics.                                                                                                                                                    |
| A domain for the API exists. Check `ls posthog/egress/*/README.md`, and search for the API's host                                                      | Call its `<domain>_request` helper or typed client. Read its README for identity and lanes. Never add a second client.                                                                                                                                                                                                                                                                                                  |
| Any other new third-party API. Pick the base with the rows below                                                                                       | New domain under `posthog/egress/`, from the first call                                                                                                                                                                                                                                                                                                                                                                 |
| PostHog owns the credential, and the vendor publishes a request limit or bills per call                                                                | Gated domain: `EgressClient`, or `AsyncEgressClient` for an aiohttp client                                                                                                                                                                                                                                                                                                                                              |
| PostHog owns the credential, and the vendor publishes no request limit that a rate budget can model                                                    | Record-only domain: `RecordedEgressClient`                                                                                                                                                                                                                                                                                                                                                                              |
| The customer owns the credential, and other PostHog work can draw on the same vendor quota at the same time, a second job of the same feature included | Gated domain. Every attempt goes through the gate, because pacing inside one caller cannot see the others. See Identity below for the scope.                                                                                                                                                                                                                                                                            |
| The customer owns the credential, and no other PostHog work draws on the same quota                                                                    | Record-only domain. The caller honors `429` and `Retry-After`.                                                                                                                                                                                                                                                                                                                                                          |

The first matching row wins.
When you are unsure which quota a call draws on, find the answer in the vendor's documentation before you pick a row.

## Decide before you write code

Write these four answers into the domain `README.md` first.
Take each answer from the vendor's documentation or from production traffic, never from a sibling domain.

1. **Identity.** The budget owner in the vendor's own id space: an installation, an account, a fleet. Never a PostHog row id. A secret identity goes through `scope_fingerprint` before it becomes a scope. For a customer credential, write down which principal the vendor meters for each auth mode, such as a bot, a workspace or an account. Key on that principal's id. Key on the token through `scope_fingerprint` only when one token maps to one quota, and remember that a rotated token gets a new key. Keep such scopes out of metric labels unless a dashboard needs them.
2. **Budget.** A documented vendor limit means the budget stays under it. No documented limit means an operator ceiling on spend, read from settings. When the API already has a caller, check its peak requests per scope per minute and per hour before you pick numbers.
3. **Lanes.** Keep the default reserve: `BATCH` is denied at 70% of a window, `NORMAL` at 90%. Pass `reserve={}` only when every caller runs on one lane, say why in the limiter docstring, and add the domain to `_FLAT_DOMAINS` in `posthog/egress/test/test_domains.py`. Give every caller an explicit lane: a person waiting gets `NORMAL`, background work gets `BATCH`. A call built from user-controlled input never runs `CRITICAL`, because `CRITICAL` is never shed.
4. **Headers.** Parse only the rate-limit headers the vendor documents, and declare a gauge only for those. A header with an undocumented encoding (epoch or seconds) gets no gauge.

## Source every vendor fact

A limit, a cost, a quota, a header name, or a claim that a header is absent is a vendor fact.
Each one goes into the domain `README.md` with its evidence under `## Sources`. `test_domains.py` fails a README without that section.

- **Cite the vendor's own page.** A PR description, a sibling domain, a code comment, a blog post, or a search-result summary is not a source. Open the page it points at and cite that.
- **Render docs that need JavaScript.** WebFetch returns an empty shell for a single-page docs site and can get a 429. Open the page in a headless browser (the Playwright MCP) or fetch the site's `llms-full.txt`. A docs site that renders nothing is not proof that the vendor documents nothing.
- **Write "unverified" when no source loads.** Never turn an unchecked fact into a confident sentence.
- **Check the gauges after the first deploy.** Query the domain's rate-limit gauges once the domain has traffic. An empty gauge means the headers do not reach PostHog, even when the docs say they do.
- **Rule out your own code before you blame the vendor.** Before you write that a header does not arrive, confirm three things: the recorder passes a scope, the parser reads the documented name, and the process exports other gauges.

## Build a new domain

Work through "Adding a new egress domain" in the egress README.
Copy the closest reference domain for the file layout:

| Shape                                | Reference                        |
| ------------------------------------ | -------------------------------- |
| Sync, gated, with rate-limit headers | `posthog/egress/github/`         |
| Sync, gated, no rate-limit headers   | `posthog/egress/firecrawl/`      |
| Record-only, no gate                 | `posthog/egress/openai_auth/`    |
| Async (aiohttp)                      | `posthog/egress/harmonic/`       |
| Vendor SDK                           | `posthog/egress/slack/client.py` |

The reference domains shipped before the shared `egress_api_*` metric family, so each declares its own metrics.
Copy their layout, not their `EgressMetrics(...)`.

- **Copy the layout, not the numbers.** Redo the four decisions above for the new API. A copy keeps the reference's settings defaults, lane defaults, and header names.
- **Let the base client record.** The client sets `observability = <domain>_egress`, built from `shared_egress_metrics("<domain>")` with the directory name. Do not add `record_<domain>_response` wrappers.
- **Add a mechanism to the base, never to one domain.** Tracing, request timing, retries and recording go into the base clients in `transport/transport.py`, so every domain gets them. A reference domain is the next domain's template, so a mechanism added there spreads under new names. A true one-off stays in the domain with a `# One-off:` comment that says why, then a `# nosemgrep: shared-mechanisms-stay-out-of-egress-and-ingress-domains` line. See "Shared mechanisms" in the egress README.
- **Record a new domain on the shared family, and keep shipped metric names stable.** A new domain declares no counter or gauge, so its series sit under `domain="<domain>"` on `egress_api_*`. Dashboards and alerts query a shipped domain's own metrics by name, so those never move.
- **Keep `posthog.models` imports out of the domain package.**
- **Keep the domain at the wire.** A domain holds admission, recording, the SDK hook if any, and typed calls for the endpoints its callers use. Credential storage and refresh, authorization checks, and turning a response into product data stay with their owner. For example, rendering a Notion page as Markdown stays in the product, and `LinearIntegration` keeps its workspace permission checks.
- **The limiter never blocks.** The caller catches `<Domain>EgressBudgetExhausted` and backs off, defers, or degrades. A caller that folds exceptions into "not found" must catch it first.
- **A caller that walks pages paces** with `pace_seconds` and `admission_interval_seconds` instead of getting denied.
- **A caller that may wait wraps its `<domain>_request` in `PatientCaller`** from `posthog.egress.transport` instead of a hand-rolled retry loop. See "Callers that may wait" in the egress README.
- **Add the host to `vendor-api-hosts-go-through-egress`.** Keep the host in a private constant in the domain's `transport.py`, let `<domain>_request` take a path and join the two with `api_url`, and add the host to the rule's regex in `.semgrep/rules/devex/`. `posthog/test/repo_invariants/test_egress_vendor_host_rule.py` fails a host constant the rule does not match. Never export the host: a caller that imports it can send a raw call that the rule cannot see.

## Change an existing domain

- Update the domain `README.md` in the same PR when its identity, budget, lanes, callers, or headers change.
- Never rename a shipped metric or label.
- A move between a flat and a laned policy changes production behavior. Compare the domain's peak traffic with the new thresholds and state the result in the PR.
- A new caller of an existing domain passes its lane explicitly and goes into the domain README's callers.
- A budget that is not a third-party API, such as a Kafka produce rate or sends to capture, is not an egress domain. It registers a `BudgetPolicy` in `posthog/rate_budgets/`, which has no lanes and no egress metric.

## Tests

Invoke `/writing-tests` first. In this package, these tests earn their place:

- **Transport wiring.** Call the real `<domain>_request` against a fake vendor: `responses.RequestsMock` (or `aioresponses`) answering with the documented response, and its rate-limit headers if the domain declares gauges. Assert what the fake received, the domain's counter, any gauges, and that a secret never reaches a label. To prove the gate, set a per-minute budget of 1 and delete the key's counters from `get_client()`, the per-process fake Redis that earlier tests share. Then the first sheddable call reaches the fake, and the second raises `<Domain>EgressBudgetExhausted` without reaching it.
- **Settings names.** Assert `resolve_policy(key).limits` under `override_settings`. The `getattr` defaults silently swallow a misspelled setting.
- **Header parsing.** One parser case per documented header, plus garbage values.
- **Lanes, only for a domain that overrides the reserve.** Use the real policy through `OutboundRateLimiter(RateBudgetLimiter(LimitsBackend()))` (both in `posthog/rate_budgets/`) and a unique key.

These do not:

- **A lane claim proven with a patched gate.** A test that patches `consume_*_sync` to return `False` passes when the policy has no reserve at all.
- **A per-domain copy of the default-ladder test.** `test_outbound_rate_limiter.py` covers the ladder, and `test_domains.py` pins the flat domains.

## Traps this package already hit

- **A fake gate.** `CRITICAL` plus a huge budget, or `_consume` that always returns `True`. Use `RecordedEgressClient` instead.
- **A missing scope.** A gated client raises on a scope of `None` or `""`, so a single-account domain passes a constant scope such as `"default"`. Setting `unscoped_calls_skip_gate` to silence the error turns the gate off for those calls; only a domain with identity-blind callers sets it.
- **The helper lane.** `EgressClient.request` takes no default `priority`, but a helper's own default is unchecked unless the helper is named `<domain>_request`. Give every helper a sheddable default.
- **Header names guessed from another vendor.** Firecrawl shipped gauges for GitHub-style `X-RateLimit-*` names that Firecrawl never documented, and they never recorded a value.
- **A vendor fact copied from a PR description.** Open the vendor page, even when the page needs a browser to render.
- **A caller from an unmerged PR documented as if it exists.**
- **A domain added as a side effect of a product PR, with no README.** `test_domains.py` fails it. Write the README rather than skipping the test.
- **Position words and hand-kept lists in docs** ("like the two above", "the second domain"). They break when the next domain lands.
