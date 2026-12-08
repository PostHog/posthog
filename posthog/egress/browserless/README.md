# Browserless egress

## Identity

The **fleet**: a hash of host and token together, under the key `browserless:fleet:<hash>`.
Either alone is wrong.
The same credential against a different host is a different set of workers, and a self-hosted fleet often carries no token, which would collapse every such deployment onto one budget if the token were the whole identity.
The fleet is also what actually runs out: two callers pointed at one Browserless draw from one pool of workers whatever product they serve, so a narrower key would let each stay inside its own limit and still exhaust the fleet between them.
The hash keeps the token out of the metric label.

## Budget

Browserless meters **concurrent sessions**, not requests, and a session is held for the whole page load: a few seconds for a screenshot, tens of seconds for a Lighthouse audit.
A load over the concurrency limit waits in a queue, and a load that finds the queue full gets a 429.
So the budget counts browser loads asked of one fleet, and the ceilings are small next to an API budget:

- `BROWSERLESS_EGRESS_PER_MINUTE_BUDGET` (default 120)
- `BROWSERLESS_EGRESS_HOURLY_BUDGET` (default 2,000)

## Lanes and callers

The default reserve ladder applies, because callers differ sharply in urgency.
Heatmap screenshots (`products/web_analytics/backend/tasks/heatmap_screenshot.py`) run `NORMAL`, because somebody is watching a spinner.
A background consumer should run `BATCH`, so that it is shed first and leaves headroom for the render a person is waiting on.
Signals Lighthouse audits (`products/signals/backend/scout_harness/tools/lighthouse.py`) run `BATCH` for that reason: an audit holds a session for tens of seconds where a screenshot holds one for a few.
A denied call raises `BrowserlessEgressBudgetExhausted`; the heatmap caller maps it to its existing retryable error, under its own failure cause, so a busy fleet is not read as a broken one.

## Heatmap renderer network policy

Set `HEATMAP_BROWSERLESS_ISOLATED_URL` only after you verify the Browserless fleet enforces public-only browser egress.
The policy must check destinations at connection time, including redirects and subresources.
It must deny access to non-public IPv4 and IPv6 addresses, including loopback, link-local addresses, and private services on the browser's own network.
Do not allow direct connections that bypass the policy.
The bundled Browserless container does not meet this requirement by default.

A policy outside the renderer's container cannot deny loopback.
A Kubernetes NetworkPolicy, a security group, and an egress proxy see only the traffic that leaves the container, and a request to `127.0.0.1` or `[::1]` does not leave it.
Browserless listens on loopback in that container.
Deny loopback in the browser itself.
For example, send all of Chrome's traffic through a filtering proxy, and add `<-loopback>` to `--proxy-bypass-list`, because Chrome skips the proxy for loopback without it.

Verify the policy from inside the browser, not from the network configuration.
Render each of these through the fleet, and confirm that no render shows the page:

- a link-local address, such as `http://169.254.169.254/`
- a loopback address on the port Browserless listens on
- the address of a private service that the renderer's network can route to
- a public hostname that resolves to one of those addresses
- a public page that redirects to one of those addresses, and one that loads it in a frame

Without this setting, PostHog does not send heatmap screenshot requests to Browserless.
This applies to on-demand renders, prewarming, and screenshot history.
Set `HEATMAP_BROWSERLESS_ISOLATED_TOKEN` to the isolated fleet's token if it requires one.
Lighthouse audits use the same fleet unless `LIGHTHOUSE_BROWSERLESS_URL` and `LIGHTHOUSE_BROWSERLESS_TOKEN` name another one.
An audit runs inside a web request, so the web processes need these settings too.
PostHog no longer reads `HEATMAP_BROWSERLESS_URL` and `HEATMAP_BROWSERLESS_TOKEN`.

## Rate-limit headers

Browserless documents none, and a live response from the hosted fleet carries no `X-RateLimit-*` and no `Retry-After`.
Its `X-Response-*` headers describe the page it fetched, not the API's budget, so the domain declares no gauges.
The counter is `browserless_requests_total`, labeled `scope, method, endpoint, status_code, source`.

## Auth

The token stays in the URL's query string, because Browserless REST routes do not accept an `Authorization` header.
`browserless_request` also takes the token separately, so the fleet can be fingerprinted without parsing the URL.

## Sources

- [Built-in queueing system](https://docs.browserless.io/enterprise/long-queues): the concurrency limit, the queue, and the 429 when the queue is full.
- [#92939](https://github.com/PostHog/posthog/pull/92939): a live hosted-fleet response with no rate-limit headers.
