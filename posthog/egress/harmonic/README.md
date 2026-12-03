# Harmonic egress

## Identity

Harmonic meters one account-wide rate limit, and an instance holds a single `HARMONIC_API_KEY`.
Every call draws from one budget under the key `harmonic:account:default`.

## Budget

A single per-second ceiling read from settings at acquire time: `HARMONIC_EGRESS_PER_SECOND_BUDGET` (default 15).
Harmonic documents a limit of 10 requests per second for most endpoints, with a 429 above it.
Search agent and Scout task creation have lower limits of their own, and PostHog calls neither.
The default sits above that on purpose. The `BATCH` reserve floors to 4 of 15 units, so the bulk lane is admitted up to 11 calls a second, next to the documented rate.

## Lanes and callers

The default reserve ladder applies, and it matters here, because the lanes carry very different traffic:

- `CRITICAL`: signup enrichment, its recheck, and the ICP re-enrichment sweep, inside a short Temporal activity budget.
- `BATCH`: work that yields to them. These are the Salesforce enrichment sweep and its debug run, the daily enrichment status poll, and the `backfill_harmonic_ownership` command.

The client is `ee/billing/salesforce_enrichment/harmonic_client.py`.
`AsyncHarmonicClient` and `HarmonicEnrichmentProvider` take no default lane, so every caller passes one. A call to `harmonic_request` without one gets `NORMAL`, so it can be shed.
The status poll lets a shed reach its Temporal activity retry. A batch that stays shed keeps its URNs for the next daily run.
The bulk sweep paces with `pace_seconds_harmonic` and `admission_interval_harmonic` rather than getting denied.
It keeps up to 24 company lookups in flight while each request draws from the shared budget.
It paces every request, the `www.` fallback included, at 80% of the `BATCH` share.
The limiter decides each call in a worker thread after the pacing admits it, so a sweep paced at the full share has no headroom for that delay.
A denied call raises `HarmonicEgressBudgetExhausted`. A caller that folds exceptions into an enrichment miss must catch it first, or a throttled lookup gets recorded as a company Harmonic does not know.

## Rate-limit headers

Harmonic documents `X-Ratelimit-Limit-Second` and `X-Ratelimit-Remaining-Second` on every response, and they feed the `harmonic_api_rate_limit_{limit,remaining}` gauges, with `account` as `resource`.
Production has recorded no value on either gauge, although the recording path sets them for this scope and the worker exports gauges.
Check a live response with the API key before you build a dashboard or tune the budget on them.
Harmonic documents no reset header, so the domain declares no reset gauge.
The counter is `harmonic_api_requests_total`.
`harmonic_api_request_duration_seconds` measures the HTTP request through response headers after admission. It labels source, priority, endpoint, and response or exception outcome.
`harmonic_api_admission_wait_seconds` measures the bulk client's pacing wait, including time queued behind its pacing lock. It labels source and priority. A pacing caller records it through `record_admission_wait_harmonic` in `limiter.py`, next to the pacing helpers.
Unknown sources and endpoints use an `other` label to keep the metric series bounded.

## Auth

The caller sends the key in the `apikey` header, never as a URL query parameter, because a URL-borne key leaks into aiohttp exception telemetry.

## Transport

Harmonic is the async domain: it subclasses `AsyncEgressClient`, because its client speaks aiohttp, and the caller supplies its own `aiohttp.ClientSession`.

## Sources

- [API reference, rate limit](https://console.harmonic.ai/docs/api-reference/introduction#rate-limit): the per-second limit, the lower endpoint limits, and the headers. The page renders only with JavaScript, so open it in a browser.
