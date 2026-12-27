# Rate budgets

A budget that PostHog's own pipelines share across pods: no more than N units per window, counted in Redis so every worker process draws from one limit.
Nothing is ever refunded, and a call that does not fit is denied, never queued.

The egress limiter in `posthog/egress/limiter/` is built on this package and adds priority lanes and a decision metric for third-party APIs.
This package has no metrics: the caller that knows what it throttles keeps its own counters.

## Which limiter to use

| You need                                                                                             | Use                                                                                            |
| ---------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------- |
| A per-caller limit on requests into our API, with bursts, refunds, and a real `Retry-After`          | `posthog/token_bucket.py` (`/using-redis-token-buckets`)                                       |
| A budget PostHog's own pipeline shares across pods, such as a Kafka produce rate or sends to capture | `posthog/rate_budgets/` (this package)                                                         |
| A budget on calls to a third-party API                                                               | An egress domain under `posthog/egress/` (lanes, metrics, gate; `/routing-outbound-api-calls`) |

Ordinary per-user or per-IP throttling of a DRF endpoint uses the throttles in `posthog/rate_limit.py`.

## Using it

Register a policy under a key prefix, then admit calls against keys with that prefix:

```python
from posthog.rate_budgets.limiter import get_rate_budget_limiter
from posthog.rate_budgets.policies import BudgetPolicy, register_policy

register_policy("my_pipeline", BudgetPolicy(limits=((2000, 1.0),), in_memory_divider=4))

if not get_rate_budget_limiter().consume_sync(f"my_pipeline:team:{team_id}", n=rows):
    ...  # back off and retry, defer, or drop; the limiter never sleeps
```

- A key is shaped `{prefix}:{rest}`. The prefix picks the policy, and the whole key names the counter, so each scope gets its own budget.
- A policy carries one or more `(count, period_seconds)` limits, enforced together.
- Register a provider (a callable that takes the key and returns a `BudgetPolicy`) instead of a policy when the budget comes from a live setting or varies per scope. It runs on every call.
- `acquire` is the async variant of `consume_sync`. `pace_seconds` and `admission_interval_seconds` tell a caller that can wait how long to wait so it stays admitted. The egress README's [pacing section](../egress/README.md#pacing-for-callers-that-can-wait) describes both.
- `hold_back` is the fraction of each window that must stay free for the call to be admitted, in `[0, 1)`. Calls with and without one share the same counter, and the call with a hold-back is denied first as the window fills. Egress priority lanes are built on it. Leave it at 0 for a budget with one kind of caller.
  The hold-back is best-effort under concurrency: the check and the charge are separate Redis calls, so callers admitted at the same moment can dip into it.

## Backend

A sliding-window counter over Redis (the `limits` library) holds the budget: O(1) memory per key, self-expiring, no background work.
When Redis is unavailable, each process falls back to an in-memory counter, shrunk by `in_memory_divider` so N processes together do not allow N× the shared limit.
That fallback is best-effort, so the caller's own backoff is the backstop.
All library and Redis specifics live in `backends.py`.
