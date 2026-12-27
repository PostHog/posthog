import uuid

import pytest

from prometheus_client import REGISTRY

import posthog.rate_budgets.backends as backends_module
import posthog.rate_budgets.policies as policies_module
import posthog.egress.limiter.outbound as outbound_module
from posthog.egress.github.limiter import GitHubRateResource, acquire_github_installation, github_installation_key
from posthog.egress.limiter.outbound import OutboundRateLimiter
from posthog.egress.limiter.policies import (
    Priority,
    RatePolicy,
    per_minute_and_window_policy,
    register_policy,
    resolve_policy,
)
from posthog.rate_budgets.backends import LimitsBackend
from posthog.rate_budgets.limiter import RateBudgetLimiter
from posthog.rate_budgets.policies import BudgetPolicy


@pytest.fixture(autouse=True)
def _reset_limiter_state():
    # Tests register throwaway domains and the GitHub-adapter test goes through the process singleton;
    # restore the registry and drop the singleton so tests stay isolated (and the import-time GitHub
    # policy survives).
    saved = dict(policies_module._REGISTRY)
    outbound_module._limiter = None
    yield
    policies_module._REGISTRY.clear()
    policies_module._REGISTRY.update(saved)
    outbound_module._limiter = None


def _fresh_limiter() -> OutboundRateLimiter:
    # Fresh backend per test so in-memory fallback state never leaks budget across tests.
    return OutboundRateLimiter(RateBudgetLimiter(LimitsBackend()))


def _unique_key(domain: str) -> str:
    # The pacing tests read how full a window is, so they need a window nothing else has spent.
    # Redis holds the counters for the length of the window, which outlives the test run.
    return f"{domain}:scope:{uuid.uuid4().hex}"


@pytest.mark.parametrize(
    "domain,limits,n,expected",
    [
        ("test-enforce-single", ((2, 3600.0),), 1, [True, True, False]),
        ("test-enforce-weighted", ((4, 3600.0),), 2, [True, True, False]),
        # Both orderings of a two-rate policy must enforce the binding window, whichever it is —
        # guards that every rate is checked, not just items[0].
        ("test-enforce-multirate", ((2, 60.0), (100, 3600.0)), 1, [True, True, False]),
        ("test-enforce-multirate-rev", ((100, 60.0), (2, 3600.0)), 1, [True, True, False]),
    ],
)
async def test_budget_denies_once_exhausted(domain, limits, n, expected):
    # Guards seconds->window conversion and the weight passthrough: a broken item build would
    # enforce the wrong window, and a dropped weight would let n>1 burst free.
    register_policy(domain, RatePolicy(limits=limits))
    limiter = _fresh_limiter()
    key = f"{domain}:scope:1"
    assert [await limiter.acquire(key, n) for _ in expected] == expected


def test_consume_sync_enforces_budget():
    # The sync path is a distinct code path from async acquire and a real entry point — keep it
    # covered so a regression in get_client wiring or test/hit ordering is caught.
    register_policy("test-sync", RatePolicy(limits=((2, 3600.0),)))
    limiter = _fresh_limiter()
    assert [limiter.consume_sync("test-sync:scope:1") for _ in range(3)] == [True, True, False]


async def test_unique_keys_do_not_share_budget():
    # Per-key isolation: exhausting one installation's budget must not deny another, or the shared
    # GitHub budget would be enforced globally instead of per installation.
    register_policy("test-isolation", RatePolicy(limits=((1, 3600.0),)))
    limiter = _fresh_limiter()
    assert await limiter.acquire("test-isolation:scope:A", 1) is True
    assert await limiter.acquire("test-isolation:scope:A", 1) is False
    assert await limiter.acquire("test-isolation:scope:B", 1) is True


@pytest.mark.parametrize("scope_in_metrics", [True, False])
def test_denied_decision_records_its_scope_only_when_the_policy_opts_in(scope_in_metrics: bool) -> None:
    # A denial must trace to the installation it hit, but a key scoped per PostHog team must not add a
    # metric series per team.
    domain = f"test-decision-scope-{scope_in_metrics}"
    register_policy(domain, RatePolicy(limits=((1, 3600.0),), scope_in_metrics=scope_in_metrics))
    limiter = _fresh_limiter()
    key = _unique_key(domain)
    labels = {
        "domain": domain,
        "scope": key.rpartition(":")[2] if scope_in_metrics else "",
        "source": "probe",
        "priority": "normal",
        "granted": "false",
    }

    limiter.consume_sync(key, source="probe")
    limiter.consume_sync(key, source="probe")

    assert REGISTRY.get_sample_value("outbound_rate_limit_decisions_total", labels) == 1


def test_policy_rejects_empty_limits():
    # A limit-less policy would let every call through; it must fail at definition time rather than
    # surfacing an opaque min() error on first acquire.
    with pytest.raises(ValueError):
        RatePolicy(limits=())


def test_provider_receives_the_full_limiter_key() -> None:
    # Guards the per-scope budget seam: if resolve_policy stops passing the key through, every
    # key-aware provider (e.g. GitHub's tier-scaled budgets) silently reverts to one shared budget.
    seen: list[str] = []

    def provider(key: str) -> RatePolicy:
        seen.append(key)
        return RatePolicy(limits=((1, 3600.0),))

    register_policy("test-keyed", provider)
    resolve_policy("test-keyed:scope:42")
    assert seen == ["test-keyed:scope:42"]


def test_window_policy_reads_both_counts_from_settings(settings) -> None:
    settings.TEST_EGRESS_PER_MINUTE_BUDGET = 7
    settings.TEST_EGRESS_DAILY_BUDGET = 900
    provider = per_minute_and_window_policy(
        per_minute_setting="TEST_EGRESS_PER_MINUTE_BUDGET",
        per_minute_default=1,
        window_setting="TEST_EGRESS_DAILY_BUDGET",
        window_default=1,
        window_seconds=86400.0,
    )

    assert provider("test-daily:account:default").limits == ((7, 60.0), (900, 86400.0))


@pytest.mark.parametrize("bad_key", ["totally-unregistered:scope:1", "nocolon", "test-engine-only:scope:1"])
def test_resolve_policy_rejects_bad_keys(bad_key):
    # Fail-closed: an unregistered domain or a malformed (colon-less) key must raise rather than
    # silently egress unlimited or resolve the whole string as a domain. A plain engine budget has
    # no lanes, so the egress limiter must refuse it rather than admit every lane to the full window.
    policies_module.register_policy("test-engine-only", BudgetPolicy(limits=((10, 3600.0),)))
    with pytest.raises(ValueError):
        resolve_policy(bad_key)


async def test_falls_back_to_in_memory_when_redis_unavailable(monkeypatch):
    # Redis down must still enforce (shrunk by in_memory_divider), never allow unlimited egress.
    # Regression: an except branch that returns True instead of falling back to the local counter.
    register_policy("test-fallback", RatePolicy(limits=((4, 3600.0),), in_memory_divider=2))

    def _boom(*_args, **_kwargs):
        raise ConnectionError("redis down")

    monkeypatch.setattr(backends_module, "get_client", _boom)
    limiter = _fresh_limiter()
    key = "test-fallback:scope:1"
    # divider 2 -> effective in-memory limit of 2 -> third call denied
    assert [await limiter.acquire(key, 1) for _ in range(3)] == [True, True, False]


def test_weight_validation():
    # n<1 must raise, and n above the tightest limit must raise rather than spin forever (limits
    # treats a weight larger than the limit as permanently unsatisfiable).
    register_policy("test-weight", RatePolicy(limits=((3, 3600.0),)))
    limiter = _fresh_limiter()
    with pytest.raises(ValueError):
        limiter.consume_sync("test-weight:scope:1", 0)
    with pytest.raises(ValueError):
        limiter.consume_sync("test-weight:scope:1", 5)


async def test_github_adapter_registers_policy_and_keys_per_installation():
    # Importing the adapter must register the GitHub budget (else this raises) and key per
    # installation so distinct installations draw on independent budgets.
    assert github_installation_key(1) != github_installation_key(2)
    assert await acquire_github_installation(987654321, 1) is True


async def test_github_search_resource_meter_is_independent_of_core():
    # The heart of the fix: code_search has its own 8/min meter, so it denies the 9th call while the
    # SAME installation's core budget (thousands/hour) still grants — a regression that folded them
    # back into one envelope would let /search/code sail past its real 10/min ceiling.
    limiter = _fresh_limiter()
    installation = "1234567890"
    code_search_key = github_installation_key(installation, resource=GitHubRateResource.CODE_SEARCH)
    core_key = github_installation_key(installation, resource=GitHubRateResource.CORE)

    grants = [await limiter.acquire(code_search_key, 1, priority=Priority.CRITICAL) for _ in range(9)]
    assert grants == [True] * 8 + [False]
    assert await limiter.acquire(core_key, 1, priority=Priority.CRITICAL) is True


@pytest.mark.parametrize(
    "priority,grantable",
    [
        # reserve floor = floor(fraction * 10): CRITICAL 0, NORMAL 1, BATCH 3 -> each priority may
        # consume up to limit - floor before its reserved headroom denies the next call.
        (Priority.CRITICAL, 10),
        (Priority.NORMAL, 9),
        (Priority.BATCH, 7),
    ],
)
async def test_reserved_floor_caps_each_priority(priority, grantable):
    # The whole point of the lane: a lower priority is denied while headroom is still owed to higher
    # ones, even though all three draw from the same counter.
    register_policy("test-reserve", RatePolicy(limits=((10, 3600.0),)))
    limiter = _fresh_limiter()
    # Distinct scope per case — parametrize cases share one Redis-backed counter otherwise.
    key = f"test-reserve:scope:{priority.value}"
    grants = [await limiter.acquire(key, priority=priority) for _ in range(11)]
    assert grants[:grantable] == [True] * grantable
    assert grants[grantable] is False


async def test_batch_shed_before_critical_on_shared_counter():
    # Fill the non-reserved share with BATCH, then prove BATCH is denied while CRITICAL still draws
    # from the SAME counter (the reserved floor protected exactly that headroom).
    register_policy("test-shared", RatePolicy(limits=((10, 3600.0),), reserve={Priority.BATCH: 0.3}))
    limiter = _fresh_limiter()
    key = "test-shared:scope:1"
    assert all([await limiter.acquire(key, priority=Priority.BATCH) for _ in range(7)])
    assert await limiter.acquire(key, priority=Priority.BATCH) is False
    assert await limiter.acquire(key, priority=Priority.CRITICAL) is True


@pytest.mark.parametrize("priority", [Priority.CRITICAL, Priority.NORMAL, Priority.BATCH])
async def test_explicitly_flat_policy_is_priority_blind(priority):
    register_policy("test-flat", RatePolicy(limits=((10, 3600.0),), reserve={}))
    limiter = _fresh_limiter()
    key = _unique_key("test-flat")
    assert [await limiter.acquire(key, priority=priority) for _ in range(11)] == [True] * 10 + [False]


def test_reserve_inflated_weight_validation():
    # n plus the reserved floor must fit the limit or it can never be granted — fail loudly, and only
    # for the priority whose reserve makes it unsatisfiable.
    register_policy("test-reserve-weight", RatePolicy(limits=((10, 3600.0),), reserve={Priority.BATCH: 0.3}))
    limiter = _fresh_limiter()
    key = "test-reserve-weight:scope:1"
    with pytest.raises(ValueError):
        limiter.consume_sync(key, 8, priority=Priority.BATCH)  # 8 + floor(0.3*10)=3 -> 11 > 10
    assert limiter.consume_sync(key, 8, priority=Priority.CRITICAL) is True  # 8 + 0 <= 10


@pytest.mark.parametrize("bad_fraction", [-0.1, 1.0, 1.5])
def test_policy_rejects_out_of_range_reserve(bad_fraction):
    # A fraction outside [0, 1) is a config error: 1.0 reserves the whole window and denies forever.
    with pytest.raises(ValueError):
        RatePolicy(limits=((10, 3600.0),), reserve={Priority.BATCH: bad_fraction})


@pytest.mark.parametrize(
    "hits,expect_paced",
    [
        # 6 of 10 left. A run this short cannot exhaust the window, so pacing it would add latency
        # to every small job and prevent nothing.
        (4, False),
        # 4 of 10 left. Spending the rest at full speed empties the window, after which the caller
        # is shed for the remainder of it.
        (6, True),
        (10, True),
    ],
)
def test_pacing_starts_only_once_headroom_is_scarce(hits, expect_paced):
    # Both ways of breaking the threshold are silent. Stuck on, every short run through every egress
    # domain is slowed for a budget it never dents. Stuck off, a long run still empties its window
    # and is shed, which is the condition pacing exists to avoid.
    register_policy("test-pace-threshold", RatePolicy(limits=((10, 3600.0),)))
    limiter = _fresh_limiter()
    key = _unique_key("test-pace-threshold")
    for _ in range(hits):
        limiter.consume_sync(key)

    assert (limiter.pace_seconds(key) > 0.0) is expect_paced


def test_pacing_excludes_the_priority_reserve_from_the_allowance():
    # The reserved floor is headroom a BATCH caller may never take. Spreading raw `remaining`
    # instead would drip at the rate of a window this caller does not own, so it would still be shed
    # at the floor: a wait that looks right and prevents nothing.
    register_policy("test-pace-reserve", RatePolicy(limits=((10, 3600.0),), reserve={Priority.BATCH: 0.3}))
    limiter = _fresh_limiter()
    key = _unique_key("test-pace-reserve")
    for _ in range(4):
        limiter.consume_sync(key, priority=Priority.CRITICAL)

    # 6 units are left. CRITICAL may take all 6, which is above its share. BATCH may take 3 of them,
    # which is below its own, so only BATCH waits.
    assert limiter.pace_seconds(key, priority=Priority.CRITICAL) == 0.0
    assert limiter.pace_seconds(key, priority=Priority.BATCH) > 0.0


@pytest.mark.parametrize(
    "limits",
    [
        ((100, 60.0), (10, 3600.0)),
        ((10, 3600.0), (100, 60.0)),
    ],
)
def test_pacing_follows_the_tightest_window(limits):
    # Taking the shortest interval, or reading only the first limit, paces to a window that is not
    # the binding one and empties the one that is. Both orderings are covered because an index bug
    # passes under one of them.
    register_policy("test-pace-tightest", RatePolicy(limits=limits))
    limiter = _fresh_limiter()
    key = _unique_key("test-pace-tightest")
    for _ in range(6):
        limiter.consume_sync(key)

    # The minute window is barely touched. The hourly one is down to 4 of 10 and governs.
    assert limiter.pace_seconds(key) > 0.0


@pytest.mark.parametrize(
    "limits,priority,expected",
    [
        (((10, 60.0),), Priority.NORMAL, 6.0),
        # The reserved floor is not part of the share, so BATCH spreads 7 of the 10 over the window.
        (((10, 60.0),), Priority.BATCH, 60.0 / 7),
        # The tightest window governs, whichever position it holds.
        (((100, 60.0), (10, 3600.0)), Priority.NORMAL, 360.0),
        (((10, 3600.0), (100, 60.0)), Priority.NORMAL, 360.0),
    ],
)
def test_admission_interval_spreads_the_priority_share_over_the_tightest_window(limits, priority, expected):
    register_policy("test-interval", RatePolicy(limits=limits, reserve={Priority.BATCH: 0.3}))
    limiter = _fresh_limiter()

    assert limiter.admission_interval_seconds("test-interval:scope:1", priority=priority) == pytest.approx(expected)


def test_pace_seconds_answers_zero_when_the_store_is_unavailable(monkeypatch):
    # Pacing sits in front of every gated call, so a Redis blip must not raise into the caller. The
    # in-memory fallback counts one process, so its headroom is not the shared budget's and a wait
    # derived from it would be a guess. Not pacing is the honest answer.
    register_policy("test-pace-store-down", RatePolicy(limits=((10, 3600.0),)))

    def _boom(*_args, **_kwargs):
        raise ConnectionError("redis down")

    monkeypatch.setattr(backends_module, "get_client", _boom)
    limiter = _fresh_limiter()

    assert limiter.pace_seconds(_unique_key("test-pace-store-down")) == 0.0
