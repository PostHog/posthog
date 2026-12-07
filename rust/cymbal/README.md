# Cymbal, for error tracking

You throw 'em, we catch 'em.

Cymbal owns the HTTP ingress and full processing pipeline (fingerprinting,
suppression, Kafka producers, issue linking). The binary runs in one of three
modes selected by `CYMBAL_MODE` (default `processing`): the processing
pipeline, the `cymbal.resolution.v1` gRPC symbol-resolution service
(`CYMBAL_MODE=resolution`), or the Kafka notification consumer
(`CYMBAL_MODE=notifications`). The notification consumer starts the matching
Temporal lifecycle workflow for every issue-created, issue-reopened, or
issue-spiking notification. Issue-created is capped per team per hour (see
[Issue-created rate limit](#issue-created-rate-limit-notifications-mode)).

## Shared exception counters (processing mode)

`modes/processing/ledger.rs` counts a team's batch of exceptions per issue in one script call and returns the recent counts.
Rules that limit or alert on exceptions decide from that result, so they do not need Redis keys of their own.
The adaptive ingestion stage is its first caller.

The caller chooses the windows.
A window is a number of fixed buckets of one width, for example 12 buckets of 5 minutes or 24 buckets of one hour.
Buckets follow the processing clock, not the event timestamp.

| Key | Type | Fields | Expiry |
| --- | --- | --- | --- |
| `et:c1:{team_id}:b:<width>:<bucket>` | hash | `_n`: the team's exceptions in the bucket; one field per issue ID: that issue's exceptions in the bucket | `buckets + 2` widths after the first exception in the bucket |

`<width>` is the bucket width in seconds, and `<bucket>` is the Unix time divided by the width.
The `{team_id}` hash tag keeps all the keys of a team in one slot.
The number of fields minus one is the number of issues with an exception in the bucket.
A window can also keep the team total only, in which case its buckets hold the `_n` field alone.

A rolling count is the sum of the buckets inside the window, plus the bucket before them weighted by the share of it that the window still covers.
For that reason the ledger stores one bucket more than the window holds.
The estimate assumes that the events of that oldest bucket were spread evenly.

## Adaptive ingestion (processing mode)

Adaptive ingestion marks the exceptions of a spike. It runs in shadow mode only: it never drops or samples an exception.
It is off by default.
A project is included when `ADAPTIVE_INGESTION_MODE=shadow` and its `adaptive_ingestion_enabled` setting is true.
`ADAPTIVE_INGESTION_SHADOW_TEAM_PERCENT` also includes the projects whose ID modulo 100 is below it, whatever their setting.
A query selects the same projects with `team_id % 100`, so their exceptions can be compared with the others.

The stage runs after the manual rate limits and counts the exceptions they admit, through the shared counters above.
It compares rolling counts with the project's typical day: the median of the days that had exceptions among the previous 29 UTC days.
A project has no typical day, and so no lines, until 7 of those days had exceptions.
A median over fewer days follows a new project's first days too closely.
A typical day is never taken below 1,000 exceptions a month.

| Line | An exception is over it when |
| --- | --- |
| Issue | its issue's rolling hour is above 12 typical hours and holds 20 exceptions or more, or its issue's rolling 24 hours is above 2 typical days |
| Project | the project's rolling 24 hours is above 3 typical days |

Within a batch, only the exceptions that arrive after a line is crossed are over it.

| Variable | Default | Effect |
| --- | --- | --- |
| `ADAPTIVE_INGESTION_MODE` | `off` | Set to `shadow` to record what the lines say. |
| `ADAPTIVE_INGESTION_ISSUE_HOUR_MULTIPLE` | `12` | Issue line, in typical hours per rolling hour. |
| `ADAPTIVE_INGESTION_ISSUE_DAY_MULTIPLE` | `2` | Issue line, in typical days per rolling 24 hours. |
| `ADAPTIVE_INGESTION_PROJECT_DAY_MULTIPLE` | `3` | Project line, in typical days per rolling 24 hours. |
| `ADAPTIVE_INGESTION_SHADOW_TEAM_PERCENT` | `0` | Share of projects that are included without the setting, from 0 to 100. |
| `ADAPTIVE_INGESTION_MIN_HISTORY_DAYS` | `7` | Days with exceptions a project needs before it has a typical day, from 1 to 29. |

Each exception of an included project that has a typical day gets these properties.
The lines are not stored on the exception: a query applies any threshold to the ratios.
Cymbal removes incoming properties with the `$adaptive_ingestion_` prefix, so only processing sets them.

| Property | Value |
| --- | --- |
| `$adaptive_ingestion_typical_day` | the typical day |
| `$adaptive_ingestion_issue_hour_ratio` | the issue's rolling hour divided by the typical hour |
| `$adaptive_ingestion_issue_day_ratio` | the issue's rolling 24 hours divided by the typical day |
| `$adaptive_ingestion_project_day_ratio` | the project's rolling 24 hours divided by the typical day |
| `$adaptive_ingestion_history_days` | the days with exceptions behind the typical day |

When the counters fail, the exception is kept and gets no property.
`cymbal_adaptive_ingestion_events_total` counts exceptions by outcome: `seen`, `over_issue_line`, `over_project_line`, `no_baseline`, and `error`.
When the counter calls of one worker time out 10 times in 10 minutes, the worker replaces its Redis connection, at most one time in 10 minutes.
`cymbal_adaptive_ingestion_reconnects_total` counts these replacements.

## Team database slots (processing mode)

Team database slots measure how many Postgres connections one team holds on a pod. In shadow mode it never delays or drops an exception. In enforce mode it caps a team on the lane that sent the call.
It is off by default.

A slot is the connection that Linking holds to find or create an issue when the issue cache does not know the fingerprint.
Linking takes it once for each distinct fingerprint in a batch, so a team's slot count follows its new fingerprints, not its exception volume.
The slot is taken before the wait for a pool connection, so a call that waits for the pool also counts.
Pods do not share the count, so a team whose events reach N pods can hold N times its limit across the fleet.

When a team goes over its limit, it is hot for a window.
The exceptions that arrive for a hot team in that window are counted.
In enforce mode, a main-lane call that finds its team at the limit is refused as `retry` / `team_busy`, and the main-lane exceptions of a hot team are shed before resolution. An overflow-lane call at the limit waits for a slot, up to the overflow wait after its batch started, and is refused as `retry` / `team_busy` when the wait runs out. Cymbal reads the lane from the `x-cymbal-overflow-mode` header (`redirect` is the main lane, `consume` is the overflow lane), and only for a caller that takes per-item results. A request with no lane is never capped.
A warning log names the team, at most once a minute for each team.

| Variable | Default | Effect |
| --- | --- | --- |
| `CYMBAL_TEAM_DB_SLOTS_MODE` | `off` | `shadow` records slot use. `enforce` also caps teams as described above. Any other value stops startup. |
| `CYMBAL_TEAM_DB_SLOTS` | `8` | The limit for each team on each pod. It must be at least 1. |
| `CYMBAL_TEAM_DB_SLOTS_OVERRIDES` | empty | Comma-separated `team_id:limit` pairs that replace the limit for those teams. A malformed or duplicate entry stops startup. |
| `CYMBAL_TEAM_HOT_WINDOW_SECS` | `10` | How long a team stays hot after it goes over its limit. |
| `CYMBAL_TEAM_DB_SLOTS_OVERFLOW_WAIT_MS` | `10000` | How long after its batch starts an overflow-lane call can wait for a slot. Keep it below the consumer's Cymbal timeout, so a waiting request returns before the consumer resends its events one at a time. It must be at least 1. |

| Metric | Records |
| --- | --- |
| `cymbal_team_db_slots_calls_total` | slot calls, by `outcome`: `within`, `over_limit`, `refused`, `waited` or `wait_expired`. A call that waits is counted when the wait ends. |
| `cymbal_shed_events_total` | events given back as `retry`, by `stage` and `code` (`team_busy` or `deadline_exceeded`) |
| `cymbal_team_db_slots_in_flight` | the team's count when a call takes a slot |
| `cymbal_team_db_slots_hot_events_total` | exceptions that arrive for a hot team, by `team_id`. Only hot teams get a series, up to 50 teams per pod. Later hot teams share `team_id="other"`. |
| `cymbal_team_db_slots_teams` | the teams that the pod tracks |

## Batch time budget (processing mode)

The batch time budget measures how often a `/process` batch takes longer than its budget, and where. In shadow mode it never cuts a batch short. In enforce mode it cuts main-lane batches at the deadline.
It is off by default.

The budget starts when the batch enters the exception pipeline.
Each stage runs over the whole batch before the next one starts, so a check after each stage finds the stage that was running when the budget ran out.
Linking counts the events that get an issue after the budget ran out.
In enforce mode, Resolution and Grouping are cut at the deadline, and Linking races its pool checkout against it. An event that already holds its connection runs to the end. Each shed event returns `retry` / `deadline_exceeded` to Node.

Shadow mode measures every `/process` call, so slow overflow-lane batches count too. Enforce mode applies to main-lane calls only, which Cymbal knows from the `x-cymbal-overflow-mode` header.

| Variable | Default | Effect |
| --- | --- | --- |
| `CYMBAL_MAIN_LANE_BUDGET_MODE` | `off` | `shadow` records the budget. `enforce` also cuts main-lane batches at the deadline. Any other value stops startup. |
| `CYMBAL_MAIN_LANE_BUDGET_MS` | `5000` | The budget for each batch, in milliseconds. It must be at least 1. |

| Metric | Records |
| --- | --- |
| `cymbal_main_lane_budget_exceeded_total` | batches over the budget, by the `stage` that was running when it ran out |
| `cymbal_main_lane_budget_unfinished_events_total` | events that get an issue after the budget ran out |

## Issue receipts (processing mode)

Set `CYMBAL_ISSUE_RECEIPTS_ENABLED=true` to track the last received exception for every project handled by the worker. The switch defaults to `false` for rollout. Postgres limits receipt writes to once per issue every 12 hours across workers.

Enable receipts on every processing worker before enabling `error-tracking-auto-resolve`. Watch receipt writes and connection wait during rollout. If you need to turn receipts off, disable auto-resolve and let any running sweep finish first.

## Issue-created rate limit (notifications mode)

Notifications mode caps issue-created workflow starts per team. One Redis token
bucket per team, so a team that exhausts it gets no issue-created workflow, and
therefore no embedding and no alert for new issues, until the bucket refills.

The setting is both the bucket size and the hourly refill. A team that sits idle,
spends the full bucket, then waits out the refill, gets up to twice the setting
inside one rolling hour. The sustained rate is the setting. Size Temporal worker
and embedding capacity against the peak rather than the sustained rate.

Only issue-created is charged. It is the one notification type with no ceiling of
its own, because a high-cardinality fingerprint mints issues as fast as a team
sends events. Reopens need somebody to have resolved the issue first, and spikes
already carry a per-issue Redis cooldown. Issue-created is also the only type
that runs an embedding. A throttled team therefore keeps its reopen and spike
alerts.

The gate sits in the consumer rather than in processing mode, because the
consumer is what starts the workflows. The Kafka payload carries no decision, so
a replayed notification is judged the same way every time. `start_workflow` is
idempotent on the workflow id, so a replay starts nothing, and the token it
charged is credited back. `cymbal_issue_created_rate_limit_refunds` counts those
credits, under an `error` label when the credit itself failed and the team kept
the charge.

A Redis failure while the consumer is running fails open: the notification is
admitted and `cymbal_issue_created_rate_limit_fail_open` goes up, because a
limiter outage must not silence alerts. A Redis that is configured but
unreachable at startup is fatal instead, so a pod cannot come up and quietly run
without the limit it was told to enforce.

The variables are prefixed by the service, while the metrics and the Redis key
are named for what is actually capped. Only issue-created is charged.

| Variable | Default | Effect |
| --- | --- | --- |
| `ERROR_TRACKING_NOTIFICATIONS_RATE_LIMIT_REDIS_URL` | none | Required. The service does not start without it. |
| `ERROR_TRACKING_NOTIFICATIONS_RATE_LIMIT_PER_HOUR` | `1000` | Bucket size, and the tokens a team earns back per hour. Zero or less disables the limit. |
| `ERROR_TRACKING_NOTIFICATIONS_RATE_LIMIT_KEY_PREFIX` | `@posthog/error-tracking-notifications-rate-limiter` | Key namespace. It must differ from the event limiter's prefix. |
| `ERROR_TRACKING_NOTIFICATIONS_RATE_LIMIT_BUCKET_TTL_SECONDS` | `3600` | Idle buckets expire and free the memory. A value below 3600 is raised to 3600, because a bucket takes an hour to refill and a shorter TTL would loosen the limit. |

Processing mode uses `ISSUE_BUCKETS_REDIS_URL` for spike counters, unique-issue sets, cooldown locks, and lifecycle event properties. When the event rate limiter is enabled, it uses `ERROR_TRACKING_CYMBAL_RATE_LIMITER_REDIS_URL`. Notifications mode uses `ERROR_TRACKING_NOTIFICATIONS_RATE_LIMIT_REDIS_URL` for issue-created rate limiting.

The limit covers every team. To size it before it cuts anything, set `PER_HOUR`
far above real traffic, watch `cymbal_issue_created_rate_limit_outcomes`, then
lower it. Setting `PER_HOUR` to zero or less switches the limit off.

Set the Redis URL in every environment before this ships. It carries no default,
so a pod without it fails to start.

That counter carries an `outcome` label of `admitted` or `limited`, never both,
so the two series sum to the notifications the limiter judged.

The bucket lives in
[`src/modes/notifications/token_bucket.rs`](src/modes/notifications/token_bucket.rs).
It is deliberately separate from the per-event limiter in processing mode, which
runs at event volume and charges a variable number of tokens against two fused
keys.

Symbol resolution runs in resolution-mode pods via the
`cymbal.resolution.v1` contract. Processing has no inline fallback.
See the [resolution mode README](src/modes/resolution/README.md) for
configuration and operator guidance.

## Dropping code variables (processing mode)

`ERROR_TRACKING_DROP_CODE_VARIABLES_TEAM_IDS` takes a comma-separated list of
team ids. The default is empty, which keeps code variables for every team. An
entry that is not a team id stops processing mode at startup, so a typo cannot
leave a team out of the list without an error. Use
it for a team that receives events from senders you cannot upgrade, such as
old SDK versions that attach frame locals without masking.

For a listed team, processing mode removes `code_variables` from every frame
two times:

1. On the incoming event, before it is parsed. The resolution service then
   never stores the variables, and an event that fails to parse is returned
   without them.
2. On the resolved frames. A stored frame record keeps the variables of the
   event that first resolved that frame. The frame id does not include code
   variables, so the record is reused for later events that hit the same
   frame. This pass removes those replayed variables.

The setting does not change frame records that are already in Postgres. Remove
their variables separately if they must not stay there.

## Masking code variables (processing mode)

Processing mode masks `code_variables` in Python frames for every team that
`ERROR_TRACKING_DROP_CODE_VARIABLES_TEAM_IDS` does not list. The rules are the
default masking rules of the posthog-python SDK, ported to
`src/core/code_variables.rs`. Older SDK versions send values that the current
rules redact, so applying the rules on the server covers those senders.

- A variable, key or string value that contains a sensitive name, such as
  `password`, `token` or `auth`, is redacted whole.
- A value in a known vendor format, a high-entropy token, a PEM private key and
  a signed URL with a `sig` parameter are redacted whole.
- URL credentials and `Bearer` or `Basic` credentials are replaced in place, so
  the rest of the text stays.
- A string that holds a JSON object or array, which is how the SDK sends a dict
  or an object, is masked field by field.

Masking runs at the same two points as dropping, so new frame records hold
masked values, and records stored earlier are masked when they are replayed.
It does not change records that are already in Postgres.

Masking has no setting and is always on. When the SDK changes its default
rules, change `src/core/code_variables.rs` to match.

## Remote resolution behavior

The public HTTP contract stays `POST /process`: callers send an array of
events and receive an equally sized array in the same order, with `null` in a
slot only when the normal cymbal pipeline suppresses that event.
A caller that sends `X-PostHog-Ingestion-Response: 1` gets one result per event,
so an event whose own data cannot be processed does not fail the request. See
[`docs/compatibility.md`](docs/compatibility.md) for both shapes. The
Node.js error-tracking consumer can keep using its existing DNS routing
and HTTP body-size chunking because remote symbol resolution happens behind
the same cymbal HTTP boundary.

Events are flattened into exception-level `ResolveItem`s, grouped by a
symbol-set routing key when one is available, and submitted over a
bidirectional `Resolve` stream. Items without a symbol-set reference fall back
to the existing per-team key. Each item carries JSON
`metadata` bytes for resolver-specific context such as
`debug_images_json`, and each terminal `ResolveOutcome` is correlated by
item id. Resolution failures do not fall back to inline processing.

Backpressure is result-only on the `Resolve` stream: overload is surfaced as
`ResolveOutcome.Error { kind: ERROR_KIND_OVERLOADED }`, which the cymbal client
reroutes with overload-specific backoff. Pods emit `ResolveOutcome.Accepted`
after they admit an item; cymbal limits concurrent unaccepted routing attempts
with a process-local semaphore and releases the permit when acceptance arrives.
When
`CYMBAL_REMOTE_RESOLUTION_OVERLOAD_EJECTION_MS` is non-zero, the overloaded
endpoint is also excluded from new routing in that cymbal process. Repeated
overloads double the endpoint cooldown up to
`CYMBAL_REMOTE_RESOLUTION_OVERLOAD_EJECTION_MAX_MS`, and a quiet
`CYMBAL_REMOTE_RESOLUTION_OVERLOAD_EJECTION_DECAY_MS` window resets it.
`LoadEvent` carries freshness, draining, and item-concurrency load (`in_flight` / `max_in_flight`).
Cymbal uses that load as a soft routing bias: busier endpoints are less likely to win the rendezvous-ranked candidate list, while stale or draining endpoints remain excluded.
`CYMBAL_REMOTE_RESOLUTION_ROUTING_JITTER` flattens traffic across the load-adjusted rendezvous-ranked candidate list: `0.0` sends traffic to the top load-adjusted endpoint, `1.0` makes selection load-weighted across candidates, and intermediate values decay by rank.

See [`docs/compatibility.md`](docs/compatibility.md) for the Node consumer
compatibility checklist and [`src/modes/resolution/README.md`](src/modes/resolution/README.md)
for dashboard guidance.

Fetched JavaScript sources and external source maps are limited to 25 MB after HTTP decompression by default. Set `SOURCEMAP_MAX_RESPONSE_BYTES` to adjust this limit.

### Terms

We use a lot of terms in this and other error tracking code, with implied meanings. Here are some of them:

- **Issue**: A group of errors, representing, ideally, one bug.
- **Error**: An event capable of producing an error fingerprint, letting it be grouped into an issue. May or may not have one or more stack traces.
- **Fingerprint**: A unique identifier for class of errors. Generated based on the error type and message, and the stack if we have one (with or without raw frames). Notably, multiple fingerprints might be 1 error, because e.g. our ability to process stack frames (based on available symbol sets) changes over time, or our fingerprinting heuristics get better. We do not encode this "class of errors" notions anywhere - it's just important to remember an "issue" might group multiple fingerprints that all have the same "unprocessed" stack trace, but different "processed" ones, or even just that were received at different time.
- **Stack trace**: You know what a stack trace is. A list of frames, raw or otherwise, most recent call last. It's important to keep in mind that some languages have the notion of `chained exceptions`, which means that a single error can have multiple stack traces.
- **Stack context**: The combination of language, operating system, runtime, dev tools, and whatever else that uniquely identifies a "type" of raw frame.
- **Raw frame**: A context specific, unprocessed frame. For some contexts, this means no symbols, for others, it might have symbols but need some other processing.
- **Frame**: A unified representation of a stack frame. Context, and pretty flexible as a result, this is what we output. Frames have all kinds of fields, and can even signal if they're the result of successful resolving or not.
- **Symbol**: A human-readable representation of the function whose calling caused a frame to be pushed. This is what we try to resolve from raw frames, where we can. Some frames don't have an associated symbol, due to e.g. anonymous closures, etc.
- **Resolving**: The generic term we use for going from a raw frame to a frame. The most important step here is symbolification, which is the process of resolving a symbol from a raw frame. That process varies a lot from context to context.
- **Symbol set**: A bunch of bytes, that can be interpreted in some way, to go from a raw frame to a symbol, provided the frame is "in" the symbol set (the function it represents is part of the set of functions whose symbols are in this set). These are highly context specific.
- **Symbol set reference**: Effectively a "pointer" to a symbol set - or the "name" of a symbol set, if you prefer. Uniquely maps a frame to a symbol set. Raw frames are required to be able to produce one of these. Again, these are highly context specific (they're a URL in frontend javascript, for example).
- **Symbol set store**: Anything that can be given a symbol set reference, and try to give back a vec of bytes. We use a layering pattern to construct a single "base" one of these, and then wrap it in internal storing, caching, etc.
