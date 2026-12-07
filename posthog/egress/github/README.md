# GitHub egress

GitHub is the reference domain.
Every GitHub API call in the codebase goes through it.

## Identity

The GitHub App **installation id**, because GitHub meters the rate limit per installation.
Several PostHog integration rows can share one installation, and they all draw on its one budget.
The limiter keys are `github:installation:<id>`, `github_search:installation:<id>`, and `github_code_search:installation:<id>`.
PostHog's own shared token (`settings.GITHUB_TOKEN`) has no installation, so a caller that budgets it passes `POSTHOG_SHARED_TOKEN_SCOPE_ID` from `limiter.py` in place of an installation id.

## Budget

GitHub meters its REST resources on separate per-installation counters, so this domain registers three limiter domains, and the transport routes each request to its meter by URL:

- `github`: the `core` resource (5,000–15,000/hour), scaled to the installation's real tier. `api_request` persists each installation's last-observed core `X-RateLimit-Limit` (only trusted installation-token responses feed this), and the policy budgets 90% of it for the hour with a proportional per-minute smoothing cap. Unobserved installations fall back to `GITHUB_EGRESS_HOURLY_BUDGET` (13,500) and `GITHUB_EGRESS_PER_MINUTE_BUDGET` (750) until their first recorded response. Both settings are ceilings that tier scaling can only lower.
- `github_search`: the `search` resource, a static 27/minute under GitHub's real 30/minute.
- `github_code_search`: the `code_search` resource (`/search/code`), a static 8/minute under GitHub's real 10/minute.

The two search budgets are static because GitHub's search limits do not depend on the plan tier, so there is no tier to observe.
GraphQL routes to `core`. GitHub meters GraphQL by points, which a request counter cannot model, so charging it to `core` errs conservative.

## Lanes and callers

Tasks validates PR links for Slack runs without a preset repository on `NORMAL`, with source `tasks_slack_pr` and the run's GitHub credentials.
The Tasks agent egress API executor uses `BATCH` with source `agent_egress_github`, the published installation token and its installation ID. Before charging the shared core or search budget, it charges an agent allowance keyed by the same installation and resource across all teams and executions. The `github_agent_read*` policies take one tenth of each shared window, rounded down with a minimum of one, and keep the default priority reserve. Unknown core tiers use 5,000/hour rather than the largest tier. This is a conservative initial operator allocation, not measured capacity. Successful core responses update the shared observed tier. A shed call returns a retry delay; the executor does not retry inline or substitute another credential.
Opted-in agent egress enrollment uses the existing App-JWT path to mint repository-scoped read tokens. Those calls record volume under `integration`; they do not consume an installation budget. The API publisher reserves the whole batch against `github_agent_mint:app:<client_id>` on BATCH before minting. `GITHUB_AGENT_MINT_PER_MINUTE` (30) and `GITHUB_AGENT_MINT_PER_HOUR` (300) are conservative operator ceilings with the default reserve, not GitHub's published quota. Retry-After sets a shared App cooldown; concurrent responses can extend it but cannot shorten it. Other App callers keep their existing behavior. Refresh uses the existing Tasks credential schedule; a failed refresh retains the previous grant only until its original expiry.

All three budgets use the default reserve ladder.
Every GitHub client (`GitHubIntegration`, `UserGitHubIntegration`, `GitHubIntegration.first_for_team_repository`) and every `github_request` call must pass `priority` and `source`.
There is no default lane and no default source, so a new caller has to pick both.
Pick `CRITICAL` only when a person or a correctness path waits on the call, because the limiter never sheds it.
Use one stable snake_case `source` per subsystem, so the egress metrics show who spends the installation budget.
Deferrable background callers construct their client on the `BATCH` lane (`GitHubIntegration(integration, source=..., priority=Priority.BATCH)`; `api_request` also takes a per-call override).
A shed sweep stops for the cycle and resumes on the next scheduled run.
A caller that walks pages, such as the warehouse source, paces with `github_installation_pace_seconds` instead of getting denied.
The warehouse source's page fetches run on `BATCH`, while its repository validation and webhook management run on `NORMAL`, because a person waits on them. Customer Analytics feature-request link and resume lookups also run on `NORMAL` because an editor waits for the current issue state. Signals refreshes the stored pull request review decision from GitHub webhooks on `BATCH`; the inbox can keep the last known value when the lane is shed and update it after a retry. Its scheduled Monitoring completion sweep also closes linked PRs and tracker issues on `BATCH`, retaining completion requests and deferring the sweep when the installation budget or provider rate limit denies delivery.
Self-driving onboarding probes one repository per installation on `NORMAL` during activation and on `BATCH` during background completion checks. Failed probes back off without exhausting the completion polling window.
Saved Self-driving repository selections refresh expired visibility metadata on `BATCH` before reuse. A failed refresh leaves visibility unknown.
The Signals scout report tools read the author of each new source issue a report names (source `signals_reviewers`) on `NORMAL`, because the report write waits on the read. A shed or failed read adds no reviewer and does not fail the write.
The GitHub-optional Self-driving pilot checks implementation repository access (source `signals_github_optional`) on `NORMAL` for manual PR creation and on `BATCH` for automatic implementation. Unavailable access blocks implementation while research from project data remains available.
The ownership file reader (`posthog/ownership/`, source `ownership_github_api`) runs on `NORMAL` where a person waits for a board or a snapshot list, and on `BATCH` for the scheduled digests and report generation. Its GraphQL reads charge `core`, as every GraphQL call does, and so does the one compare call per new head commit that lets it reuse cached files.
The repository cache behind repository selection (`posthog/models/integration_repository_cache.py`) runs on `BATCH` for Signals reports and on `NORMAL` when a person waits in Slack. It reads each repository's `pushed_at` from the installation's repository listing, refreshed when older than ten minutes, and calls GitHub only for repositories pushed since their last sync. A shed call waits for the limiter's pace and tries again.
The branch picker serves its cached branch list at once. When the list is older than ten minutes, a background task lists the branches again on `BATCH`, waiting for the limiter's pace before each page. Only a repository with no cached list is listed inside the request.
Workload identity looks up a repository's ID and exact name (source `workload_identity`) on `NORMAL`, because a person waits in the trusted workload settings or `hog ci setup`. It asks through the team's installation first, then identity-blind with PostHog's shared token, and reports a public repository only.
Engineering analytics downloads one job's log (source `job_logs`) on `NORMAL` when a person opens that job in the CI explorer, and on `BATCH` in the scheduled failed-job log collection.
Its daily test census downloads each connected repository's tarball (source `owners_census`) on `BATCH`, gated on the installation's budget. A shed download skips that repository until the next daily run.
Code email source detection (source `transactional_email_source`) runs one exact code search per installation on `BATCH` after a team's code sends under a new `template_key`, then reads at most 20 candidate files per installation on `core`. A shed search does not link the key, and the task searches once more 50 minutes later. The same search runs on `NORMAL` when a person clicks **Find in GitHub** on the email's page and waits for the candidate files. A shed search there returns an error that asks them to try again in a minute.
Stamphog reads the author-familiarity blame and history (GraphQL) and the pull request's commit messages on `BATCH`, because both signals are advisory: a shed call leaves them out of that review.
Its merge base read (compare) stays on `CRITICAL`, because the review checkout needs it.
Its Broadcast request card refreshes read the pull request and its reviews on `NORMAL`, and a shed refresh retries later.
The knowledge writer merge check (source `knowledge_writer`) reads each master merge's pull request and diff on `NORMAL`, because a merge whose reads are shed on all three attempts, one and then two minutes apart, is recorded as failed and never checked. Its search of the docs repository for a pull request that already covers the merge runs on `BATCH` and reads at most ten pull request file or comment lists. A shed read retries with the check; on the final attempt, or past a cap, the search stops and marks the verdict low confidence instead of failing the check. Its replay CLI sends the same reads through `github_request` with a personal token, so they record volume only.
The Tasks infrastructure admin reads the sandbox version pin and recent image build runs on `NORMAL`, using a regional cache. When the GitHub App is configured, it discovers the `PostHog/posthog` installation and mints an ephemeral token restricted to that repository with Contents and Actions read permissions. Calls share the installation budget. Deployments without App credentials retain the shared-token behavior.
Error tracking resolves a stack frame's source file link (source `error_tracking`) with one code search on `NORMAL`, because a person waits on the issue page. It searches with PostHog's shared token first, budgeted under `POSTHOG_SHARED_TOKEN_SCOPE_ID`, so the shared token's searches stay inside GitHub's code search limit. The budget is shared by every project, so one busy project can still use most of it. A shed or failed shared-token search falls through to the project's own installation, also on `NORMAL`, and a shed search there returns not found.
Self-driving PR browsing (`signals_pr_browser`) searches the caller’s authored PRs on `NORMAL` (cached for one minute) and refreshes stale installation repository caches in the background on `BATCH`. Budget exhaustion returns a retryable unavailable response. PR monitoring (`signals_monitor_pr`) verifies the requested PR on `NORMAL`.

The `BATCH` floor on the `core` resource is **demand-responsive**, because a reserve is only worth holding against traffic that exists.
An installation whose only consumer is a bulk one (a warehouse backfill of a repository nothing else touches) would otherwise forfeit 30% of its hourly budget to contention that never arrives, and the hourly budget is what decides whether a large backfill finishes in one run.
So a non-`BATCH` `core` call writes a short-lived per-installation marker (`note_interactive_demand`), and the policy holds the full 70% floor only while that marker is present; without it `BATCH` falls back to a 10% floor, the same floor `NORMAL` keeps.
Three details make that safe: the marker is written on the attempt rather than the outcome, so a _denied_ interactive call still counts; the floor matches `NORMAL`'s rather than dropping toward zero, so an unopposed backfill can never saturate the window past the point where the first interactive call would itself be denied, regardless of the marker it just wrote; and an unreachable cache reports demand as present, so a cache outage cannot hand the whole budget to bulk traffic.
The two search resources keep the flat default ladder, because they are metered on their own counters and core demand says nothing about them.

## Rate-limit headers

`X-RateLimit-Remaining`, `X-RateLimit-Limit`, `X-RateLimit-Reset` and `X-RateLimit-Resource` feed the `github_integration_api_rate_limit_{remaining,limit,reset_timestamp_seconds}` gauges, labeled `installation_id, resource`.
The counter is `github_integration_api_requests_total`, labeled `installation_id, method, endpoint, status_code, source`.
Async calls canceled after admission and before response headers use `status_code="cancelled"`; cancellation during admission does not count as an HTTP request.
Endpoint labels template out owner/repo, numeric ids, commit SHAs, and free-form tails (file paths, compare refs), so `/repos/{owner}/{repo}/statuses/{sha}` stays one series.

## Auth

`github_request` is token-agnostic (installation token, user token, PAT, or PostHog's shared token) and stateless:

```python
from posthog.egress.github.transport import github_request
from posthog.egress.limiter.policies import Priority

resp = github_request(
    "GET",
    f"/repos/{repository}/pulls",                 # API path with optional query; never a URL
    source="visual_review",
    headers={"Authorization": f"Bearer {token}"},  # caller owns auth; the client adds Accept + API version
    installation_id=installation_id,               # budget owner; None = identity-blind (records volume only)
    priority=Priority.CRITICAL,                     # CRITICAL never blocks; sheddable lanes raise on denial
)
```

`github_request` takes an API path, which goes through the shared `api_url` check; it raises `ValueError` for a path that does not start with a single `/` or that could change the host.
The transport prepends the private `_API_URL`, so the GitHub API host is named only in this package, and the recorder still sees the full URL.
A caller that follows a `Link` header `next` URL or a URL from a GitHub payload converts it with `github_api_path(url)`, which refuses any host but `https://api.github.com`.
Files on `raw.githubusercontent.com` go through `github_raw_request(method, path, ...)`, gated and recorded the same way.

`raise_if_github_rate_limited` and `GitHubRateLimitError` (GitHub's own 429, the reactive twin of `GitHubEgressBudgetExhausted`) live in `transport.py` for callers that want to raise and retry.
The model-coupled `GitHubIntegrationBase.api_request` layers the installation-token lifecycle (proactive refresh, 401 refresh-retry, rate-limit raising, per-instance `source` attribution) on top. Hold an integration, call that. Hold a bare token, call `github_request`.
The shared `vendor-api-hosts-go-through-egress` semgrep rule fails any string outside `posthog/egress/` that names `api.github.com` or `uploads.github.com`, whatever client would send it.
It does not cover `raw.githubusercontent.com`, which the Content Security Policy and public asset links name, so review is the only check on raw-host calls.
A caller that needs a pooled session, such as a threaded fetch, takes it from `github_api_session(pool_size)` or `github_raw_session(pool_size)`.
Unlike the other domains, GitHub requests follow redirects, because job logs and tarballs redirect to download hosts; `requests` drops `Authorization` on a redirect to another host, and GitHub callers send no other credential header.

`async_github_request` takes an aiohttp session and an API path and uses the same installation budgets, headers and telemetry.
It runs agent and installation admission in four worker threads and optional quota-cache writes in a separate two-thread pool. A canceled caller releases its request slot, but the callback keeps its pool permit until it finishes. Excess admission calls fail closed without queuing. Quota writes run outside the request deadline, with one active write and one replaceable pending observation per installation, across at most two installations per process. Excess writes are skipped while retaining the local quota observation. A late admission result cannot send an HTTP request. Local admission failures do not count as failed upstream HTTP requests.
The Tasks executor also permits only one unfinished admission callback per team. Cancellation keeps that permit occupied until the callback finishes, so one team cannot fill the pool by repeatedly disconnecting.
The Tasks API executor uses one total timeout covering both admission gates, agent retry-delay lookup, connection, header handling and streamed body reads. Installation-budget refusal returns a fixed 60-second retry delay without another cache lookup.
Its session disables automatic retries and ambient credentials. The shared `EnvironmentProxyRequest` class selects the configured environment proxy for each requested URL, including `NO_PROXY` exclusions, and rejects explicit proxy settings instead of forwarding their credentials to another proxy.
HTTP connections share pending DNS lookups within each event loop. A dedicated four-worker pool bounds DNS work across all loops in the process. A timed-out caller leaves the lookup counted until it finishes; excess destinations fail closed. Temporary-loop shutdown does not wait for those workers. Sessions, credentials and TLS contexts remain request-local.
CA bundles retain Requests' precedence: `REQUESTS_CA_BUNDLE`, then `CURL_CA_BUNDLE`, then Requests' packaged CA bundle. The async path requires a PEM file, loaded before entering the event loop. Hashed CA directories are refused because OpenSSL reads them lazily during the handshake. Requests' urllib3 TLS defaults retain certificate and hostname verification without common-name fallback.
The executor disables decompression on its connector for both proxy CONNECT replies and GitHub responses. The connector uses the pinned aiohttp protocol factory; real-proxy tests cover that private hook. It requests uncompressed responses, rejects unexpected encodings and publishes successful quota-header observations before reading the body. A slow body cannot republish an older tier after a newer response, though the shared cache does not provide global observation ordering. Header-confirmed rate limits retain their retry delay without reading the body. Quota-cache writes are best effort, with 200 ms socket and connection timeouts; a failed write retains the local observation.
An encoded 403 with only a body-level throttle signal is rejected as an invalid response. Quota-cache socket limits do not bound DNS resolution; a resolver stall retains one of the two write permits after HTTP has stopped, without consuming admission capacity.
Explicit Redis timeout arguments take precedence over URL options. The quota writer also disables retries; callers without explicit timeouts retain URL-configured behavior.

The test suite supplies a mock upload writer and flow-control protocol only inside aioresponses. Version 0.7.9 does not yet set them up for aiohttp 3.14. Real client responses use the upstream constructor unchanged.

## Identity-blind callers and the PAT scope decision

Some callers have no installation in scope.
The important one is a warehouse source authenticated with a **personal access token (PAT)**: a customer's own token on the customer's own budget, disconnected from any PostHog installation (PostHog's shared token is the other; its callers stay identity-blind unless they pass `POSTHOG_SHARED_TOKEN_SCOPE_ID`).
These record the counter only, under an empty `installation_id`, and skip both the limiter and the gauges.
`GitHubClient` sets `unscoped_calls_skip_gate` for them; a gated client without it refuses a call with no scope.
The counter still sums correctly, but identity-blind callers are **not distinguishable from one another**: every PAT lands on the same empty series, and writing headroom to a shared empty gauge would let unrelated tokens clobber each other.

The scope line:

- PAT request-**volume** telemetry is in scope and shipped (aggregate only).
- PAT rate-limit **headroom** and PAT **limiting** are deferred, to revisit.

Both need the same missing piece: a per-token identity (a hash of the token) to key on.
The headers are already on the response, so it needs no request restructuring, but a token-hash label is higher-cardinality than an installation, so it's a deliberate choice, not a default.
`GithubEgressIdentity` is the seam where such a key would thread through.

## Caveats

The cache-hit counter in `github_integration_base` is a separate concern (which rows are reading a warm cache) and legitimately keys by the integration row, not by the installation. It is not egress-budget telemetry.
The caches it counts are installation-scoped, so a row can record a hit on an entry another row on the same installation filled.

## Sources

- [Rate limits for the REST API](https://docs.github.com/en/rest/using-the-rest-api/rate-limits-for-the-rest-api): installation limits and the `x-ratelimit-*` headers.
- [GitHub App endpoints](https://docs.github.com/en/rest/apps/apps): repository installation lookup and restricted installation tokens.
- [Search](https://docs.github.com/en/rest/search/search): the search and code search limits per minute.
