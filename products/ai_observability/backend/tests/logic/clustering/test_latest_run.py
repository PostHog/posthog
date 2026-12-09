from datetime import UTC, datetime, timedelta
from typing import Any

from parameterized import parameterized

from products.ai_observability.backend.facade.clustering_contracts import (
    ClusterRunSummary,
    LatestClusterRun,
    LatestClusterRunStatus,
    TopCluster,
)
from products.ai_observability.backend.logic.clustering.latest_run import (
    ScheduledRun,
    latest_cluster_run,
    preferred_scheduled_run,
    scheduled_jobs,
    window_days,
)
from products.ai_observability.backend.logic.clustering.latest_run_queries import (
    ClusteringJobRow,
    ClusteringSetupRow,
    JobRunRow,
    RunClusterRow,
)

JOB_ID = "0192f2a4-5c1e-7000-8000-0000000c1a0a"
OTHER_JOB_ID = "0192f2a4-5c1e-7000-8000-0000000c1a0b"
CREATED_AT = datetime(2026, 3, 4, 8, 25, tzinfo=UTC)
JOB = ClusteringJobRow(id=JOB_ID, name="Support traces", enabled=True, created_at=CREATED_AT)
OTHER_JOB = ClusteringJobRow(
    id=OTHER_JOB_ID, name="Agent traces", enabled=True, created_at=CREATED_AT + timedelta(days=1)
)
DEFAULT_JOB = ClusteringJobRow(
    id=OTHER_JOB_ID, name="Default - traces", enabled=True, created_at=CREATED_AT + timedelta(days=1)
)
RAN_AT = datetime(2026, 9, 2, 3, 5, tzinfo=UTC)
WINDOW_START = datetime(2026, 8, 26, 3, tzinfo=UTC)
WINDOW_END = datetime(2026, 9, 2, 3, tzinfo=UTC)
NOT_SET_UP = LatestClusterRun(status=LatestClusterRunStatus.NOT_SET_UP, run=None)


def setup_row(**overrides: Any) -> ClusteringSetupRow:
    fields: dict[str, Any] = {
        "project_eligible": True,
        "jobs": (JOB,),
    }
    return ClusteringSetupRow(**{**fields, **overrides})


def run_row(**overrides: Any) -> JobRunRow:
    fields: dict[str, Any] = {
        "uuid": "00000000-0000-0000-0000-0000000c7001",
        "ran_at": RAN_AT,
        "run_id": f"1_trace_20260902_030000_{JOB_ID}",
        "job_id": JOB_ID,
        "window_start": WINDOW_START,
        "window_end": WINDOW_END,
        "items_analysed": 200,
    }
    return JobRunRow(**{**fields, **overrides})


def cluster(cluster_id: int, size: int, title: str | None = None) -> RunClusterRow:
    return RunClusterRow(cluster_id=cluster_id, title=title or f"Topic {cluster_id}", size=size)


def scheduled(**overrides: Any) -> ScheduledRun:
    run = preferred_scheduled_run([run_row(**overrides)], [JOB])
    assert run is not None
    return run


def top(clusters: list[RunClusterRow], items_analysed: int = 200) -> list[tuple[int, int]]:
    result = latest_cluster_run(setup_row(), scheduled(items_analysed=items_analysed), clusters)
    assert result.run is not None
    return [(top_cluster.id, top_cluster.size) for top_cluster in result.run.clusters]


def test_top_clusters_are_the_four_largest_non_outliers() -> None:
    clusters = [
        cluster(-1, 90),
        cluster(0, 10),
        cluster(1, 40),
        cluster(6, 20),
        cluster(2, 30),
        cluster(3, 20),
        cluster(4, 50),
    ]

    assert top(clusters) == [(4, 50), (1, 40), (2, 30), (3, 20)]


def test_share_is_size_over_items_analysed_with_outliers_in_the_denominator() -> None:
    clusters = [cluster(-1, 50), cluster(0, 30, "Billing questions"), cluster(1, 20, "Password resets")]

    result = latest_cluster_run(setup_row(), scheduled(items_analysed=100), clusters)

    assert result == LatestClusterRun(
        status=LatestClusterRunStatus.OK,
        run=ClusterRunSummary(
            id=f"1_trace_20260902_030000_{JOB_ID}",
            job_name="Support traces",
            ran_at=RAN_AT,
            window_start=WINDOW_START,
            window_end=WINDOW_END,
            window_days=7,
            items_analysed=100,
            clusters=[
                TopCluster(id=0, title="Billing questions", size=30, share=0.3),
                TopCluster(id=1, title="Password resets", size=20, share=0.2),
            ],
        ),
    )


def test_fewer_than_four_clusters_returns_what_exists() -> None:
    assert top([cluster(0, 5), cluster(1, 7)]) == [(1, 7), (0, 5)]


def test_only_outliers_returns_no_clusters() -> None:
    result = latest_cluster_run(setup_row(), scheduled(), [cluster(-1, 200)])

    assert (result.status, result.run and result.run.clusters) == (LatestClusterRunStatus.OK, [])


def test_zero_items_analysed_gives_zero_share() -> None:
    result = latest_cluster_run(setup_row(), scheduled(items_analysed=0), [cluster(0, 3)])

    assert result.run is not None
    assert [top_cluster.share for top_cluster in result.run.clusters] == [0.0]


@parameterized.expand(
    [
        ("the project not eligible for scheduled clustering", {"project_eligible": False}),
        ("no traces job", {"jobs": ()}),
        (
            "only disabled traces jobs",
            {"jobs": (ClusteringJobRow(id=JOB_ID, name="Support traces", enabled=False, created_at=CREATED_AT),)},
        ),
    ]
)
def test_status_not_set_up_when_ineligible_or_no_enabled_traces_job(_name: str, overrides: dict[str, Any]) -> None:
    setup = setup_row(**overrides)

    assert scheduled_jobs(setup) == ()
    assert latest_cluster_run(setup, scheduled(), [cluster(0, 3)]) == NOT_SET_UP


@parameterized.expand(
    [("a week", timedelta(days=7), 7), ("half a day", timedelta(hours=12), 1), ("30 hours", timedelta(hours=30), 1)]
)
def test_window_days_counts_whole_days_and_at_least_one(_name: str, length: timedelta, expected: int) -> None:
    assert window_days(WINDOW_END - length, WINDOW_END) == expected


def test_status_no_run_when_set_up_and_no_scheduled_run() -> None:
    manual = run_row(run_id=f"1_trace_20260902_030000_{JOB_ID}_adhoc")

    assert scheduled_jobs(setup_row()) == (JOB,)
    assert latest_cluster_run(setup_row(), preferred_scheduled_run([manual], [JOB]), []) == LatestClusterRun(
        status=LatestClusterRunStatus.NO_RUN, run=None
    )


@parameterized.expand(
    [
        ("a manual run", {"run_id": f"1_trace_20260903_030000_{JOB_ID}_adhoc"}),
        ("a run without its window", {"window_start": None}),
        ("a run without its item count", {"items_analysed": None}),
        (
            "a run of a job that is not scheduled",
            {"job_id": OTHER_JOB_ID, "run_id": f"1_trace_20260903_030000_{OTHER_JOB_ID}"},
        ),
    ]
)
def test_the_newest_run_skips_runs_it_cannot_show(_name: str, newer: dict[str, Any]) -> None:
    older = run_row(uuid="00000000-0000-0000-0000-0000000c7002")
    skipped = run_row(ran_at=RAN_AT + timedelta(days=1), **newer)

    run = preferred_scheduled_run([skipped, older], [JOB])

    assert run is not None and run.uuid == older.uuid


@parameterized.expand(
    [
        (
            "the default traces job over a newer run of an older job",
            (JOB, DEFAULT_JOB),
            [(OTHER_JOB_ID, 0), (JOB_ID, 1)],
            "Default - traces",
        ),
        (
            "the oldest job over a newer run of a later job",
            (OTHER_JOB, JOB),
            [(JOB_ID, 0), (OTHER_JOB_ID, 1)],
            "Support traces",
        ),
        ("the next job when the preferred one has no run", (OTHER_JOB, JOB), [(OTHER_JOB_ID, 0)], "Agent traces"),
    ]
)
def test_the_shown_run_follows_a_fixed_job_order_not_the_newest_run(
    _name: str, jobs: tuple[ClusteringJobRow, ...], runs: list[tuple[str, int]], shown_job: str
) -> None:
    rows = [
        run_row(
            uuid=f"00000000-0000-0000-0000-0000000c7{index:03d}",
            ran_at=RAN_AT + timedelta(hours=hours_later),
            run_id=f"1_trace_20260902_030000_{job_id}",
            job_id=job_id,
        )
        for index, (job_id, hours_later) in enumerate(runs)
    ]

    result = latest_cluster_run(setup_row(jobs=jobs), preferred_scheduled_run(rows, jobs), [cluster(0, 3)])

    assert result.run is not None and result.run.job_name == shown_job
