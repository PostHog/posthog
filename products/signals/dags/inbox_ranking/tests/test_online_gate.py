import io
import json
import datetime
from typing import Any

import pytest

import pandas as pd
import dagster
import pyarrow as pa
import pyarrow.parquet as pq
from botocore.exceptions import ClientError

from posthog import settings

from products.signals.backend.ranking.serving_manifest import CHALLENGER_ROLE, RECENT_ROLE, SERVED_ROLE
from products.signals.dags.inbox_ranking.common import partition_object_key
from products.signals.dags.inbox_ranking.dataset.dag import LABELS_TABLE, STATE_TABLE
from products.signals.dags.inbox_ranking.training.heads import HEADS, HEADS_BY_NAME
from products.signals.dags.inbox_ranking.training.online_gate import (
    MIN_BIRTH_DAYS,
    MIN_GRADED_TEAMS,
    MIN_POSITIVES,
    WIN_MIN_DELTA,
    AgeRead,
    GateVerdict,
    age_read,
    decide_bar,
    decide_challenger,
    graded_window,
    head_ages,
    inbox_ranking_online_gate,
    online_gate_object_key,
    paired_outcomes,
    previous_days_met,
)
from products.signals.dags.inbox_ranking.training.unseen import POOL_NAME, SERVED_SCORES_TABLE, scores_table

D0 = datetime.date(2026, 8, 10)
SERVED = "nn_served"
CHALLENGER = "nn_challenger"
LATE_CHALLENGER = "nn_late_challenger"


def _read(head: str, age_days: int, **overrides: Any) -> AgeRead:
    fields: dict[str, Any] = {
        "head": head,
        "age_days": age_days,
        "birth_days": MIN_BIRTH_DAYS,
        "rows": 5000,
        "positives": MIN_POSITIVES,
        "graded_teams": MIN_GRADED_TEAMS,
        "challenger_auc": 0.7,
        "served_auc": 0.7,
        "delta": 0.0,
        "interval_low": -0.01,
        "interval_high": 0.01,
        "bar_interval_low": -0.01,
        "bar_interval_high": 0.01,
        "challenger_ece": 0.05,
        "served_ece": 0.05,
        **overrides,
    }
    return AgeRead(**fields)


def _reads(overrides: dict[tuple[str, int], dict[str, Any]]) -> dict[str, dict[int, AgeRead]]:
    # Every head flat at every age, and `open` winning at its 3-day read age.
    base = {("open", 3): {"delta": WIN_MIN_DELTA, "bar_interval_low": 0.001}}
    merged = {key: {**base.get(key, {}), **overrides.get(key, {})} for key in {*base, *overrides}}
    return {
        head.name: {age: _read(head.name, age, **merged.get((head.name, age), {})) for age in head_ages(head)}
        for head in HEADS
    }


_THIN = {"birth_days": MIN_BIRTH_DAYS - 1}


@pytest.mark.parametrize(
    "overrides,enough,met,reason,action_age",
    [
        ({}, True, True, None, 7),
        ({("open", 3): {"delta": WIN_MIN_DELTA - 0.0001}}, True, False, "no head wins", 7),
        ({("open", 3): {"bar_interval_low": 0.0}}, True, False, "no head wins", 7),
        # The win and flat rules read the 80% interval; the 95% one is only recorded.
        ({("open", 3): {"interval_low": -0.002, "bar_interval_low": 0.001}}, True, True, None, 7),
        ({("fixed", 7): {"interval_low": -0.05, "bar_interval_low": -0.03}}, True, True, None, 7),
        ({("action", 7): {"delta": -0.0101}}, True, False, "action: delta", 7),
        ({("fixed", 7): {"bar_interval_low": -0.0301}}, True, False, "fixed: interval low", 7),
        ({("action", 7): {"challenger_ece": 0.0701}}, True, False, "action: calibration", 7),
        ({("action", 7): {"challenger_ece": 0.069}}, True, True, None, 7),
        # A head below its read age is judged on its 3-day read, for flatness and calibration.
        ({("action", 7): _THIN}, True, True, None, 3),
        ({("action", 7): _THIN, ("action", 3): {"delta": -0.02}}, True, False, "action: delta -0.02", 3),
        # ... but it cannot win on that early read.
        (
            {
                ("open", 3): {"delta": 0.0},
                ("action", 7): _THIN,
                ("action", 3): {"delta": 0.05, "bar_interval_low": 0.01},
            },
            True,
            False,
            "no head wins",
            3,
        ),
        # Only the read age decides: a later age is recorded and not judged.
        ({("action", 14): {"delta": -0.5, "bar_interval_low": -0.6}}, True, True, None, 7),
        ({("action", 7): _THIN, ("action", 3): _THIN}, False, False, "action: below the floors", None),
        (
            {
                ("fixed", 7): {"graded_teams": MIN_GRADED_TEAMS - 1},
                ("fixed", 3): {"graded_teams": MIN_GRADED_TEAMS - 1},
            },
            False,
            False,
            "fixed: below the floors",
            7,
        ),
        ({("open", 3): {"positives": MIN_POSITIVES - 1}}, False, False, "open: below the floors", 7),
    ],
)
def test_decide_bar_pins_each_condition(overrides, enough, met, reason, action_age):
    bar = decide_bar(_reads(overrides))

    assert (bar.enough_evidence, bar.met) == (enough, met)
    if reason is None:
        assert bar.reasons == ()
    else:
        assert any(line.startswith(reason) for line in bar.reasons), bar.reasons
    assert bar.decided_ages["action"] == action_age


@pytest.mark.parametrize(
    "previous,bar_overrides,verdict,days",
    [
        (None, {}, GateVerdict.FAIL, 1),
        (
            {"served_model_name": SERVED, "challengers": [{"model_name": CHALLENGER, "consecutive_days_met": 1}]},
            {},
            GateVerdict.FAIL,
            2,
        ),
        (
            {"served_model_name": SERVED, "challengers": [{"model_name": CHALLENGER, "consecutive_days_met": 2}]},
            {},
            GateVerdict.PASS,
            3,
        ),
        # A pass against another served recipe does not count toward this one.
        (
            {"served_model_name": "nn_other", "challengers": [{"model_name": CHALLENGER, "consecutive_days_met": 2}]},
            {},
            GateVerdict.FAIL,
            1,
        ),
        (
            {"served_model_name": SERVED, "challengers": [{"model_name": CHALLENGER, "consecutive_days_met": 2}]},
            {("open", 3): {"delta": 0.0}},
            GateVerdict.FAIL,
            0,
        ),
        (None, {("open", 3): {"positives": 0}}, GateVerdict.NOT_ENOUGH_EVIDENCE, 0),
    ],
)
def test_a_challenger_passes_only_after_three_consecutive_days_against_the_same_served_recipe(
    previous, bar_overrides, verdict, days
):
    previous_days = previous_days_met(previous, model_name=CHALLENGER, served_model_name=SERVED)

    decision = decide_challenger(CHALLENGER, decide_bar(_reads(bar_overrides)), previous_days=previous_days)

    assert (decision.verdict, decision.consecutive_days_met) == (verdict, days)
    assert bool(decision.reasons) == (verdict != GateVerdict.PASS)


def _score_rows(rows: list[dict[str, Any]], *, birth_day: datetime.date) -> pd.DataFrame:
    created = pd.Timestamp(birth_day.isoformat(), tz="UTC") + pd.Timedelta(hours=9)
    frame = pd.DataFrame(
        [
            {
                "report_created_at": created,
                "snapshot_date": birth_day,
                "pool": POOL_NAME,
                "model_version": birth_day.isoformat(),
                "model_role": CHALLENGER_ROLE,
                "feature_schema_version": 1,
                "head": "open",
                "age_hours": 1.0,
                "label_at_scoring": False,
                "head_readable": True,
                "classification_threshold": 0.5,
                **row,
            }
            for row in rows
        ]
    )
    frame["team_id"] = frame["team_id"].astype("Int64")
    return frame


def _labels(opened: dict[str, int]) -> pd.DataFrame:
    return pd.DataFrame({"open_count": list(opened.values())}, index=pd.Index(list(opened), name="report_id"))


def _paired_scores(birth_day: datetime.date) -> pd.DataFrame:
    """Two external teams with one opened and one unopened report each. The challenger orders team
    10 right and team 11 wrong, the served recipe orders both right. Around them sit the rows the
    cohort must drop: the internal team, a report without a team, and one the served recipe never
    scored. The served recipe's `recent` version scored `a` too, and the served version wins."""
    challenger = {"a": (10, 0.9), "b": (10, 0.1), "c": (11, 0.2), "d": (11, 0.8), "e": (2, 0.9), "f": (10, 0.5)}
    served = {"a": (10, 0.6), "b": (10, 0.4), "c": (11, 0.7), "d": (11, 0.3), "e": (2, 0.1), "g": (None, 0.9)}
    rows = [
        {"report_id": report, "team_id": team, "model_name": CHALLENGER, "score": score}
        for report, (team, score) in challenger.items()
    ]
    rows += [
        {"report_id": report, "team_id": team, "model_name": SERVED, "model_role": SERVED_ROLE, "score": score}
        for report, (team, score) in served.items()
    ]
    rows.append(
        {
            "report_id": "a",
            "team_id": 10,
            "model_name": SERVED,
            "model_role": RECENT_ROLE,
            "model_version": "older",
            "score": 0.0,
            "age_hours": 0.1,
        }
    )
    rows.append({"report_id": "g", "team_id": None, "model_name": CHALLENGER, "score": 0.1})
    return _score_rows(rows, birth_day=birth_day)


def test_the_paired_cohort_reads_each_birth_at_the_same_outcome_age():
    head = HEADS_BY_NAME["open"]
    younger = D0 + datetime.timedelta(days=1)
    scores_by_day = {D0: _paired_scores(D0), younger: _paired_scores(younger)}
    # b is opened only after its first day, so the 1-day read keeps it a negative. The younger
    # day's 1-day labels do not exist yet, so it adds no row.
    labels_by_day = {
        D0 + datetime.timedelta(days=1): _labels({"a": 1, "b": 0, "c": 1, "d": 0, "e": 1, "f": 1, "g": 1}),
        D0 + datetime.timedelta(days=2): _labels({"a": 1, "b": 1, "c": 1, "d": 0, "e": 1, "f": 1, "g": 1}),
    }

    graded = graded_window(scores_by_day, labels_by_day, head, 1)
    paired = paired_outcomes(graded, challenger=CHALLENGER, served=SERVED)
    read = age_read(paired, "open", 1)

    assert paired.index.tolist() == ["a", "b", "c", "d"]
    assert paired.loc["a", "served_score"] == 0.6
    assert (read.birth_days, read.rows, read.positives, read.graded_teams) == (1, 4, 2, 2)
    assert (read.challenger_auc, read.served_auc, read.delta) == (0.5, 1.0, -0.5)
    assert read.interval_low is not None and read.interval_high is not None
    assert read.bar_interval_low is not None and read.bar_interval_high is not None
    assert read.interval_low <= read.bar_interval_low <= -0.5 <= read.bar_interval_high <= read.interval_high
    # These labels carry no `action` column, which must not grade every report a negative.
    action_scores = {D0: _paired_scores(D0).assign(head="action")}
    assert graded_window(action_scores, labels_by_day, HEADS_BY_NAME["action"], 1).empty


class _S3:
    def __init__(self, objects: dict[str, bytes]) -> None:
        self.objects = objects

    def get_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
        return {"Body": io.BytesIO(self.objects[Key])}

    def put_object(self, *, Bucket: str, Key: str, Body: bytes, **kwargs: Any) -> None:
        self.objects[Key] = Body


class _Capture:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def capture(self, **kwargs: Any) -> None:
        self.calls.append(kwargs)

    def shutdown(self) -> None:
        pass


def _parquet(table: pa.Table) -> bytes:
    buffer = io.BytesIO()
    pq.write_table(table, buffer)
    return buffer.getvalue()


def _frame_parquet(frame: pd.DataFrame) -> bytes:
    return _parquet(pa.Table.from_pandas(frame.reset_index(), preserve_index=False))


def test_the_gate_records_not_enough_evidence_and_a_rerun_writes_the_same_record(monkeypatch):
    day = D0 + datetime.timedelta(days=3)
    prefix = settings.INBOX_RANKING_DATASET_S3_PREFIX
    newborns = _paired_scores(D0)
    # The late challenger joined the manifest on the gate's own day, so it has no read yet.
    late = _score_rows(
        [
            {"report_id": "h", "team_id": 10, "model_name": SERVED, "model_role": SERVED_ROLE, "score": 0.5},
            {"report_id": "h", "team_id": 10, "model_name": CHALLENGER, "score": 0.5},
            {"report_id": "h", "team_id": 10, "model_name": LATE_CHALLENGER, "score": 0.5},
        ],
        birth_day=day,
    )
    created = {report: pd.Timestamp("2026-08-10T09:00:00Z") for report in "abcdefg"}
    created["h"] = pd.Timestamp("2026-08-13T09:00:00Z")
    objects = {
        partition_object_key(prefix, SERVED_SCORES_TABLE, D0.isoformat()): _parquet(scores_table(newborns)),
        partition_object_key(prefix, SERVED_SCORES_TABLE, day.isoformat()): _parquet(scores_table(late)),
    }
    for offset in range(4):
        snapshot_day = D0 + datetime.timedelta(days=offset)
        known = [report for report, at in created.items() if at.date() <= snapshot_day]
        state = pd.DataFrame(
            {"report_created_at": [created[report] for report in known]}, index=pd.Index(known, name="report_id")
        )
        opened = {report: int(report in "acef") for report in known}
        objects[partition_object_key(prefix, STATE_TABLE, snapshot_day.isoformat())] = _frame_parquet(state)
        objects[partition_object_key(prefix, LABELS_TABLE, snapshot_day.isoformat())] = _frame_parquet(_labels(opened))
    storage = _S3(objects)
    capture = _Capture()
    monkeypatch.setattr(settings, "INBOX_RANKING_DATASET_S3_BUCKET", "test-bucket")
    monkeypatch.setattr(settings, "CLOUD_DEPLOYMENT", "US")
    monkeypatch.setattr("products.signals.dags.inbox_ranking.training.online_gate.s3_client", lambda: storage)
    monkeypatch.setattr("products.signals.dags.inbox_ranking.training.telemetry.get_client", lambda *a, **k: capture)
    monkeypatch.setattr("products.signals.dags.inbox_ranking.training.telemetry.is_cloud", lambda: True)
    key = online_gate_object_key(prefix, day.isoformat())

    with dagster.build_asset_context(partition_key=day.isoformat()) as context:
        inbox_ranking_online_gate(context)
    first = storage.objects[key]
    with dagster.build_asset_context(partition_key=day.isoformat()) as context:
        inbox_ranking_online_gate(context)

    assert storage.objects[key] == first
    record = json.loads(first)
    assert record["served_model_name"] == SERVED
    by_name = {challenger["model_name"]: challenger for challenger in record["challengers"]}
    assert set(by_name) == {CHALLENGER, LATE_CHALLENGER}
    assert {challenger["verdict"] for challenger in by_name.values()} == {GateVerdict.NOT_ENOUGH_EVIDENCE.value}
    assert by_name[CHALLENGER]["first_scoring_day"] == D0.isoformat()
    open_one_day = next(
        read for read in by_name[CHALLENGER]["reads"] if (read["head"], read["age_days"]) == ("open", 1)
    )
    assert (open_one_day["rows"], open_one_day["delta"]) == (4, -0.5)
    assert open_one_day["interval_low"] <= open_one_day["bar_interval_low"]
    assert (record["bar"]["bar_interval_percentiles"], record["bar"]["min_positives"]) == ([10.0, 90.0], 300)
    assert by_name[LATE_CHALLENGER]["first_scoring_day"] is None
    assert {read["rows"] for read in by_name[LATE_CHALLENGER]["reads"]} == {0}

    decided = [call["properties"] for call in capture.calls if call["event"] == "inbox_ranking_online_gate_decided"]
    # One summary per challenger on each of the two runs.
    assert sorted((row["model_name"], row["verdict"]) for row in decided) == 2 * [
        (CHALLENGER, "not_enough_evidence")
    ] + 2 * [(LATE_CHALLENGER, "not_enough_evidence")]
    evaluated = [call["properties"] for call in capture.calls if call["event"] == "inbox_ranking_online_gate_evaluated"]
    assert len(evaluated) == 2 * 2 * sum(len(head_ages(head)) for head in HEADS)
    assert all({"interval_low", "bar_interval_low"} <= row.keys() for row in evaluated)
