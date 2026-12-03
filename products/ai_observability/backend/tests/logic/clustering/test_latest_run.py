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
    newest_scheduled_run,
    scheduled_job,
    window_days,
)
from products.ai_observability.backend.logic.clustering.latest_run_queries import (
    ClusteringJobRow,
    ClusteringSetupRow,
    JobRunRow,
    RunClusterRow,
)

JOB_ID = "0192f2a4-5c1e-7000-8000-0000000c1a0a"
RAN_AT = datetime(2026, 9, 2, 3, 5, tzinfo=UTC)
WINDOW_START = datetime(2026, 8, 26, 3, tzinfo=UTC)
WINDOW_END = datetime(2026, 9, 2, 3, tzinfo=UTC)
NOT_SET_UP = LatestClusterRun(status=LatestClusterRunStatus.NOT_SET_UP, run=None)


def setup_row(**overrides: Any) -> ClusteringSetupRow:
    fields: dict[str, Any] = {
        "project_eligible": True,
        "job": ClusteringJobRow(id=JOB_ID, name="Default - traces", enabled=True),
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
    run = newest_scheduled_run([run_row(**overrides)])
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
            job_name="Default - traces",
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
        ("the default traces job missing", {"job": None}),
        (
            "the default traces job disabled",
            {"job": ClusteringJobRow(id=JOB_ID, name="Default - traces", enabled=False)},
        ),
    ]
)
def test_status_not_set_up_when_ineligible_or_default_job_missing_or_disabled(
    _name: str, overrides: dict[str, Any]
) -> None:
    setup = setup_row(**overrides)

    assert scheduled_job(setup) is None
    assert latest_cluster_run(setup, scheduled(), [cluster(0, 3)]) == NOT_SET_UP


@parameterized.expand(
    [("a week", timedelta(days=7), 7), ("half a day", timedelta(hours=12), 1), ("30 hours", timedelta(hours=30), 1)]
)
def test_window_days_counts_whole_days_and_at_least_one(_name: str, length: timedelta, expected: int) -> None:
    assert window_days(WINDOW_END - length, WINDOW_END) == expected


def test_status_no_run_when_set_up_and_no_scheduled_run() -> None:
    manual = run_row(run_id=f"1_trace_20260902_030000_{JOB_ID}_adhoc")

    assert scheduled_job(setup_row()) == setup_row().job
    assert latest_cluster_run(setup_row(), newest_scheduled_run([manual]), []) == LatestClusterRun(
        status=LatestClusterRunStatus.NO_RUN, run=None
    )


@parameterized.expand(
    [
        ("a manual run", {"run_id": f"1_trace_20260903_030000_{JOB_ID}_adhoc"}),
        ("a run without its window", {"window_start": None}),
        ("a run without its item count", {"items_analysed": None}),
    ]
)
def test_the_newest_run_skips_runs_it_cannot_show(_name: str, newer: dict[str, Any]) -> None:
    older = run_row(uuid="00000000-0000-0000-0000-0000000c7002")
    skipped = run_row(ran_at=RAN_AT + timedelta(days=1), **newer)

    run = newest_scheduled_run([skipped, older])

    assert run is not None and run.uuid == older.uuid
