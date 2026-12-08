import json
import uuid
from datetime import UTC, date, datetime

import pytest

from clickhouse_driver import Client
from parameterized import parameterized

from posthog.clickhouse.cluster import ClickhouseCluster
from posthog.dags.export_platform_alert_events_to_s3 import platform_alert_events_select, run_requests

DAY = date(2026, 12, 5)
CONFIGURATION_ID = uuid.UUID("00000000-0000-0000-0000-00000000c0f1")
ALERT_ID = uuid.UUID("00000000-0000-0000-0000-0000000a1e47")


def _row(evaluation_key: str, occurred_at: datetime, source_kind: str = "insight", kind: str = "firing") -> dict:
    return {
        "team_id": 7,
        "configuration_id": CONFIGURATION_ID,
        "alert_id": ALERT_ID,
        "evaluation_key": evaluation_key,
        "kind": kind,
        "previous_state": "ok",
        "state": "firing",
        "value": 12.5,
        "condition_snapshot": json.dumps({"detector": {"type": "zscore"}}),
        "source_config_snapshot": json.dumps({"insight_id": 42}),
        "source_detail": json.dumps(
            {
                "anomaly_scores": [0.1, 3.2],
                "interval": "day",
                "breaches": ["Series 'acme.example.com' above 10"],
                "triggered_metadata": {
                    "detector_type": "zscore",
                    "series_index": 1,
                    "breakdown_label": "acme.example.com",
                },
            }
        ),
        "error_message": "Unable to resolve field acme.example.com",
        "consecutive_failures": 0,
        "occurred_at": occurred_at,
        "source_kind": source_kind,
    }


def _insert(cluster: ClickhouseCluster, rows: list[dict]) -> None:
    def insert(client: Client) -> None:
        client.execute(f"INSERT INTO platform_alert_events ({', '.join(rows[0])}) VALUES", rows)

    cluster.any_host(insert).result()


@pytest.mark.django_db
def test_export_keeps_one_row_per_insight_check_of_the_day_without_breakdown_values(cluster: ClickhouseCluster) -> None:
    in_day = datetime(2026, 12, 5, 13, 0, tzinfo=UTC)
    _insert(
        cluster,
        [
            _row("first", datetime(2026, 12, 5, 0, 0, tzinfo=UTC)),
            _row("second", in_day),
            _row("second", in_day),  # a retried insert
            _row("logs-check", in_day, source_kind="logs"),
            _row("follow-up", in_day, kind="verdict_changed"),
            _row("day-before", datetime(2026, 12, 4, 23, 59, 59, tzinfo=UTC)),
            _row("day-after", datetime(2026, 12, 6, 0, 0, tzinfo=UTC)),
        ],
    )

    rows, column_types = cluster.any_host(
        lambda client: client.execute(platform_alert_events_select(DAY), with_column_types=True)
    ).result()
    columns = [name for name, _ in column_types]
    by_key = {row[columns.index("evaluation_key")]: dict(zip(columns, row)) for row in rows}

    assert sorted(by_key) == ["first", "second"]
    assert len(rows) == 2
    assert "acme.example.com" not in json.dumps(by_key["second"], default=str)
    assert {
        key: by_key["second"][key]
        for key in ("configuration_id", "anomaly_scores", "interval", "triggered_metadata", "errored")
    } == {
        "configuration_id": str(CONFIGURATION_ID),
        "anomaly_scores": "[0.1,3.2]",
        "interval": "day",
        "triggered_metadata": '{"detector_type":"zscore","series_index":1}',
        "errored": 1,
    }


@parameterized.expand(
    [
        ("midnight_rewrites_yesterday", datetime(2026, 12, 7, 0, 20, tzinfo=UTC), ["2026-12-06", "2026-12-07"]),
        ("morning_rewrites_yesterday", datetime(2026, 12, 7, 6, 20, tzinfo=UTC), ["2026-12-06", "2026-12-07"]),
        ("other_hours_rewrite_today", datetime(2026, 12, 7, 14, 20, tzinfo=UTC), ["2026-12-07"]),
    ]
)
def test_schedule_rewrites_the_days_still_receiving_checks(_name: str, tick: datetime, expected: list[str]) -> None:
    assert [request.partition_key for request in run_requests(tick)] == expected


def test_schedule_gives_each_rewrite_of_a_day_its_own_run_key() -> None:
    def run_keys(tick: datetime) -> set[str | None]:
        return {request.run_key for request in run_requests(tick)}

    assert not run_keys(datetime(2026, 12, 7, 14, 20, tzinfo=UTC)) & run_keys(datetime(2026, 12, 7, 15, 20, tzinfo=UTC))
