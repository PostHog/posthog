from datetime import UTC, datetime, timedelta

import pytest

from clickhouse_driver import Client

from posthog.clickhouse.cluster import ClickhouseCluster, Query

from products.session_replay.backend.sql.replay_metadata_purge import REPLAY_METADATA_PURGE_WORKLIST_TABLE
from products.session_replay.dags.replay_metadata_purge import apply_replay_deleted_mask_job, replay_metadata_purge_job

TEAM = 101
OTHER_TEAM = 202
NOW = datetime.now(UTC).replace(microsecond=0)
LONG_AGO = NOW - timedelta(days=30)
RECENTLY = NOW - timedelta(days=2)


Row = tuple[str, int, str, datetime, int]


def _insert(cluster: ClickhouseCluster, *rows: Row) -> None:
    def insert(client: Client) -> None:
        client.execute(
            "INSERT INTO sharded_session_replay_events "
            "(session_id, team_id, distinct_id, min_first_timestamp, max_last_timestamp, is_deleted, _timestamp) VALUES",
            [
                (session_id, team_id, distinct_id, at, at, is_deleted, at)
                for session_id, team_id, distinct_id, at, is_deleted in rows
            ],
        )

    cluster.any_host(insert).result()


def _recording(session_id: str, team_id: int) -> Row:
    return (session_id, team_id, "user", LONG_AGO - timedelta(days=5), 0)


def _deletion_marker(session_id: str, team_id: int, deleted_at: datetime) -> Row:
    # Matches the recording API's marker: an empty distinct_id and the deletion time as its start.
    return (session_id, team_id, "", deleted_at, 1)


def _sessions_left(cluster: ClickhouseCluster) -> dict[str, int]:
    rows = cluster.any_host(Query("SELECT session_id, count() FROM session_replay_events GROUP BY session_id")).result()
    return dict(rows)


def _run(cluster: ClickhouseCluster, **config: object) -> None:
    replay_metadata_purge_job.execute_in_process(
        run_config={"ops": {"snapshot_deleted_sessions": {"config": {"dry_run": False, **config}}}},
        resources={"cluster": cluster},
    )


@pytest.mark.django_db
def test_purge_removes_every_row_of_sessions_deleted_before_the_grace_period(cluster: ClickhouseCluster) -> None:
    _insert(
        cluster,
        _recording("deleted-long-ago", TEAM),
        _deletion_marker("deleted-long-ago", TEAM, LONG_AGO),
        _recording("deleted-recently", TEAM),
        _deletion_marker("deleted-recently", TEAM, RECENTLY),
        _recording("kept", TEAM),
    )

    _run(cluster, grace_period_days=10)

    assert _sessions_left(cluster) == {"deleted-recently": 2, "kept": 1}
    assert cluster.any_host(Query(f"SELECT count() FROM {REPLAY_METADATA_PURGE_WORKLIST_TABLE}")).result() == [(0,)]
    assert cluster.any_host(
        Query("SELECT count() FROM system.dictionaries WHERE name LIKE 'replay_metadata_purge_worklist_%'")
    ).result() == [(0,)]


@pytest.mark.parametrize(
    "config, expected",
    [
        pytest.param({"dry_run": True}, {"deleted": 2, "other-team-deleted": 2}, id="dry_run"),
        pytest.param({"team_ids": [OTHER_TEAM]}, {"deleted": 2}, id="team_filter"),
    ],
)
@pytest.mark.django_db
def test_purge_leaves_sessions_outside_its_scope(
    config: dict[str, object], expected: dict[str, int], cluster: ClickhouseCluster
) -> None:
    _insert(
        cluster,
        _recording("deleted", TEAM),
        _deletion_marker("deleted", TEAM, LONG_AGO),
        _recording("other-team-deleted", OTHER_TEAM),
        _deletion_marker("other-team-deleted", OTHER_TEAM, LONG_AGO),
    )

    _run(cluster, **config)

    assert _sessions_left(cluster) == expected


def _physical_rows(cluster: ClickhouseCluster) -> int:
    rows = cluster.any_host(
        Query(
            "SELECT sum(rows) FROM system.parts "
            "WHERE database = currentDatabase() AND table = 'sharded_session_replay_events' AND active"
        )
    ).result()
    return rows[0][0]


@pytest.mark.django_db
def test_mask_job_removes_purged_rows_from_disk(cluster: ClickhouseCluster) -> None:
    _insert(cluster, _recording("deleted", TEAM), _deletion_marker("deleted", TEAM, LONG_AGO), _recording("kept", TEAM))
    _run(cluster)
    assert _physical_rows(cluster) == 3

    apply_replay_deleted_mask_job.execute_in_process(resources={"cluster": cluster})

    assert _physical_rows(cluster) == 1
    assert _sessions_left(cluster) == {"kept": 1}
