from datetime import date
from uuid import UUID

from products.ai_observability.backend.logic.clustering.trend_config import snapshot_run_id
from products.ai_observability.backend.logic.clustering.trend_history import compare_trend_window
from products.ai_observability.backend.logic.clustering.trend_history_queries import TrendWindow
from products.ai_observability.backend.models import ClusteringJob, ClusterTrendDay


def test_comparisons_use_stable_ids_and_the_previous_clustered_day():
    job = ClusteringJob(team_id=1, name="Support", analysis_level="trace")

    def snapshot(day, sampled, counts):
        return ClusterTrendDay(
            team_id=1,
            job=job,
            scope="scope",
            day=date(2026, 1, day),
            sampled=sampled,
            unassigned=sampled - sum(count for _, count, _ in counts),
            groups=[
                {
                    "id": str(UUID(int=key)),
                    "title": "Shared title",
                    "count": count,
                    "first_seen": f"2026-01-{first:02d}",
                }
                for key, count, first in counts
            ],
        )

    old = snapshot(5, 50, [(1, 15, 1), (2, 10, 1)])
    skipped = snapshot(6, 2, [])
    new = snapshot(7, 100, [(1, 40, 1), (3, 10, 1), (4, 10, 7)])
    today, quiet = compare_trend_window(TrendWindow(job=job, days=[new, skipped], baseline=old))
    assert today.previous_day == old.day
    assert [(g.id.int, g.status, g.count, g.change) for g in today.groups] == [
        (1, "Continuing", 40, 10),
        (3, "Returning", 10, 10),
        (4, "New", 10, 10),
        (2, "Disappeared", 0, -20),
    ]
    assert quiet.groups == []
    (first,) = compare_trend_window(TrendWindow(job=job, days=[new], baseline=None))
    assert all(g.change is None for g in first.groups)
    assert first.groups[-1].status == "New"


def test_versions_have_distinct_snapshot_links_for_the_same_job_and_day():
    def run(scope):
        return snapshot_run_id(1, "trace", "job", scope, date(2026, 1, 1))

    assert run("version-one:same-filters") != run("version-two:same-filters")
