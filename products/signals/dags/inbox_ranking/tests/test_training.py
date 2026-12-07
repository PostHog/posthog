import io
import copy
import json
import datetime
from typing import Any

import pytest
from posthog.test.base import BaseTest, ClickhouseTestMixin, _create_event

import numpy as np
import pandas as pd
import dagster
import pyarrow as pa
import xgboost as xgb
import pyarrow.parquet as pq
from botocore.exceptions import ClientError
from pydantic import ValidationError
from sklearn.metrics import roc_auc_score

from posthog import settings

from products.signals.backend.artefact_schemas import MAX_RANKING_MODEL_RESULTS
from products.signals.backend.ranking.features import (
    BIRTH_GRAIN,
    EMBEDDING_COLUMN,
    EMBEDDING_DIMENSIONS,
    EMBEDDING_INSERTED_AT_COLUMN,
    NO_EXTRAS,
    PRIORITY_LEVELS,
    REPORT_EMBEDDINGS_EXTRA,
    REPORT_EMBEDDINGS_FEATURE_SET,
    REPORT_EMBEDDINGS_PRIORITY_FEATURE_SET,
    REPORT_EMBEDDINGS_PRIORITY_SCORED_FACTS_FEATURE_SET,
    REPORT_GRAIN,
    SCORING_MOMENT_GRAIN,
    Extras,
    FeatureSet,
    feature_set_by_name,
)
from products.signals.backend.ranking.model_contract import model_mismatch
from products.signals.backend.ranking.overrides import RankingOverrides
from products.signals.backend.ranking.serving_manifest import (
    CHALLENGER_ROLE,
    CROSS_FAMILY_ROLE,
    DEFAULT_MODEL_KIND,
    ONNX_MODEL_FILE,
    ONNX_MODEL_KIND,
    PINNED_ROLE,
    PROJECT_VECTORS_ENGAGEMENT_DATE_METADATA_KEY,
    PROJECT_VECTORS_SCHEMA_VERSION_METADATA_KEY,
    RECENT_ROLE,
    SERVED_ROLE,
    ServingManifest,
    ServingManifestEntry,
    model_key,
    serving_engagement_key,
    serving_manifest_key,
    serving_model_prefix,
    serving_project_vectors_key,
    serving_user_vectors_key,
)
from products.signals.backend.ranking.sinks import REPORT_SCORED_EVENT
from products.signals.dags.inbox_ranking.common import partition_object_key
from products.signals.dags.inbox_ranking.dataset.dag import (
    LABELS_TABLE,
    PROJECT_VECTORS_TABLE,
    STATE_TABLE,
    USER_VECTORS_TABLE,
    write_partition,
)
from products.signals.dags.inbox_ranking.dataset.project_vectors import (
    PROJECT_VECTORS_SCHEMA_VERSION,
    USER_VECTORS_SCHEMA_VERSION,
)
from products.signals.dags.inbox_ranking.multihead.local import report_vector_presence, report_vectors
from products.signals.dags.inbox_ranking.training.calibration import (
    BUCKETS,
    calibration_buckets,
    expected_calibration_error,
)
from products.signals.dags.inbox_ranking.training.classification import classification_metrics
from products.signals.dags.inbox_ranking.training.dag import (
    _STATE_READ_COLUMNS,
    METADATA_FILE,
    NO_FRESH_PROJECT_VECTORS,
    STALE_ENGAGEMENT_EXPORT,
    UNKNOWN_SCHEMA_VERSION,
    _delete_other_objects,
    _pinned_models,
    _publish_manifest,
    champion_object_key,
    grade_metadata,
    inbox_ranking_unseen_graded,
    load_snapshots,
    model_object_key,
    served_object_key,
    served_pointer,
    snapshot_dates,
)
from products.signals.dags.inbox_ranking.training.examples import (
    STATE_LAG_LIMIT,
    Snapshot,
    activity_vector_as_of,
    assemble_snapshot,
    birth_day_positives,
    build_examples,
    cap_examples,
    drop_without_training_consent,
    example_columns,
    holdout_mask,
    reports_missing_birth_snapshot,
)
from products.signals.dags.inbox_ranking.training.families import (
    MODEL_FAMILIES,
    NN_MODEL_NAME,
    NN_WITH_PRIO_MODEL_NAME,
    ModelFamily,
    serving_families,
)
from products.signals.dags.inbox_ranking.training.gate_record import GateVerdict
from products.signals.dags.inbox_ranking.training.heads import ACTION_LABEL_COLUMNS, HEADS_BY_NAME, Head
from products.signals.dags.inbox_ranking.training.online_gate import (
    AgeRead,
    BarResult,
    ChallengerDecision,
    ChallengerGate,
    gate_record,
)
from products.signals.dags.inbox_ranking.training.promotion import (
    AUC_TOLERANCE,
    ECE_TOLERANCE,
    PromotionDecision,
    auto_promotion_candidate,
    decide_promotion,
    gate_passes,
    recipe_switch_order,
    recipe_switch_refusal,
)
from products.signals.dags.inbox_ranking.training.served import (
    event_model_role,
    served_events,
    served_metadata,
    served_score_rows,
)
from products.signals.dags.inbox_ranking.training.serving import FamilyModels, compose_manifest
from products.signals.dags.inbox_ranking.training.telemetry import (
    DATASET_PARTITION_WRITTEN_EVENT,
    DISTINCT_ID,
    LOCAL_DISTINCT_ID,
    SERVING_MANIFEST_PUBLISHED_EVENT,
    TrainingEvent,
    candidate_events,
    capture_training_events,
    holdout_calibration_events,
    promotion_event,
    run_times,
    unseen_calibration_events,
    unseen_head_graded_events,
    unseen_report_graded_events,
)
from products.signals.dags.inbox_ranking.training.train import HoldoutGrade, _head_readable
from products.signals.dags.inbox_ranking.training.unseen import (
    CANDIDATE_ROLE,
    LEGACY_POOL_NAME,
    POOL_NAME,
    SERVED_SCORES_TABLE,
    calibration_rows,
    chance_band,
    empty_scores_write_allowed,
    families_lost_by_rewrite,
    graded_rows,
    head_grades,
    report_grade_rows,
    scored_pool,
    scores_table,
    unseen_pool,
    with_model_names,
)
from products.signals.dags.inbox_ranking.training.within_team import NO_TEAMS, WithinTeamAuc, within_team_auc

# A per-head XGBoost family on the report vector. The sweep still serves this learner.
EMBEDDINGS_MODEL_NAME = "report_embeddings_xgb"
EXPERIMENT_MODEL_NAME = "report_embeddings_experiment"
_EMBEDDINGS_FAMILY = ModelFamily(name=EMBEDDINGS_MODEL_NAME, feature_set=REPORT_EMBEDDINGS_FEATURE_SET)
_EXPERIMENT_FAMILY = ModelFamily(
    name=EXPERIMENT_MODEL_NAME,
    feature_set=REPORT_EMBEDDINGS_FEATURE_SET,
    experiment=True,
    baseline=EMBEDDINGS_MODEL_NAME,
    expires=datetime.date(2026, 9, 30),
)
EMBEDDING_FEATURE_SETS = (REPORT_EMBEDDINGS_FEATURE_SET,)


class _StateFeatureSet(FeatureSet):
    name = "state"
    schema_version = 1
    feature_names = ("signal_count", "total_weight", "age_hours")
    state_columns = ("signal_count", "total_weight")

    def build_matrix(
        self, rows: pd.DataFrame, extras: Extras = NO_EXTRAS, *, as_of: datetime.datetime | None = None
    ) -> pd.DataFrame:
        return rows.reindex(columns=list(self.feature_names)).apply(pd.to_numeric, errors="coerce").astype(float)


# A cheap set with no side input, for the label, grain, consent and cap logic every set shares.
STATE_FEATURE_SET = _StateFeatureSet()
STATE_MODEL_NAME = "state_xgb"


EMBEDDING_SET_IDS = [feature_set.name for feature_set in EMBEDDING_FEATURE_SETS]
_EMBEDDING_EXTRA_KEYS = (REPORT_EMBEDDINGS_EXTRA,)

D0 = datetime.date(2026, 8, 10)
NOW = datetime.datetime(2026, 8, 20, tzinfo=datetime.UTC)


# Midday on D0, so a default report is born on the first snapshot day the tests build and the
# birth grain keeps it. A test about any other grain passes its own `report_created_at`.
BIRTH = pd.Timestamp("2026-08-10T12:00:00Z")
BEFORE_THE_WINDOW = pd.Timestamp("2026-07-01T00:00:00Z")


def _state(report_ids: list[str], **overrides) -> pd.DataFrame:
    n = len(report_ids)
    base = {
        "report_created_at": [BIRTH] * n,
        "report_age_hours": [12.0] * n,
        "signal_count": [3] * n,
        "total_weight": [1.5] * n,
        "run_count": [1] * n,
        "title_chars": [40] * n,
        "summary_chars": [400] * n,
        "priority": ["P2"] * n,
        "actionability": ["immediately_actionable"] * n,
    }
    base.update(overrides)
    return pd.DataFrame(base, index=pd.Index(report_ids, name="report_id"))


def _labels(report_ids: list[str], **overrides) -> pd.DataFrame:
    n = len(report_ids)
    base = {
        "impression_unit_count": [1] * n,
        "open_count": [0] * n,
        "create_pr_click_count": [0] * n,
        "discuss_count": [0] * n,
        "dismissal_reason": [None] * n,
        "pr_created_count": [0] * n,
    }
    base.update(overrides)
    return pd.DataFrame(base, index=pd.Index(report_ids, name="report_id"))


def _at_grain(feature_set: FeatureSet, grain: str) -> FeatureSet:
    """`feature_set` with a different example grain, so a test can pin one grain's rows."""
    variant = copy.copy(feature_set)
    variant.example_grain = grain
    return variant


def _daily_snapshots(
    ids: list[str], head: Head, created: list[pd.Timestamp], *, days: int = 2
) -> dict[datetime.date, Snapshot]:
    snapshots: dict[datetime.date, Snapshot] = {}
    for offset in range(days):
        day = D0 + datetime.timedelta(days=offset)
        state = _state(ids, report_created_at=created)
        snapshots[day] = Snapshot(date=day, state=state, labels=_labels(ids, open_count=[0] * len(ids)))
        partner = day + datetime.timedelta(days=head.horizon_days)
        snapshots[partner] = Snapshot(date=partner, state=state, labels=_labels(ids, open_count=[1] * len(ids)))
    return snapshots


def test_build_examples_is_a_scoring_moment_with_a_future_label():
    # The grain a re-scoring family would ask for: a row per snapshot, censored once the outcome is
    # visible. Every report here is older than D0, so no birth-day exemption applies.
    open_head = HEADS_BY_NAME["open"]
    later = D0 + datetime.timedelta(days=open_head.horizon_days)
    ids = ["a", "b", "c", "d"]
    state = _state(ids, report_created_at=[BEFORE_THE_WINDOW] * 4, report_team_id=[1, 1, 2, None])
    snapshots = {
        # a: not yet impressed or opened at D0, impressed and opened by D0+3 -> positive;
        # b: already opened at D0 -> excluded; c: never opened -> negative;
        # d: never impressed, opened by D0+3 from another surface -> positive.
        D0: Snapshot(
            date=D0,
            state=state,
            labels=_labels(ids, open_count=[0, 1, 0, 0], impression_unit_count=[0, 1, 1, 0]),
        ),
        later: Snapshot(
            date=later,
            state=state,
            labels=_labels(ids, open_count=[2, 3, 0, 1], impression_unit_count=[1, 1, 1, 0]),
        ),
        # A snapshot with no horizon partner contributes nothing.
        later + datetime.timedelta(days=1): Snapshot(date=later, state=state, labels=_labels(ids)),
    }
    examples = build_examples(snapshots, open_head, _at_grain(STATE_FEATURE_SET, SCORING_MOMENT_GRAIN))
    assert list(examples.columns) == list(example_columns(STATE_FEATURE_SET))
    assert examples.set_index("report_id")["label"].to_dict() == {"a": 1, "c": 0, "d": 1}
    assert examples.set_index("report_id")["team_id"].fillna(-1).to_dict() == {"a": 1, "c": 2, "d": -1}
    assert (examples["snapshot_date"] == D0).all()
    assert (examples["age_hours"] == 12.0).all()


def test_assemble_snapshot_makes_never_labeled_reports_negatives_and_drops_untrusted_status_rows():
    head = HEADS_BY_NAME["open"]
    fixed_head = HEADS_BY_NAME["fixed"]
    assert fixed_head.horizon_days == 30
    later = D0 + datetime.timedelta(days=head.horizon_days)
    ids = ["a", "b", "c", "gone"]
    # a: status telemetry names another tenant -> provenance fails; b: no label row at all;
    # c: trusted, fixed by the horizon; gone: hard-deleted before the horizon, so the
    # later snapshot has its label row but no state row.
    state = _state(
        ids,
        report_team_id=[1, 1, 1, 1],
        status=["ready"] * 4,
        pg_updated_at=[pd.Timestamp("2026-08-09T12:00:00Z")] * 4,
    )
    labels_now = _labels(
        ["a", "c"], latest_status_event=["suppressed", None], status_event_team_id=[99, None], fixed_count=[0, 0]
    )
    labels_later = _labels(
        ["a", "c", "gone"],
        latest_status_event=["suppressed", "suppressed", None],
        status_event_team_id=[99, 1, None],
        fixed_count=[1, 1, 0],
        open_count=[0, 1, 1],
    )
    state_later = state.drop("gone").assign(status=["ready", "ready", "suppressed"])
    snapshots = {
        D0: assemble_snapshot(D0, state, labels_now),
        later: assemble_snapshot(later, state_later, labels_later),
        # The two heads read different horizons off the same day.
        D0 + datetime.timedelta(days=fixed_head.horizon_days): assemble_snapshot(
            D0 + datetime.timedelta(days=fixed_head.horizon_days), state_later, labels_later
        ),
    }

    assert snapshots[D0].labels.loc["b", "impression_unit_count"] == 0
    assert snapshots[D0].labels["label_provenance_ok"].to_dict() == {"a": False, "b": True, "c": True, "gone": True}
    assert snapshots[later].labels["label_provenance_ok"].to_dict() == {"a": False, "b": True, "c": True, "gone": False}
    # open reads the open events, so a's untrusted status telemetry does not exclude it there.
    opened = build_examples(snapshots, head, STATE_FEATURE_SET).set_index("report_id")["label"].to_dict()
    assert opened == {"a": 0, "b": 0, "c": 1, "gone": 1}
    # fixed reads the status stream: a is dropped, b has no label row but is a negative, c is a positive.
    fixed = build_examples(snapshots, fixed_head, STATE_FEATURE_SET).set_index("report_id")["label"].to_dict()
    assert fixed == {"b": 0, "c": 1}


def test_build_examples_drops_state_rows_read_long_after_their_snapshot():
    head = HEADS_BY_NAME["open"]
    later = D0 + datetime.timedelta(days=head.horizon_days)
    forward_run = pd.Timestamp(D0 + datetime.timedelta(days=1), tz="UTC") + pd.Timedelta(hours=3)
    backfill = pd.Timestamp(D0 + datetime.timedelta(days=1), tz="UTC") + STATE_LAG_LIMIT + pd.Timedelta(hours=1)
    state = _state(["a", "b"], features_observed_at=[forward_run, backfill])
    snapshots = {
        D0: Snapshot(date=D0, state=state, labels=_labels(["a", "b"])),
        later: Snapshot(date=later, state=state, labels=_labels(["a", "b"])),
    }
    assert build_examples(snapshots, head, STATE_FEATURE_SET)["report_id"].tolist() == ["a"]


@pytest.mark.parametrize(
    "head_name,frame,expected_cohort,expected_label",
    [
        # action: cohort is everyone, so a never-impressed report an agent claimed is a positive.
        # A server-side action, a UI action and a thumbs up are the same label. A thumbs down is not.
        (
            "action",
            pd.DataFrame(
                {
                    "impression_unit_count": [0, 1, 1, 1, 1, 1],
                    "claim_count": [1, 0, 0, 0, 0, 0],
                    "reasoned_resolution_count": [0, 1, 0, 0, 0, 0],
                    "view_diff_count": [0, 0, 2, 0, 0, 0],
                    "feedback_positive_count": [0, 0, 0, 1, 0, 0],
                    "feedback_negative_count": [0, 0, 0, 0, 1, 0],
                }
            ),
            [True] * 6,
            [True, True, True, True, False, False],
        ),
        # fixed: cohort is everyone, label is a fix read from the status stream.
        (
            "fixed",
            pd.DataFrame({"fixed_count": [1, 0, 0], "pr_merged_count": [0, 1, 0]}),
            [True, True, True],
            [True, False, False],
        ),
    ],
)
def test_heads_read_the_right_cohort_and_label_columns(head_name, frame, expected_cohort, expected_label):
    head = HEADS_BY_NAME[head_name]
    assert head.cohort(frame).tolist() == expected_cohort
    assert head.label(frame).tolist() == expected_label


def _parquet(frame: pd.DataFrame) -> bytes:
    buffer = io.BytesIO()
    pq.write_table(pa.Table.from_pandas(frame.reset_index(), preserve_index=False), buffer)
    return buffer.getvalue()


class _ParquetS3:
    """Serves the state and labels parquet objects load_snapshots reads, keyed by object key."""

    def __init__(self, objects: dict[str, bytes]) -> None:
        self._objects = objects

    def get_object(self, *, Bucket, Key):
        if Key not in self._objects:
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
        return {"Body": io.BytesIO(self._objects[Key])}


@pytest.mark.parametrize(
    "head_name,positive_column",
    [
        ("fixed", "fixed_count"),
        *(("action", column) for column in ACTION_LABEL_COLUMNS),
    ],
)
def test_head_label_columns_survive_the_load_snapshots_projection(monkeypatch, head_name, positive_column):
    # load_snapshots projects the labels parquet down to _LABEL_COLUMNS before any head sees it, so a
    # head whose label column is missing from that list trains on all-zero labels. The cohort/label
    # unit test hand-builds frames that already carry the columns, so it never crosses the projection.
    # Drive the real parquet -> projection -> build_examples path and assert a positive label survives.
    # The state set is test-only, so the state projection gets its columns by hand.
    monkeypatch.setattr(
        "products.signals.dags.inbox_ranking.training.dag._STATE_READ_COLUMNS",
        tuple(dict.fromkeys((*_STATE_READ_COLUMNS, *STATE_FEATURE_SET.state_columns))),
    )
    head = HEADS_BY_NAME[head_name]
    later = D0 + datetime.timedelta(days=head.horizon_days)
    zeros = {column: [0] for column in ("fixed_count", *ACTION_LABEL_COLUMNS)}
    labels_now = _labels(["a"], open_count=[1], **zeros)
    labels_later = _labels(["a"], open_count=[1], **{**zeros, positive_column: [1]})
    objects: dict[str, bytes] = {}
    for date, labels in ((D0, labels_now), (later, labels_later)):
        key = date.isoformat()
        objects[partition_object_key("inbox_ranking", STATE_TABLE, key)] = _parquet(_state(["a"]))
        objects[partition_object_key("inbox_ranking", LABELS_TABLE, key)] = _parquet(labels)
    snapshots = load_snapshots(_ParquetS3(objects), "bucket", "inbox_ranking", [D0, later])
    examples = build_examples(snapshots, head, STATE_FEATURE_SET)
    assert examples.set_index("report_id")["label"].to_dict() == {"a": 1}


def test_build_examples_skips_pairs_when_the_scoring_snapshot_lacks_a_label_column():
    # A partition written before a label column existed has no such column. Without the guard _count
    # reads the gap as zero, so the "not fixed yet" filter passes for a report already fixed before
    # D0, and its cumulative count in the later snapshot mints a stale future positive. The whole
    # pair must be skipped, not scored.
    head = HEADS_BY_NAME["fixed"]
    later = D0 + datetime.timedelta(days=head.horizon_days)
    snapshots = {
        D0: Snapshot(date=D0, state=_state(["a"]), labels=_labels(["a"])),
        later: Snapshot(date=later, state=_state(["a"]), labels=_labels(["a"], fixed_count=[1])),
    }
    assert build_examples(snapshots, head, STATE_FEATURE_SET).empty


def test_build_examples_skips_label_only_rows():
    head = HEADS_BY_NAME["open"]
    later = D0 + datetime.timedelta(days=head.horizon_days)
    state = _state(["a", "eu"], signal_count=[3, None])
    snapshots = {
        D0: Snapshot(date=D0, state=state, labels=_labels(["a", "eu"])),
        later: Snapshot(date=later, state=state, labels=_labels(["a", "eu"], open_count=[1, 1])),
    }
    assert build_examples(snapshots, head, STATE_FEATURE_SET)["report_id"].tolist() == ["a"]


def test_build_examples_drops_reports_without_training_consent_at_training_time():
    head = HEADS_BY_NAME["open"]
    later = D0 + datetime.timedelta(days=head.horizon_days)
    # opted_out: its organization opted out after these snapshots were written; no_team: a state row
    # with no readable team; eu: a label-only row with no state.
    ids = ["consenting", "opted_out", "no_team", "eu"]
    state = _state(ids, report_team_id=[1, 2, None, None], signal_count=[3, 3, 3, None])
    snapshots = {
        D0: Snapshot(date=D0, state=state, labels=_labels(ids)),
        later: Snapshot(date=later, state=state, labels=_labels(ids, open_count=[1, 1, 1, 1])),
    }

    kept, excluded = drop_without_training_consent(snapshots, frozenset({1}))

    assert build_examples(kept, head, STATE_FEATURE_SET)["report_id"].tolist() == ["consenting"]
    assert (excluded.reports, excluded.teams) == (2, 1)
    assert kept[later].labels.index.tolist() == ["consenting", "eu"]


def test_holdout_mask_cuts_by_report_not_by_row():
    examples = pd.DataFrame(
        {
            "report_id": ["old", "old", "new", "new"],
            "report_created_at": pd.to_datetime(["2026-08-01", "2026-08-01", "2026-08-18", "2026-08-18"], utc=True),
        }
    )
    assert holdout_mask(examples, holdout_days=7).tolist() == [False, False, True, True]


ACTIVITY_AS_OF = datetime.datetime(2026, 8, 10, 12, 0, tzinfo=datetime.UTC)


@pytest.mark.parametrize(
    "generated_hours_before,expected_hours_before",
    [
        ([], None),
        ([72, 24, 48], 24),
        # A summary built after the scoring moment did not exist yet.
        ([24, -1], 24),
        ([24 * 8], None),
    ],
    ids=["no_vector_yet", "newest_of_several", "vector_after_the_moment", "stale_vector"],
)
def test_activity_vector_as_of_reads_the_newest_vector_before_the_moment(generated_hours_before, expected_hours_before):
    generated_ats = [ACTIVITY_AS_OF - datetime.timedelta(hours=hours) for hours in generated_hours_before]
    vectors = pd.DataFrame(
        {
            "team_id": [1] * len(generated_ats) + [2, 1],
            "user_id": [7] * len(generated_ats) + [7, 8],
            # Another team's user 7 and another user of team 1, both fresher than any of user 7's vectors.
            "generated_at": pd.to_datetime(
                generated_ats + [ACTIVITY_AS_OF - datetime.timedelta(hours=1)] * 2, utc=True
            ),
            "embedding_small": [[float(hours)] for hours in generated_hours_before] + [[-1.0], [-2.0]],
        }
    )

    found = activity_vector_as_of(
        vectors, team_id=1, user_id=7, as_of=ACTIVITY_AS_OF, max_age=datetime.timedelta(days=7)
    )

    if expected_hours_before is None:
        assert found is None
    else:
        assert found is not None
        assert found.embedding == [float(expected_hours_before)]
        assert found.age == datetime.timedelta(hours=expected_hours_before)
        assert found.generated_at == ACTIVITY_AS_OF - found.age


class _FakeClient:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.client_kwargs: dict[str, Any] = {}
        self.shutdowns = 0

    def capture(self, **kwargs: Any) -> None:
        self.calls.append(kwargs)

    def shutdown(self) -> None:
        self.shutdowns += 1


def _patch_capture(monkeypatch, *, cloud: bool, debug: bool) -> _FakeClient:
    client = _FakeClient()

    def build(region: str, **kwargs: Any) -> _FakeClient:
        client.client_kwargs = kwargs
        return client

    monkeypatch.setattr("products.signals.dags.inbox_ranking.training.telemetry.get_client", build)
    monkeypatch.setattr("products.signals.dags.inbox_ranking.training.telemetry.is_cloud", lambda: cloud)
    monkeypatch.setattr(settings, "DEBUG", debug)
    monkeypatch.setattr(settings, "CLOUD_DEPLOYMENT", "US" if cloud else None)
    return client


def _scores(report_ids: list[str], **overrides) -> pd.DataFrame:
    n = len(report_ids)
    base = {
        "report_id": report_ids,
        "team_id": [2] * n,
        # The default pool is the newborn one, so the default row was born on the day it was scored.
        "report_created_at": [pd.Timestamp("2026-08-10T09:00:00Z")] * n,
        "snapshot_date": [D0] * n,
        "pool": [POOL_NAME] * n,
        "model_name": [STATE_MODEL_NAME] * n,
        "model_version": ["2026-08-10"] * n,
        "model_role": [CANDIDATE_ROLE] * n,
        "feature_schema_version": [1] * n,
        "head": ["open"] * n,
        "score": [0.5] * n,
        "age_hours": [12.0] * n,
        "label_at_scoring": [False] * n,
    }
    base.update(overrides)
    return pd.DataFrame(base)


def test_unseen_pool_is_the_reports_born_on_the_partition_day():
    # A report born before D can already be a training example on D, so the pool must exclude it.
    born_on_d0 = pd.Timestamp("2026-08-10T09:00:00Z")
    pool = unseen_pool(
        _state(
            ["a", "b", "c", "d"],
            report_created_at=[born_on_d0, pd.Timestamp("2026-08-09T23:59:59Z"), born_on_d0, born_on_d0],
            signal_count=[3, 3, None, 3],
            features_observed_at=[pd.Timestamp("2026-08-11T04:00:00Z")] * 3 + [pd.Timestamp("2026-08-20T04:00:00Z")],
        ),
        D0,
    )
    # b was born the day before; c has no signal_count and d is a backfill, which build_examples drops too.
    assert pool.index.tolist() == ["a"]


@pytest.mark.parametrize("grain", [BIRTH_GRAIN, SCORING_MOMENT_GRAIN, REPORT_GRAIN])
def test_build_examples_never_covers_a_report_born_on_the_partition_day(grain):
    # What the newborn pool rests on: a builder change that reached the partition day would leak,
    # and every grain a set can select has to keep that property.
    head = HEADS_BY_NAME["open"]
    scoring_day = D0 - datetime.timedelta(days=head.horizon_days)
    newborn = pd.Timestamp("2026-08-10T09:00:00Z")
    snapshots = {
        scoring_day: assemble_snapshot(
            scoring_day,
            _state(["old"], report_created_at=[pd.Timestamp(scoring_day, tz="UTC")]),
            _labels(["old"], open_count=[0]),
        ),
        D0: assemble_snapshot(
            D0,
            _state(["old", "newborn"], report_created_at=[pd.Timestamp(scoring_day, tz="UTC"), newborn]),
            _labels(["old", "newborn"], open_count=[1, 1]),
        ),
    }
    examples = build_examples(snapshots, head, _at_grain(STATE_FEATURE_SET, grain))
    assert set(examples["report_id"]) == {"old"}


@pytest.mark.parametrize("feature_set", [STATE_FEATURE_SET, *EMBEDDING_FEATURE_SETS])
def test_birth_grain_keeps_one_row_per_report_on_the_day_it_was_created(feature_set):
    head = HEADS_BY_NAME["open"]
    ids = ["newborn", "older", "utc_start", "utc_end"]
    created = [
        BIRTH,
        BEFORE_THE_WINDOW,
        pd.Timestamp("2026-08-09T20:00:00-04:00"),
        pd.Timestamp("2026-08-10T20:00:00-04:00"),
    ]
    snapshots = _daily_snapshots(ids, head, created, days=3)
    snapshots[D0 + datetime.timedelta(days=head.horizon_days)].labels.loc[:, "open_count"] = 0
    # The state set does not read the vectors, so the same extras serve every set under test.
    extras = {key: _vector_frame({report_id: _embedding() for report_id in ids}) for key in _EMBEDDING_EXTRA_KEYS}

    examples = build_examples(snapshots, head, feature_set, extras)

    assert feature_set.example_grain == BIRTH_GRAIN
    assert examples["report_id"].is_unique
    assert examples.set_index("report_id")[["snapshot_date", "label"]].to_dict("index") == {
        "newborn": {"snapshot_date": D0, "label": 0},
        "utc_start": {"snapshot_date": D0, "label": 0},
        "utc_end": {"snapshot_date": D0 + datetime.timedelta(days=1), "label": 1},
    }
    moments = build_examples(snapshots, head, _at_grain(feature_set, SCORING_MOMENT_GRAIN), extras)
    assert moments[moments["report_id"] == "newborn"]["label"].tolist() == [0, 1, 1]


def test_reports_missing_birth_snapshot_counts_only_the_ones_a_partition_gap_costs():
    gap = D0 + datetime.timedelta(days=1)
    dates = [D0 + datetime.timedelta(days=offset) for offset in range(3 + HEADS_BY_NAME["open"].horizon_days)]
    ids = ["born_in_the_gap", "older", "utc_start", "utc_end", "label_only"]
    created = [
        pd.Timestamp(gap, tz="UTC") + pd.Timedelta(hours=9),
        BEFORE_THE_WINDOW,
        pd.Timestamp("2026-08-10T20:00:00-04:00"),
        pd.Timestamp("2026-08-11T20:00:00-04:00"),
        pd.NaT,
    ]
    snapshots = {
        date: Snapshot(
            date=date, state=_state(ids, report_created_at=created, report_team_id=[1] * 5), labels=_labels(ids)
        )
        for date in dates
        if date != gap
    }

    assert reports_missing_birth_snapshot(snapshots, dates) == 2
    assert reports_missing_birth_snapshot({}, dates) == 0
    examples = build_examples(snapshots, HEADS_BY_NAME["open"], STATE_FEATURE_SET)
    assert examples["report_id"].tolist() == ["utc_end"]


def test_build_examples_keeps_an_outcome_that_landed_on_the_reports_birth_day():
    # Many outcomes land the day the report is born. Censoring on the labels of the birth day would
    # drop those positives from the head that predicts them.
    head = HEADS_BY_NAME["open"]
    later = D0 + datetime.timedelta(days=head.horizon_days)
    ids = ["newborn", "old"]
    created = [pd.Timestamp("2026-08-10T09:00:00Z"), pd.Timestamp("2026-07-01T00:00:00Z")]
    snapshots = {
        date: assemble_snapshot(date, _state(ids, report_created_at=created), _labels(ids, open_count=[1, 1]))
        for date in (D0, later)
    }
    examples = build_examples(snapshots, head, STATE_FEATURE_SET)
    # The old report's open predates D0, so it belongs to a moment before D0 and stays censored.
    assert examples.set_index("report_id")["label"].to_dict() == {"newborn": 1}
    assert birth_day_positives(examples) == 1


def test_grading_keeps_the_scoring_moment_rows_and_reads_the_outcome_later():
    # Same rule build_examples applies, so the unseen AUC is comparable to the holdout AUC: the
    # cohort is read at the later snapshot, and a newborn keeps the outcome that landed on its
    # own birth day, which is where most outcomes land.
    head = HEADS_BY_NAME["open"]
    scores = _scores(["a", "b", "c", "d", "e"], label_at_scoring=[False, True, False, False, False])
    labels = _labels(["a", "b", "c", "e"], open_count=[1, 1, 1, 0], impression_unit_count=[1, 1, 0, 1])
    graded = graded_rows(scores, labels, head, pool=POOL_NAME).set_index("report_id")
    # c was opened with no impression and d has no labels row at all; b was opened on its birth
    # day, which the newborn pool grades rather than drops.
    assert graded["in_cohort"].to_dict() == {"a": True, "b": True, "c": True, "d": False, "e": True}
    assert graded.loc[["a", "b", "c", "e"], "outcome"].tolist() == [True, True, True, False]
    # An excluded row keeps its score with no outcome, so a calibration read can filter on the flag.
    assert pd.isna(graded.loc["d", "outcome"])


def test_grading_an_older_pool_still_drops_an_outcome_that_predates_the_score():
    # The legacy sampled pool held reports of any age, so an outcome already observed at scoring
    # time belongs to an earlier moment there and must stay out of the grade.
    head = HEADS_BY_NAME["open"]
    scores = _scores(
        ["a", "b"],
        pool=[LEGACY_POOL_NAME] * 2,
        report_created_at=[pd.Timestamp("2026-07-01T00:00:00Z")] * 2,
        label_at_scoring=[False, True],
    )
    labels = _labels(["a", "b"], open_count=[1, 1], impression_unit_count=[1, 1])
    graded = graded_rows(scores, labels, head, pool=LEGACY_POOL_NAME).set_index("report_id")
    assert graded["in_cohort"].to_dict() == {"a": True, "b": False}


def test_grading_a_status_label_head_drops_a_newborn_outcome_from_the_scoring_day():
    # build_examples reads label_provenance_ok on the scoring snapshot too, and no scores column
    # carries that verdict, so grading the row would accept a label the builder can still refuse.
    head = HEADS_BY_NAME["fixed"]
    scores = _scores(["a", "b"], label_at_scoring=[False, True])
    labels = _labels(
        ["a", "b"],
        fixed_count=[1, 1],
        impression_unit_count=[1, 1],
        label_provenance_ok=[True, True],
    )
    graded = graded_rows(scores, labels, head, pool=POOL_NAME).set_index("report_id")
    assert graded["in_cohort"].to_dict() == {"a": True, "b": False}


@pytest.mark.parametrize(
    "outcomes,scores,team_ids,expected",
    [
        # Team 3 has no positive, so it adds no team and no pair, whatever its scores.
        (
            [1, 0, 0, 0, 0, 0],
            [0.9, 0.1, 0.1, 0.1, 0.99, 0.0],
            [1, 1, 1, 1, 3, 3],
            WithinTeamAuc(auc=1.0, macro=1.0, teams=1, pairs=3),
        ),
        # Team 1 ranks its one pair right, team 2 ranks its four pairs wrong.
        (
            [1, 0, 1, 1, 0, 0],
            [0.9, 0.1, 0.1, 0.2, 0.8, 0.9],
            [1, 1, 2, 2, 2, 2],
            WithinTeamAuc(auc=0.2, macro=0.5, teams=2, pairs=5),
        ),
        # A row without a team is left out, even when it would make a pair.
        ([1, 0, 0], [0.9, 0.1, 0.95], [1, 1, None], WithinTeamAuc(auc=1.0, macro=1.0, teams=1, pairs=1)),
        ([1, 0], [0.9, float("nan")], [1, 1], NO_TEAMS),
    ],
)
def test_within_team_auc_counts_only_pairs_inside_one_team(outcomes, scores, team_ids, expected):
    result = within_team_auc(np.array(outcomes), np.array(scores), np.array(team_ids, dtype=object))
    assert result.as_dict() == pytest.approx(expected.as_dict())


def test_within_team_auc_gives_chance_to_a_team_base_rate_that_pooled_auc_rewards():
    outcomes = np.array([1, 0, 0, 0, 1, 1, 1, 0])
    base_rates = np.array([0.25] * 4 + [0.75] * 4)
    assert roc_auc_score(outcomes, base_rates) > 0.5
    assert within_team_auc(outcomes, base_rates, np.array([1] * 4 + [2] * 4)) == WithinTeamAuc(
        auc=0.5, macro=0.5, teams=2, pairs=6
    )


def test_head_grades_report_counts_and_an_undefined_auc_on_a_single_class():
    head = HEADS_BY_NAME["open"]
    labels = _labels(["a", "e"], open_count=[1, 0])
    scores = _scores(["a", "e"], score=[0.9, 0.1], label_at_scoring=[True, False])
    two_classes = graded_rows(scores, labels, head, pool=POOL_NAME)
    (grade,) = head_grades(two_classes, head, pool=POOL_NAME, scoring_partition="2026-08-10")
    assert (grade.rows, grade.positives, grade.auc, grade.base_rate) == (2, 1, 1.0, 0.5)
    # a was opened on its birth day, so the grade says how much of its signal that day carries.
    assert grade.birth_day_positives == 1
    assert grade.recency_auc == 0.5  # both reports are the same age, so newest-first cannot rank them
    # The newer report waited longer for its live score, so ranking by that delay would invert newest-first.
    staggered = _scores(
        ["a", "e"],
        score=[0.9, 0.1],
        report_created_at=[pd.Timestamp("2026-08-10T12:00:00Z"), pd.Timestamp("2026-08-10T09:00:00Z")],
        age_hours=[0.8, 0.1],
    )
    (newest_first,) = head_grades(
        graded_rows(staggered, labels, head, pool=POOL_NAME), head, pool=POOL_NAME, scoring_partition="2026-08-10"
    )
    assert newest_first.recency_auc == 1.0
    assert grade.null_auc is not None
    assert (grade.within_team.auc, grade.within_team.pairs) == (1.0, 1)
    assert grade.as_dict()["recency_within_team_auc"] == 0.5
    # A head with rows but one outcome class still reports, so the daily series has no gap.
    (single_class,) = head_grades(
        graded_rows(_scores(["e"], model_version=["2026-08-11"]), _labels(["e"], open_count=[0]), head, pool=POOL_NAME),
        head,
        pool=POOL_NAME,
        scoring_partition="2026-08-10",
    )
    assert (single_class.rows, single_class.positives, single_class.auc) == (1, 0, None)
    assert (single_class.null_auc, single_class.null_auc_std) == (None, None)
    # No AUC, and the score gap is still readable.
    assert (single_class.mean_score, single_class.expected_calibration_error) == (0.5, 0.5)
    # Counts are ints and the undefined AUC is dropped: the graded asset writes these as Dagster
    # metadata. The family and the version are in the key, so a second family or version cannot
    # overwrite the first's entries, and a missing AUC cannot borrow the other version's.
    metadata = grade_metadata([grade, single_class])
    assert metadata["open_state_xgb_2026-08-10_candidate_rows"] == dagster.MetadataValue.int(2)
    assert metadata["open_state_xgb_2026-08-10_candidate_auc"] == dagster.MetadataValue.float(1.0)
    assert metadata["open_state_xgb_2026-08-11_candidate_rows"] == dagster.MetadataValue.int(1)
    assert "open_state_xgb_2026-08-11_candidate_auc" not in metadata


@pytest.mark.parametrize(
    "observed_days,missing_fixed_column",
    [(0, False), (1, False), (2, False), (3, False), (7, False), (30, False), (31, False), (0, True), (30, True)],
)
def test_unseen_daily_evaluations_keep_baked_events_at_each_heads_horizon(
    monkeypatch, observed_days, missing_fixed_column
):
    ids = ["fast", "slow", "pending"]
    head_names = ["open", "fixed"]
    families = [STATE_MODEL_NAME, EMBEDDINGS_MODEL_NAME]
    scores = pd.concat(
        [
            _scores(ids, head=[head] * 3, model_name=[family] * 3, score=[0.9, 0.1, 0.5])
            for head in head_names
            for family in families
        ],
        ignore_index=True,
    )
    day = D0 + datetime.timedelta(days=observed_days)
    partition = day.isoformat()
    outcomes = [1, int(observed_days >= 2), 0]
    labels = _labels(ids, open_count=outcomes, fixed_count=outcomes)
    if missing_fixed_column:
        labels = labels.drop(columns=["fixed_count"])
        head_names.remove("fixed")
    prefix = settings.INBOX_RANKING_DATASET_S3_PREFIX
    storage = _ParquetS3(
        {
            partition_object_key(prefix, STATE_TABLE, partition): _parquet(_state(ids)),
            partition_object_key(prefix, LABELS_TABLE, partition): _parquet(labels),
            partition_object_key(prefix, SERVED_SCORES_TABLE, D0.isoformat()): _parquet(scores),
        }
    )
    monkeypatch.setattr(settings, "INBOX_RANKING_DATASET_S3_BUCKET", "test-bucket")
    monkeypatch.setattr("products.signals.dags.inbox_ranking.training.dag.s3_client", lambda: storage)
    client = _patch_capture(monkeypatch, cloud=True, debug=False)

    with dagster.build_asset_context(partition_key=partition) as context:
        inbox_ranking_unseen_graded(context)

    daily = [call["properties"] for call in client.calls if call["event"] == "inbox_ranking_unseen_head_evaluated"]
    expected_heads = {name for name in head_names if observed_days <= HEADS_BY_NAME[name].horizon_days}
    assert {(row["head"], row["model_name"]) for row in daily} == {
        (head, family) for head in expected_heads for family in families
    }
    for row in daily:
        assert {
            "scoring_partition": D0.isoformat(),
            "evaluation_partition": partition,
            "observed_days": observed_days,
            "is_mature": observed_days == HEADS_BY_NAME[row["head"]].horizon_days,
            "model_version": D0.isoformat(),
            "rows": 3,
            "scored_rows": 3,
            "positives": sum(outcomes),
            "cohort_coverage": 1.0,
            "mean_score": 0.5,
            "auc": 1.0 if observed_days < 2 else 0.5,
        }.items() <= row.items()
        assert datetime.datetime.fromisoformat(row["evaluated_at"]).tzinfo is not None

    baked_heads = {name for name in head_names if observed_days == HEADS_BY_NAME[name].horizon_days}
    baked = [call["properties"] for call in client.calls if call["event"] == "inbox_ranking_unseen_head_graded"]
    assert {(row["head"], row["model_name"]) for row in baked} == {
        (head, family) for head in baked_heads for family in families
    }
    for row in baked:
        daily_row = next(
            item for item in daily if (item["head"], item["model_name"]) == (row["head"], row["model_name"])
        )
        assert row.items() <= daily_row.items()

    report_events = [
        call["properties"] for call in client.calls if call["event"] == "inbox_ranking_unseen_report_graded"
    ]
    assert len(report_events) == (len(ids) * len(families) if baked_heads else 0)
    for row in report_events:
        assert row["horizon_days"] == observed_days
        assert {key.removeprefix("outcome_") for key in row if key.startswith("outcome_")} == baked_heads
    calibration = [call["properties"] for call in client.calls if call["event"] == "inbox_ranking_unseen_calibration"]
    assert {row["head"] for row in calibration} == baked_heads


@pytest.mark.parametrize("labeled", [0, 1])
def test_daily_evaluation_keeps_empty_and_single_class_cohorts_explicit(labeled):
    head = HEADS_BY_NAME["open"]
    # A report with no labels row is outside every cohort, so the unlabeled case is an empty cohort.
    graded = graded_rows(
        _scores(["pending"], head_readable=[False], classification_threshold=[0.2]),
        _labels(["pending" if labeled else "other"]),
        head,
        pool=POOL_NAME,
    )
    (grade,) = head_grades(graded, head, pool=POOL_NAME, scoring_partition=D0.isoformat(), include_empty=True)
    assert (grade.scored_rows, grade.rows, grade.positives) == (1, labeled, 0)
    assert (grade.auc, grade.recency_auc, grade.null_auc) == (None, None, None)
    assert grade.readable is False
    assert grade.classification.threshold == 0.2
    assert (grade.classification.true_positives or 0) + (grade.classification.false_positives or 0) == labeled
    assert grade.classification.recall is None
    if not labeled:
        assert (grade.mean_score, grade.base_rate, grade.expected_calibration_error) == (None, None, None)
        assert head_grades(graded, head, pool=POOL_NAME, scoring_partition=D0.isoformat()) == []


@pytest.mark.parametrize(
    "outcomes,scores,threshold,expected",
    [
        # A score equal to the threshold is a positive prediction.
        (
            [1, 1, 0, 0, 1],
            [0.3, 0.2, 0.3, 0.1, 0.05],
            0.2,
            {
                "true_positives": 2,
                "false_positives": 1,
                "true_negatives": 1,
                "false_negatives": 1,
                "precision": 2 / 3,
                "recall": 2 / 3,
                "f1": 2 / 3,
                "specificity": 0.5,
                "accuracy": 0.6,
                "balanced_accuracy": (2 / 3 + 0.5) / 2,
                "predicted_positive_rate": 0.6,
            },
        ),
        # Nothing flagged: precision has no denominator, so it and F1 are null.
        (
            [1, 0],
            [0.1, 0.1],
            0.5,
            {"true_positives": 0, "false_negatives": 1, "precision": None, "recall": 0.0, "f1": None},
        ),
        # A single-class cohort has no recall and no balanced accuracy.
        ([0, 0], [0.9, 0.1], 0.5, {"recall": None, "specificity": 0.5, "balanced_accuracy": None, "f1": None}),
        # An empty cohort with a known cut keeps zero counts and null ratios.
        (
            [],
            [],
            0.5,
            {"true_positives": 0, "false_positives": 0, "accuracy": None, "predicted_positive_rate": None},
        ),
        # A model saved before thresholds existed reports every field as null.
        ([1, 0], [0.9, 0.1], None, {"threshold": None, "true_positives": None, "precision": None}),
    ],
)
def test_classification_metrics_at_a_frozen_threshold(outcomes, scores, threshold, expected):
    metrics = classification_metrics(np.array(outcomes, dtype=bool), np.array(scores, dtype=float), threshold)
    actual = {name: getattr(metrics, name) for name in expected}
    assert actual == pytest.approx(expected)


def test_calibration_buckets_keep_a_run_of_tied_scores_in_one_bucket():
    # Splitting a run of equal scores would give each half a realized rate that depends on the
    # order the rows arrived in, and report a gap that is not there.
    scores = np.array([0.1] * 8 + [1.0, 1.0])
    outcomes = np.array([False] * 8 + [True, True])
    buckets = calibration_buckets(outcomes, scores, buckets=5)
    assert [(bucket.bucket, bucket.rows, bucket.realized_rate) for bucket in buckets] == [(1, 8, 0.0), (2, 2, 1.0)]
    # Row-weighted, so the perfectly calibrated top bucket does not count for half of the error.
    assert expected_calibration_error(buckets) == pytest.approx(0.08)


def test_calibration_error_on_tied_scores_does_not_move_with_the_row_order():
    # Ten of twenty reports on one score opened: that score is calibrated, however the frame is
    # ordered. A split run would read 0.0 interleaved and 0.5 grouped.
    tied = np.full(20, 0.5)
    interleaved = calibration_buckets(np.array([True, False] * 10), tied)
    grouped = calibration_buckets(np.array([True] * 10 + [False] * 10), tied)
    assert expected_calibration_error(interleaved) == expected_calibration_error(grouped) == 0.0


def test_calibration_buckets_fill_the_table_when_the_scores_are_distinct():
    rng = np.random.default_rng(0)
    scores = rng.random(100)
    buckets = calibration_buckets(rng.random(100) < scores, scores)
    assert len(buckets) == BUCKETS
    assert sum(bucket.rows for bucket in buckets) == 100


def test_calibration_reads_a_cohort_thinner_than_the_table_without_an_empty_bucket():
    buckets = calibration_buckets(np.array([True, False]), np.array([0.7, 0.2]))
    assert [(bucket.bucket, bucket.rows, bucket.mean_score, bucket.realized_rate) for bucket in buckets] == [
        (1, 1, 0.2, 0.0),
        (2, 1, 0.7, 1.0),
    ]
    assert expected_calibration_error(()) is None


def test_head_grades_report_the_score_gap_a_perfect_auc_hides():
    # Perfectly ranked and far too confident. AUC is 1.0 and says nothing about the gap, which is
    # what a composite score over two heads runs on.
    head = HEADS_BY_NAME["open"]
    report_ids = [f"r{index}" for index in range(10)]
    labels = _labels(report_ids, open_count=[1] + [0] * 9)
    scores = _scores(report_ids, score=[0.95, *[0.5] * 9])
    (grade,) = head_grades(
        graded_rows(scores, labels, head, pool=POOL_NAME), head, pool=POOL_NAME, scoring_partition="2026-08-10"
    )
    assert grade.auc == 1.0
    assert grade.base_rate == 0.1
    assert grade.mean_score == pytest.approx(0.545)
    assert grade.expected_calibration_error == pytest.approx(0.455)
    rows = calibration_rows([grade])
    assert [(row["bucket"], row["rows"]) for row in rows] == [(1, 9), (2, 1)]
    assert sum(bucket.rows for bucket in grade.calibration) == grade.rows
    assert {
        "head": "open",
        "model_name": STATE_MODEL_NAME,
        "model_role": CANDIDATE_ROLE,
        "pool": POOL_NAME,
        "bucket": 2,
        "positives": 1,
        "mean_score": 0.95,
        "realized_rate": 1.0,
    }.items() <= rows[-1].items()


@pytest.mark.parametrize(
    "scores,expected",
    [
        (_scores(["a"]), POOL_NAME),
        # The grader reads scores up to 14 days old, so it still meets objects written before the
        # column existed. Reading one as the current pool would mix two populations in one AUC.
        (_scores(["a"]).drop(columns=["pool"]), LEGACY_POOL_NAME),
    ],
)
def test_scored_pool_names_the_definition_a_scores_object_was_written_under(scores, expected):
    assert scored_pool(scores) == expected


@pytest.mark.parametrize(
    "scores,expected",
    [
        (_scores(["a"]), [STATE_MODEL_NAME]),
        # Rows that name no family belong to a retired one, and grading them under a null name splits the series.
        (_scores(["a"]).drop(columns=["model_name"]), []),
        (_scores(["a", "b"], model_name=[None, EMBEDDINGS_MODEL_NAME]), [EMBEDDINGS_MODEL_NAME]),
        # Named rows of a retired family are dropped too, or its grades outlive the family.
        (_scores(["a", "b"], model_name=["tabular_xgb", EMBEDDINGS_MODEL_NAME]), [EMBEDDINGS_MODEL_NAME]),
        (_scores(["a", "b"], model_name=["report_embeddings_v2", EMBEDDINGS_MODEL_NAME]), [EMBEDDINGS_MODEL_NAME]),
    ],
)
def test_with_model_names_drops_rows_that_name_no_family(scores, expected):
    assert with_model_names(scores)["model_name"].tolist() == expected


def test_head_grades_keep_every_family_apart_on_the_same_rows():
    # A grade keyed on version and role alone would pool the families into one meaningless AUC.
    head = HEADS_BY_NAME["open"]
    labels = _labels(["a", "e"], open_count=[1, 0])
    per_family = {
        STATE_MODEL_NAME: [0.9, 0.1],
        EMBEDDINGS_MODEL_NAME: [0.1, 0.9],
        NN_MODEL_NAME: [0.8, 0.2],
    }
    thresholds = {STATE_MODEL_NAME: 0.5, EMBEDDINGS_MODEL_NAME: 0.05, NN_MODEL_NAME: 0.95}
    graded = pd.concat(
        [
            graded_rows(
                _scores(
                    ["a", "e"],
                    score=score,
                    model_name=[model_name] * 2,
                    classification_threshold=[thresholds[model_name]] * 2,
                ),
                labels,
                head,
                pool=POOL_NAME,
            )
            for model_name, score in per_family.items()
        ],
        ignore_index=True,
    )
    grades = head_grades(graded, head, pool=POOL_NAME, scoring_partition="2026-08-10")
    assert [(grade.model_name, grade.rows, grade.auc) for grade in grades] == [
        (NN_MODEL_NAME, 2, 1.0),
        (EMBEDDINGS_MODEL_NAME, 2, 0.0),
        (STATE_MODEL_NAME, 2, 1.0),
    ]
    # Each model keeps the cut it saved, and never borrows another model's.
    assert [(grade.classification.threshold, grade.classification.predicted_positive_rate) for grade in grades] == [
        (0.95, 0.0),
        (0.05, 1.0),
        (0.5, 0.5),
    ]
    # And the calibration read follows the grade, so each family has its own deciles.
    assert {row["model_name"] for row in calibration_rows(grades)} == set(per_family)


def test_chance_band_is_seeded_and_sizes_the_noise_of_the_rows_it_grades():
    # The band must not move between grades of the same rows, and must widen as the rows thin out.
    rng = np.random.default_rng(7)
    outcomes = np.array([True, False] * 40)
    scores = rng.random(80)
    band = chance_band(outcomes, scores)
    assert band == chance_band(outcomes, scores)
    spread = band.auc_std
    assert spread is not None and spread > 0
    thin_band = chance_band(outcomes[:8], scores[:8])
    assert thin_band.auc_std is not None and thin_band.auc_std > spread
    # No band where the AUC itself is undefined, so the chance line has the same gaps as `auc`.
    assert chance_band(np.array([True, True]), scores[:2]) == chance_band(np.array([]), np.array([]))


@pytest.mark.parametrize("rows", [80, 8, 2])
def test_chance_band_holds_the_line_at_half_however_few_rows_it_grades(rows):
    # A sampled mean drifts off 0.5 on a thin head, and two families on the same rows would then
    # report chance lines differing by nothing but their shuffles. Two rows is the extreme case.
    rng = np.random.default_rng(7)
    outcomes = np.array([True, False] * (rows // 2))
    assert chance_band(outcomes, rng.random(rows)).auc == pytest.approx(0.5, abs=1e-9)


@pytest.mark.parametrize(
    "existing_row_count,expected",
    [
        (None, True),  # no object at all, or one written before the row-count stamp
        (0, True),
        (12, False),
    ],
)
def test_an_empty_scores_write_is_refused_over_a_partition_that_holds_rows(existing_row_count, expected):
    # A partition whose candidate predates the family layout loads no model and scores nothing.
    # Overwriting it would destroy rows the later grade reads and the state snapshot cannot rebuild.
    assert empty_scores_write_allowed(existing_row_count) is expected


@pytest.mark.parametrize(
    "existing,scored,expected",
    [
        (
            [STATE_MODEL_NAME, EMBEDDINGS_MODEL_NAME, NN_MODEL_NAME],
            [STATE_MODEL_NAME, EMBEDDINGS_MODEL_NAME],
            [NN_MODEL_NAME],
        ),
        (
            [STATE_MODEL_NAME, EMBEDDINGS_MODEL_NAME],
            [STATE_MODEL_NAME, EMBEDDINGS_MODEL_NAME],
            [],
        ),
        ([STATE_MODEL_NAME], [], [STATE_MODEL_NAME]),
        ([], [STATE_MODEL_NAME], []),
        (
            ["tabular_xgb", "title_embeddings", "report_embeddings_v2", EMBEDDINGS_MODEL_NAME],
            [EMBEDDINGS_MODEL_NAME],
            [],
        ),
    ],
    ids=["one_family_skipped", "every_family_scored", "nothing_scored", "first_write", "retired_family_held"],
)
def test_a_rewrite_that_drops_a_family_names_the_rows_it_would_delete(existing, scored, expected):
    # One object holds every family, so a re-run in a state where a family is not loadable would
    # replace the object without that family's rows, and the dt=D+horizon grade reads them off a
    # state snapshot that has aged out. The empty-write guard does not see this: two families out
    # of three is not an empty frame.
    assert (
        families_lost_by_rewrite(pd.DataFrame({"model_name": existing}), pd.DataFrame({"model_name": scored}))
        == expected
    )


def test_a_rewrite_does_not_count_a_pre_family_scores_object_as_a_family():
    # A partition written before `model_name` existed holds rows of a retired family. Reading it as a
    # family of its own would refuse every re-run of those days, which is the opposite of the guard's point.
    existing = pd.DataFrame({"report_id": ["a"], "score": [0.5]})

    assert families_lost_by_rewrite(existing, pd.DataFrame({"model_name": [STATE_MODEL_NAME]})) == []


class _ModelStoreS3:
    def __init__(self, objects: dict[str, bytes]):
        self.objects = objects

    def head_object(self, *, Bucket, Key):
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "404"}}, "HeadObject")
        return {"ContentLength": len(self.objects[Key])}

    def get_object(self, *, Bucket, Key):
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
        return {"Body": io.BytesIO(self.objects[Key])}


class _DeniedPrefixS3(_ModelStoreS3):
    def __init__(self, objects: dict[str, bytes], *, denied_prefix: str):
        super().__init__(objects)
        self.denied_prefix = denied_prefix

    def head_object(self, *, Bucket, Key):
        if Key.startswith(self.denied_prefix):
            raise ClientError({"Error": {"Code": "AccessDenied"}}, "HeadObject")
        return super().head_object(Bucket=Bucket, Key=Key)

    def get_object(self, *, Bucket, Key):
        if Key.startswith(self.denied_prefix):
            raise ClientError({"Error": {"Code": "AccessDenied"}}, "GetObject")
        return super().get_object(Bucket=Bucket, Key=Key)


@pytest.mark.parametrize(
    "cloud,debug,expected_distinct_id,expected_environment",
    [
        (True, False, DISTINCT_ID, "US"),
        (False, True, LOCAL_DISTINCT_ID, "local"),  # a laptop run lands on the dashboard, marked
        (False, False, None, None),  # a self-hosted instance never reports into PostHog's project
    ],
)
def test_training_events_capture_gate_and_local_marking(
    monkeypatch, cloud, debug, expected_distinct_id, expected_environment
):
    client = _patch_capture(monkeypatch, cloud=cloud, debug=debug)
    events = [TrainingEvent(event="inbox_ranking_candidate_trained", properties={"head": "open"})]
    capture_training_events(dagster.build_asset_context(), "2026-08-25", events)
    if expected_distinct_id is None:
        assert client.calls == []
        return
    assert client.shutdowns == 1
    (call,) = client.calls
    assert call["distinct_id"] == expected_distinct_id
    assert call["properties"]["environment"] == expected_environment


def test_capture_sizes_the_client_queue_to_the_batch(monkeypatch):
    # The SDK drops an event that meets a full queue and reports it only on its own logger. A
    # grading run enqueues one event per report, model and horizon, so a queue left at the
    # 10,000-slot default would lose the tail of the per-report events with nothing in the log.
    client = _patch_capture(monkeypatch, cloud=True, debug=False)
    events = [
        TrainingEvent(event="inbox_ranking_unseen_report_graded", properties={"report_id": str(index)})
        for index in range(10_001)
    ]
    capture_training_events(dagster.build_asset_context(), "2026-08-25", events)
    assert client.client_kwargs["max_queue_size"] >= len(events)


def test_training_events_carry_the_dashboard_contract(monkeypatch):
    # The per-head events are what the project-2 insights break down on; dropping the head
    # property, the partition-day timestamp, or the person-profile opt-out breaks every chart.
    metadata = {
        "model_name": STATE_MODEL_NAME,
        "model_version": "2026-08-25",
        "run_id": "run-1",
        "dataset_version": "v1",
        "feature_schema_version": 1,
        "lookback_days": 60,
        "holdout_days": 7,
        "heads": [
            {
                "head": "open",
                "holdout_auc": 0.67,
                "holdout_precision": 0.4,
                "readable": True,
                "file": "open.ubj",
                "holdout_file": None,
            },
            {"head": "action", "holdout_auc": None, "readable": False, "file": "action.ubj", "holdout_file": None},
        ],
        "skipped_heads": ["dismiss_wrong"],
    }
    scores = _scores(
        ["a"], model_version=["2026-08-25"], score=[0.8], label_at_scoring=[True], classification_threshold=[0.3]
    )
    graded = graded_rows(scores, _labels(["a"], open_count=[1]), HEADS_BY_NAME["open"], pool=POOL_NAME)
    grades = head_grades(graded, HEADS_BY_NAME["open"], pool=POOL_NAME, scoring_partition="2026-08-18")
    events = [
        *candidate_events(metadata),
        promotion_event(
            partition_key="2026-08-25",
            run_id="run-1",
            model_name=STATE_MODEL_NAME,
            decision=PromotionDecision(
                promote=True, reason="no champion yet", gates_passed=True, skipped_heads=("discuss",)
            ),
            incumbent_champion_version="none",
            champion_aucs={"open": 0.6},
            champion_eces={"open": 0.05},
        ),
        *unseen_head_graded_events(run_id="run-1", grades=grades),
        *unseen_calibration_events(run_id="run-1", rows=calibration_rows(grades)),
        *holdout_calibration_events(
            partition_key="2026-08-25",
            run_id="run-1",
            model_name=STATE_MODEL_NAME,
            rows=[
                {
                    "head": "open",
                    "calibration_buckets": BUCKETS,
                    "bucket": 10,
                    "rows": 4,
                    "positives": 2,
                    "mean_score": 0.6,
                    "realized_rate": 0.5,
                }
            ],
        ),
        *unseen_report_graded_events(
            run_id="run-1",
            rows=report_grade_rows({"open": graded}, pool=POOL_NAME, horizon_days=7, scoring_partition="2026-08-18"),
        ),
    ]
    client = _patch_capture(monkeypatch, cloud=True, debug=False)
    capture_training_events(dagster.build_asset_context(), "2026-08-25", events)

    by_event: dict[str, list[dict]] = {}
    for call in client.calls:
        by_event.setdefault(call["event"], []).append(call)
        assert call["distinct_id"] == DISTINCT_ID
        assert call["timestamp"] == datetime.datetime(2026, 8, 25, 12, tzinfo=datetime.UTC)
        assert call["properties"]["$process_person_profile"] is False
        assert call["properties"]["model_version"] == "2026-08-25"
    # Every model event breaks down on the family.
    for event_name in (
        "inbox_ranking_candidate_trained",
        "inbox_ranking_promotion_decided",
        "inbox_ranking_unseen_head_graded",
        "inbox_ranking_unseen_calibration",
        "inbox_ranking_holdout_calibration",
        "inbox_ranking_unseen_report_graded",
    ):
        assert all(call["properties"]["model_name"] == STATE_MODEL_NAME for call in by_event[event_name])
    candidates = by_event["inbox_ranking_candidate_trained"]
    assert [c["properties"]["head"] for c in candidates] == ["open", "action", "dismiss_wrong"]
    assert candidates[0]["properties"]["holdout_auc"] == 0.67
    assert candidates[0]["properties"]["holdout_precision"] == 0.4
    assert candidates[0]["properties"]["lookback_days"] == 60
    assert candidates[0]["properties"]["trained"] is True
    # The unseen events carry both roles, so this side needs the role to survive the same filter.
    assert all(c["properties"]["model_role"] == CANDIDATE_ROLE for c in candidates)
    assert "file" not in candidates[0]["properties"]
    # A head with nothing to fit still reports, so the readability alert sees a bad day, not a gap.
    assert {"trained": False, "readable": False}.items() <= candidates[2]["properties"].items()
    promotion_props = by_event["inbox_ranking_promotion_decided"][0]["properties"]
    assert {
        "would_promote": True,
        "gates_passed": True,
        "promoted": False,
        "incumbent_champion_version": "none",
        "skipped_heads": ["discuss"],
        "champion_open_auc_on_this_holdout": 0.6,
        "champion_open_ece_on_this_holdout": 0.05,
    }.items() <= promotion_props.items()
    # The unseen series is charted next to the holdout series, so it breaks down on the same head
    # property and carries the model it graded; the p_/outcome_ naming is what a calibration read joins on.
    head_graded_props = by_event["inbox_ranking_unseen_head_graded"][0]["properties"]
    assert {
        "head": "open",
        "model_role": CANDIDATE_ROLE,
        "scoring_partition": "2026-08-18",
        "pool": POOL_NAME,
        "horizon_days": 7,
        "rows": 1,
        "positives": 1,
        "birth_day_positives": 1,
        "readable": True,
        "auc": None,
        "mean_score": 0.8,
        "classification_threshold": 0.3,
        "true_positives": 1,
        "precision": 1.0,
        "recall": 1.0,
        "specificity": None,
    }.items() <= head_graded_props.items()
    assert head_graded_props["expected_calibration_error"] == pytest.approx(0.2)
    calibration_props = by_event["inbox_ranking_unseen_calibration"][0]["properties"]
    assert {
        "head": "open",
        "scoring_partition": "2026-08-18",
        "pool": POOL_NAME,
        "bucket": 1,
        "rows": 1,
        "positives": 1,
        "mean_score": 0.8,
        "realized_rate": 1.0,
    }.items() <= calibration_props.items()
    assert set(by_event["inbox_ranking_holdout_calibration"][0]["properties"]) >= set(calibration_props) - {
        "horizon_days",
        "scoring_partition",
        "pool",
        # The holdout side reports readability on its own per-head event, not on every bucket.
        "readable",
    }
    assert by_event["inbox_ranking_holdout_calibration"][0]["properties"]["model_role"] == CANDIDATE_ROLE
    report_graded_props = by_event["inbox_ranking_unseen_report_graded"][0]["properties"]
    assert {
        "report_id": "a",
        "model_role": CANDIDATE_ROLE,
        "scoring_partition": "2026-08-18",
        "pool": POOL_NAME,
        "horizon_days": 7,
        "in_cohort_open": True,
        "outcome_open": True,
        "p_open": 0.8,
    }.items() <= report_graded_props.items()


@pytest.mark.parametrize(
    "holdout_auc,null_auc,holdout_positives,expected",
    [
        (0.46, 0.40, 50, False),  # below chance, yet clears the null margin: the floor must reject it
        (0.70, 0.50, 50, True),  # above chance, clears the margin, enough positives
    ],
)
def test_head_readable_requires_above_chance_auc(holdout_auc, null_auc, holdout_positives, expected):
    assert _head_readable(holdout_auc, null_auc, holdout_positives, min_positives=30) is expected


def _metadata(version: str, **aucs: float | None) -> dict:
    return {
        "model_version": version,
        "heads": [{"head": head, "holdout_auc": auc, "readable": auc is not None} for head, auc in aucs.items()],
    }


@pytest.mark.parametrize(
    "candidate,champion,expected_promote,reason_fragment",
    [
        (_metadata("d2", open=0.65), None, True, "no served model"),
        (_metadata("d2", open=None), None, False, "no readable head"),
        (
            _metadata("d2", open=0.65),
            {**_metadata("d1", open=0.64), "promoted_at": "2026-08-10T00:00:00+00:00"},
            True,
            "at or above",
        ),
        (
            _metadata("d2", open=0.65 - AUC_TOLERANCE - 0.01),
            {**_metadata("d1", open=0.65), "promoted_at": "2026-08-10T00:00:00+00:00"},
            False,
            "regressed",
        ),
        (
            _metadata("d2", open=0.70),
            {**_metadata("d1", open=0.65, action=0.6), "promoted_at": "2026-08-10T00:00:00+00:00"},
            False,
            "action readable on champion but not on candidate",
        ),
        # A head retired from HEADS is never trained again, so it must not block the champion's successor.
        (
            _metadata("d2", open=0.65),
            {**_metadata("d1", open=0.64, dismiss_wrong=0.7), "promoted_at": "2026-08-10T00:00:00+00:00"},
            True,
            "at or above",
        ),
        # A backfilled older candidate, even a much better one, must not roll the champion backwards.
        (
            _metadata("2026-08-11", open=0.90),
            {**_metadata("2026-08-12", open=0.65), "promoted_at": "2026-08-10T00:00:00+00:00"},
            False,
            "not newer",
        ),
        # Re-running the champion's own partition must not re-promote it.
        (
            _metadata("2026-08-12", open=0.90),
            {**_metadata("2026-08-12", open=0.65), "promoted_at": "2026-08-10T00:00:00+00:00"},
            False,
            "not newer",
        ),
    ],
)
def test_decide_promotion(candidate, champion, expected_promote, reason_fragment):
    decision = decide_promotion(candidate, champion)
    assert decision.promote is expected_promote
    assert reason_fragment in decision.reason


_AUTO_SERVED_KEY = model_key(EMBEDDINGS_MODEL_NAME, "2026-08-10")
_AUTO_POINTER = {
    "model_key": _AUTO_SERVED_KEY,
    "model_name": EMBEDDINGS_MODEL_NAME,
    "model_version": "2026-08-10",
    "promoted_at": "2026-08-10T05:02:00+00:00",
}


def _decision(would_promote: bool, incumbent_key: str | None = _AUTO_SERVED_KEY) -> dict[str, Any]:
    return {"would_promote": would_promote, "reason": "open regressed", "incumbent_key": incumbent_key}


@pytest.mark.parametrize(
    "decisions,today,interval_days,pause,expected_version,reason_fragment",
    [
        # 05:00 three calendar days after a 05:02 promotion is under 72 hours, and still due.
        ({"2026-08-12": _decision(True)}, datetime.date(2026, 8, 13), 3, {}, "2026-08-12", "auto: newest"),
        ({"2026-08-12": _decision(True)}, datetime.date(2026, 8, 12), 3, {}, None, "promoted 2d ago"),
        (
            {"2026-08-11": _decision(True), "2026-08-12": _decision(False)},
            datetime.date(2026, 8, 13),
            3,
            {},
            "2026-08-11",
            "auto: newest",
        ),
        # Graded against a model that no longer serves, for example before a manual rollback.
        (
            {"2026-08-12": _decision(True, model_key(EMBEDDINGS_MODEL_NAME, "2026-08-01"))},
            datetime.date(2026, 8, 13),
            3,
            {},
            None,
            "graded against",
        ),
        # The run's own partition can still be training when the publish starts.
        ({"2026-08-13": _decision(True)}, datetime.date(2026, 8, 14), 3, {}, None, "no "),
        # A backfilled decision at or before the served version must not move the pointer back.
        ({"2026-08-10": _decision(True)}, datetime.date(2026, 8, 13), 3, {}, None, "no "),
        ({"2026-08-12": _decision(True)}, datetime.date(2026, 8, 13), 0, {}, None, "off"),
        ({"2026-08-12": _decision(True)}, datetime.date(2026, 8, 13), 3, {"held": True}, None, "held"),
        (
            {"2026-08-12": _decision(True)},
            datetime.date(2026, 8, 13),
            3,
            {"served_override": model_key(EMBEDDINGS_MODEL_NAME, "2026-08-01")},
            None,
            "served override",
        ),
    ],
    ids=[
        "newest_passes",
        "interval_not_elapsed",
        "older_passes_when_newest_fails",
        "other_incumbent",
        "partition_version",
        "not_newer_than_served",
        "interval_zero",
        "held",
        "served_override",
    ],
)
def test_auto_promotion_candidate(decisions, today, interval_days, pause, expected_version, reason_fragment):
    choice = auto_promotion_candidate(
        _AUTO_POINTER,
        decisions,
        partition_key="2026-08-13",
        today=today,
        interval_days=interval_days,
        **{"held": False, **pause},
    )
    assert choice.model_version == expected_version
    assert reason_fragment in choice.reason


@pytest.mark.parametrize(
    "pointer,today,pause,reason_fragment",
    [
        ({"recipe_since": "2026-12-14T05:00:00+00:00"}, datetime.date(2026, 12, 21), {}, None),
        ({"recipe_since": "2026-12-15T05:00:00+00:00"}, datetime.date(2026, 12, 21), {}, "cooldown 7d"),
        ({"promoted_at": "2026-12-20T05:00:00+00:00"}, datetime.date(2026, 12, 21), {}, None),
        (
            {"recipe_since": "2026-12-06T05:02:00+00:00", "promoted_at": "2026-12-12T05:00:00+00:00"},
            datetime.date(2026, 12, 12),
            {},
            None,
        ),
        ({"recipe_since": None, "promoted_at": "2026-12-20T05:00:00+00:00"}, datetime.date(2026, 12, 21), {}, None),
        ({"recipe_since": "2026-12-14T05:00:00+00:00"}, datetime.date(2026, 12, 21), {"interval_days": 0}, "off"),
        ({"recipe_since": "2026-12-14T05:00:00+00:00"}, datetime.date(2026, 12, 21), {"held": True}, "held"),
        (
            {"recipe_since": "2026-12-14T05:00:00+00:00"},
            datetime.date(2026, 12, 21),
            {"served_override": model_key(EMBEDDINGS_MODEL_NAME, "2026-08-01")},
            "served override",
        ),
    ],
    ids=[
        "cooldown_elapsed",
        "cooldown",
        "no_recipe_since",
        "recipe_since_copied_from_promoted_at",
        "recipe_since_unknown",
        "interval_zero",
        "held",
        "served_override",
    ],
)
def test_recipe_switch_refusal(pointer, today, pause, reason_fragment):
    refusal = recipe_switch_refusal(
        {**_AUTO_POINTER, **pointer},
        today=today,
        **{"interval_days": 1, "held": False, "served_override": None, **pause},
    )
    assert (refusal is None) if reason_fragment is None else (reason_fragment in (refusal or ""))


@pytest.mark.parametrize(
    "previous,expected_recipe_since",
    [
        (None, "2026-12-14T05:00:00+00:00"),
        ({"model_name": "report_embeddings_v2", "recipe_since": None}, "2026-12-14T05:00:00+00:00"),
        (
            {"model_name": EMBEDDINGS_MODEL_NAME, "recipe_since": "2026-12-08T05:00:00+00:00"},
            "2026-12-08T05:00:00+00:00",
        ),
        ({"model_name": EMBEDDINGS_MODEL_NAME, "promoted_at": "2026-12-13T05:00:00+00:00"}, None),
        (
            {
                "model_name": EMBEDDINGS_MODEL_NAME,
                "recipe_since": "2026-12-06T05:02:00+00:00",
                "promoted_at": "2026-12-13T05:00:00+00:00",
            },
            None,
        ),
    ],
    ids=["first_promotion", "recipe_switch", "same_recipe", "same_recipe_no_recipe_since", "same_recipe_copied"],
)
def test_served_pointer_records_when_the_recipe_started_to_serve(previous, expected_recipe_since):
    pointer = served_pointer(
        {"model_name": EMBEDDINGS_MODEL_NAME, "model_version": "2026-12-13"},
        reason="test",
        previous=previous,
        run_id="run-1",
        promoted_at=datetime.datetime(2026, 12, 14, 5, tzinfo=datetime.UTC),
        auto=True,
    )
    assert pointer["recipe_since"] == expected_recipe_since


def _gate_challenger(model_name: str, verdict: GateVerdict, *, delta: float = 0.02) -> ChallengerGate:
    read = AgeRead(
        head="open",
        age_days=3,
        birth_days=7,
        rows=1000,
        positives=600,
        graded_teams=400,
        challenger_auc=0.70 + delta,
        served_auc=0.70,
        delta=delta,
        interval_low=0.005,
        interval_high=delta + 0.015,
        bar_interval_low=0.007,
        bar_interval_high=delta + 0.013,
        challenger_ece=0.01,
        served_ece=0.01,
    )
    passed = verdict == GateVerdict.PASS
    return ChallengerGate(
        decision=ChallengerDecision(
            model_name=model_name,
            verdict=verdict,
            bar=BarResult(
                enough_evidence=True,
                met=True,
                reasons=(),
                winning_heads=("open",),
                decided_ages={"open": 3},
            ),
            consecutive_days_met=3 if passed else 2,
            reasons=() if passed else ("stability: met the bar on 2 of 3 consecutive days",),
        ),
        first_scoring_day=None,
        reads=(read,),
    )


@pytest.mark.parametrize(
    "record_served,rates,expected_order,refused",
    [
        (
            EMBEDDINGS_MODEL_NAME,
            {"small_win": 0.01, "large_win": 0.0},
            ["large_win", "small_win"],
            {"unstable": "gate verdict fail", "unscored": "not in the dt=2026-08-14 gate record"},
        ),
        (
            EMBEDDINGS_MODEL_NAME,
            {"small_win": 0.01, "large_win": 0.05},
            ["small_win"],
            {"unstable": "gate verdict fail", "unscored": "not in", "large_win": "skip rate 5.0%"},
        ),
        (
            EMBEDDINGS_MODEL_NAME,
            {"small_win": None, "large_win": 0.0},
            ["large_win"],
            {"unstable": "gate verdict fail", "unscored": "not in", "small_win": "no served scores"},
        ),
        # After a manual switch the newest record still grades against the recipe it replaced.
        (
            "nn_previous",
            {},
            [],
            dict.fromkeys(["small_win", "large_win", "unstable", "unscored"], "grades against nn_previous"),
        ),
        (None, {}, [], dict.fromkeys(["small_win", "large_win", "unstable", "unscored"], "no online gate record")),
    ],
    ids=["largest_delta_first", "skip_rate", "no_scores", "other_served_recipe", "no_record"],
)
def test_a_recipe_switch_takes_listed_stable_passes_within_the_skip_rate(record_served, rates, expected_order, refused):
    record = (
        gate_record(
            partition_key="2026-08-14",
            window_start=datetime.date(2026, 7, 16),
            served_model_name=record_served,
            gates=[
                _gate_challenger("small_win", GateVerdict.PASS, delta=0.016),
                _gate_challenger("large_win", GateVerdict.PASS, delta=0.03),
                _gate_challenger("unstable", GateVerdict.FAIL),
                _gate_challenger("unlisted_win", GateVerdict.PASS, delta=0.05),
            ],
        )
        if record_served
        else None
    )
    listed = ["small_win", "large_win", "unstable", "unscored", EMBEDDINGS_MODEL_NAME]

    passes, refused_by_gate = gate_passes(listed, record, served_model_name=EMBEDDINGS_MODEL_NAME)
    ordered, refused_by_rate = recipe_switch_order(passes, rates)

    assert [gate_pass.model_name for gate_pass in ordered] == expected_order
    reasons = {**refused_by_gate, **refused_by_rate}
    assert reasons.keys() == refused.keys()
    for name, fragment in refused.items():
        assert fragment in reasons[name]


def test_decide_promotion_grades_the_champion_on_the_candidate_holdout():
    candidate = _metadata("d2", open=0.66)
    champion = {**_metadata("d1", open=0.60), "promoted_at": "2026-08-10T00:00:00+00:00"}
    assert decide_promotion(candidate, champion).promote
    # Paired on this holdout the champion is stronger than its stored number said.
    paired = decide_promotion(candidate, champion, champion_grades={"open": _grade(auc=0.75, positives=50)})
    assert not paired.promote and "regressed" in paired.reason


def _grade(*, auc: float | None, positives: int, ece: float | None = None) -> HoldoutGrade:
    return HoldoutGrade(auc=auc, expected_calibration_error=ece, positives=positives)


def _head(name: str, auc: float, *, readable: bool) -> dict:
    return {"head": name, "holdout_auc": auc, "readable": readable}


@pytest.mark.parametrize(
    "candidate_heads,fixed_grade,expected_promote,reason_fragment,expected_skipped",
    [
        # The shared holdout is too thin to read fixed on either model: no evidence, not a regression.
        (
            [_head("open", 0.70, readable=True), _head("fixed", 0.77, readable=False)],
            _grade(auc=0.70, positives=26),
            True,
            "skipped: fixed",
            ("fixed",),
        ),
        # A thin holdout must not hide a head the candidate lost.
        ([_head("open", 0.70, readable=True)], _grade(auc=0.70, positives=0), False, "fixed not trained", ()),
        # Enough positives, the candidate sits inside its null and well under the champion: its numbers fail it.
        (
            [_head("open", 0.70, readable=True), _head("fixed", 0.55, readable=False)],
            _grade(auc=0.70, positives=40),
            False,
            "fixed regressed",
            (),
        ),
        (
            [_head("open", 0.70, readable=True), _head("fixed", 0.71, readable=True)],
            _grade(auc=0.70, positives=40),
            True,
            "every readable head",
            (),
        ),
    ],
    ids=["thin_holdout_skipped", "head_not_trained", "unreadable_regressed", "both_readable"],
)
def test_decide_promotion_skips_heads_the_shared_holdout_cannot_read(
    candidate_heads, fixed_grade, expected_promote, reason_fragment, expected_skipped
):
    candidate = {"model_version": "d2", "heads": candidate_heads}
    champion = {**_metadata("d1", open=0.70, fixed=0.70), "promoted_at": "2026-08-10T00:00:00+00:00"}

    decision = decide_promotion(
        candidate,
        champion,
        champion_grades={"open": _grade(auc=0.70, positives=60), "fixed": fixed_grade},
        min_holdout_positives={"open": 50, "fixed": 30},
    )

    assert decision.promote is expected_promote
    assert reason_fragment in decision.reason
    assert decision.skipped_heads == expected_skipped


@pytest.mark.parametrize(
    "candidate_ece,champion_eces,expected_promote",
    [
        (0.10, {"open": 0.10 - ECE_TOLERANCE - 0.01}, False),
        (0.10, {"open": 0.10 - ECE_TOLERANCE + 0.01}, True),
        # A champion fit on sampled negatives is badly calibrated, so a corrected candidate passes.
        (0.02, {"open": 0.20}, True),
        # The stored error was read on the champion's own holdout, so no paired error means no check.
        (0.30, None, True),
    ],
)
def test_decide_promotion_refuses_a_worse_calibrated_candidate(candidate_ece, champion_eces, expected_promote):
    candidate = _metadata("d2", open=0.66)
    candidate["heads"][0]["holdout_expected_calibration_error"] = candidate_ece
    champion = {**_metadata("d1", open=0.66), "promoted_at": "2026-08-10T00:00:00+00:00"}

    grade = _grade(auc=0.66, ece=(champion_eces or {}).get("open"), positives=50)
    decision = decide_promotion(candidate, champion, champion_grades={"open": grade})

    assert decision.promote is expected_promote
    assert expected_promote or "open calibration regressed" in decision.reason


_REFUSED = PromotionDecision(promote=False, reason="open regressed: 0.600 vs champion 0.700", gates_passed=False)


@pytest.mark.parametrize("with_readiness", [True, False])
def test_candidate_events_carry_the_late_group_mask_and_the_run_times(with_readiness):
    readiness = {
        "enabled_feature_groups": ["content"],
        "zeroed_feature_groups": ["already_addressed"],
        "feature_backfill": {"batch_id": "batch-1"},
        "network_fit": {"groups": {"content": {"carried_share": 0.9}}},
    }
    metadata = {
        "model_name": STATE_MODEL_NAME,
        "heads": [{"head": "open", "readable": True}, {"head": "action", "readable": False}],
        "skipped_heads": ["dismiss_wrong"],
        **({"readiness": readiness} if with_readiness else {}),
    }
    started = datetime.datetime(2026, 8, 26, 4, 30, tzinfo=datetime.UTC)

    events = candidate_events(metadata, run_times(started, started + datetime.timedelta(hours=1)))

    mask = {
        "enabled_feature_groups": ["content"],
        "zeroed_feature_groups": ["already_addressed"],
        "feature_backfill_batch_id": "batch-1",
        "content_fit_carried_share": 0.9,
    }
    times = {"run_started_at": "2026-08-26T04:30:00+00:00", "run_finished_at": "2026-08-26T05:30:00+00:00"}
    assert len(events) == 3
    for event in events:
        assert times.items() <= event.properties.items()
        if with_readiness:
            assert mask.items() <= event.properties.items()
        else:
            assert not mask.keys() & event.properties.keys()


class _UploadS3:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    def upload_fileobj(self, fileobj, bucket, key, ExtraArgs=None):
        self.objects[key] = fileobj.read()


def test_a_dataset_partition_write_captures_counts_and_no_identifiers(monkeypatch):
    capture = _patch_capture(monkeypatch, cloud=True, debug=False)
    s3 = _UploadS3()
    table = pa.table({"report_id": ["r1", "r2"], "team_id": [2, 7]})

    with dagster.build_asset_context(partition_key="2026-08-25") as context:
        write_partition(context, LABELS_TABLE, s3, "bucket", "key", table, schema_version=3)

    (call,) = capture.calls
    assert call["event"] == DATASET_PARTITION_WRITTEN_EVENT
    properties = call["properties"]
    # Counts only: a report id, a team id, text or a vector must never reach the event.
    assert properties.keys() == {
        "$process_person_profile",
        "environment",
        "partition",
        "table",
        "run_id",
        "rows",
        "bytes",
        "schema_version",
    }
    assert (properties["table"], properties["partition"], properties["rows"], properties["schema_version"]) == (
        LABELS_TABLE,
        "2026-08-25",
        2,
        3,
    )
    assert properties["bytes"] == len(s3.objects["key"])


def test_the_promotion_decided_event_never_reports_a_promotion():
    event = promotion_event(
        partition_key="2026-08-19",
        run_id="run-1",
        model_name=EMBEDDINGS_MODEL_NAME,
        decision=PromotionDecision(promote=True, reason="candidate at or above", gates_passed=True),
        incumbent_champion_version="2026-08-10",
        champion_aucs={},
        champion_eces={},
    )
    assert {"would_promote": True, "gates_passed": True, "promoted": False}.items() <= event.properties.items()
    assert "override" not in event.properties


class _FakeS3:
    def __init__(self, keys: list[str]):
        self.keys = set(keys)
        self.deleted: list[str] = []

    def get_paginator(self, _name):
        return self

    def paginate(self, *, Bucket, Prefix):
        yield {"Contents": [{"Key": key} for key in sorted(self.keys) if key.startswith(Prefix)]}

    def delete_objects(self, *, Bucket, Delete):
        self.deleted = [obj["Key"] for obj in Delete["Objects"]]
        self.keys -= set(self.deleted)


def test_rerun_removes_stale_head_files_but_keeps_what_it_just_wrote():
    folder = model_object_key("inbox_ranking", STATE_MODEL_NAME, "2026-08-19", "")
    champion = champion_object_key("inbox_ranking", STATE_MODEL_NAME)
    written = {folder + "open.ubj", folder + "open.holdout.ubj", folder + "metadata.json"}
    client = _FakeS3([*written, folder + "action.ubj", champion])
    assert _delete_other_objects(client, "bucket", folder, written) == [folder + "action.ubj"]
    assert client.keys == written | {champion}


class _EmptyS3:
    def get_object(self, *, Bucket, Key):
        raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")


def test_load_snapshots_fails_without_the_requested_partition():
    dates = snapshot_dates("2026-08-19", 2)
    assert load_snapshots(_EmptyS3(), "bucket", "inbox_ranking", dates) == {}
    with pytest.raises(dagster.Failure, match="2026-08-19"):
        load_snapshots(_EmptyS3(), "bucket", "inbox_ranking", dates, required=dates[-1])


def test_model_key_layout_is_stable():
    # The scoring sweep resolves these keys, and a prefix per family stops two families colliding.
    assert (
        model_object_key("inbox_ranking", STATE_MODEL_NAME, "2026-08-19", "open.ubj")
        == "inbox_ranking/inbox_ranking_models/v1/state_xgb/dt=2026-08-19/open.ubj"
    )
    assert (
        champion_object_key("inbox_ranking", STATE_MODEL_NAME)
        == "inbox_ranking/inbox_ranking_models/v1/state_xgb/champion.json"
    )
    assert (
        model_object_key("inbox_ranking", EMBEDDINGS_MODEL_NAME, "2026-08-19", "open.ubj")
        == "inbox_ranking/inbox_ranking_models/v1/report_embeddings_xgb/dt=2026-08-19/open.ubj"
    )
    assert snapshot_dates("2026-08-19", 2) == [
        datetime.date(2026, 8, 17),
        datetime.date(2026, 8, 18),
        datetime.date(2026, 8, 19),
    ]


class _AgeOnlyFeatureSet(FeatureSet):
    """A second set for the tests: no trainer writes one yet, so this stands in for a family that
    reads different features on the same rows."""

    name = "age_only"
    schema_version = 1
    feature_names = ("age_hours",)
    state_columns = ()

    def build_matrix(
        self, rows: pd.DataFrame, extras: Extras = NO_EXTRAS, *, as_of: datetime.datetime | None = None
    ) -> pd.DataFrame:
        return rows[["age_hours"]].astype(float)


class _CountingFeatureSet(FeatureSet):
    """`inner`, counting how many matrices are built from it."""

    def __init__(self, inner: FeatureSet) -> None:
        self.inner = inner
        self.name = inner.name
        self.schema_version = inner.schema_version
        self.feature_names = inner.feature_names
        self.state_columns = inner.state_columns
        self.extras_keys = inner.extras_keys
        self.builds = 0

    def build_matrix(
        self, rows: pd.DataFrame, extras: Extras = NO_EXTRAS, *, as_of: datetime.datetime | None = None
    ) -> pd.DataFrame:
        self.builds += 1
        return self.inner.build_matrix(rows, extras, as_of=as_of)


def _booster_ubj(feature_names: tuple[str, ...]) -> bytes:
    rows = 20
    x = pd.DataFrame({name: np.linspace(0.0, 1.0, rows) for name in feature_names})
    model = xgb.XGBClassifier(n_estimators=2, max_depth=2)
    model.fit(x, np.arange(rows) % 2)
    return bytes(model.get_booster().save_raw("ubj"))


def test_an_unreadable_scored_head_is_still_graded():
    # A head can miss min_holdout_positives on one day's holdout, and the pooled newborn grade
    # still gives it a number. The grade carries the flag instead, so the two populations stay apart.
    head = HEADS_BY_NAME["fixed"]
    scores = _scores(
        ["a", "b"],
        head=[head.name] * 2,
        score=[0.6, 0.4],
        head_readable=[False] * 2,
        classification_threshold=[0.0] * 2,
    )
    labels = _labels(["a", "b"], open_count=[1, 1], fixed_count=[1, 0])
    graded = graded_rows(scores, labels, head, pool=POOL_NAME)
    (grade,) = head_grades(graded, head, pool=POOL_NAME, scoring_partition="2026-08-10")
    assert (grade.rows, grade.positives, grade.readable) == (2, 1, False)
    assert (grade.classification.threshold, grade.classification.true_positives) == (0.0, 1)
    assert grade.as_dict()["recall"] == 1.0


def test_a_scores_object_written_before_the_readable_column_grades_as_readable():
    # The grader reads objects up to 14 days old, and those runs scored a head only when it was
    # readable, so a missing column must not turn a readable series unreadable overnight.
    head = HEADS_BY_NAME["open"]
    # _scores builds the pre-column row shape, so the frame reaching the grader carries no flag.
    graded = graded_rows(_scores(["a", "b"]), _labels(["a", "b"], open_count=[1, 0]), head, pool=POOL_NAME)
    assert graded["head_readable"].all()
    (grade,) = head_grades(graded, head, pool=POOL_NAME, scoring_partition="2026-08-10")
    assert grade.readable
    # No saved threshold either: the other metrics stay and the classification fields are null.
    assert grade.auc == 0.5
    assert grade.classification.threshold is None and grade.as_dict()["precision"] is None


def _model_metadata(**overrides) -> dict[str, Any]:
    base = {
        "feature_set": REPORT_EMBEDDINGS_FEATURE_SET.name,
        "feature_schema_version": REPORT_EMBEDDINGS_FEATURE_SET.schema_version,
        "feature_names": list(REPORT_EMBEDDINGS_FEATURE_SET.feature_names),
    }
    base.update(overrides)
    return base


def _scored_facts_metadata(**overrides) -> dict[str, Any]:
    feature_set = REPORT_EMBEDDINGS_PRIORITY_SCORED_FACTS_FEATURE_SET
    return _model_metadata(
        feature_set=feature_set.name,
        feature_schema_version=feature_set.schema_version,
        feature_names=list(feature_set.feature_names),
        **overrides,
    )


@pytest.mark.parametrize(
    "metadata,expected",
    [
        (_model_metadata(), None),
        # No declared set is left unscored rather than read as a default.
        ({key: value for key, value in _model_metadata().items() if key != "feature_set"}, "this build can produce"),
        # A set a later build introduced, or one that has been withdrawn.
        (_model_metadata(feature_set="mmoe_trunk"), "this build can produce"),
        (_model_metadata(feature_schema_version=99), "feature_schema_version 99"),
        (_model_metadata(feature_names=["age_hours"]), "feature_names differ"),
        # A set with late groups records the groups its fit zeroed, so serving zeroes the same ones.
        (_scored_facts_metadata(zeroed_feature_groups=["content"]), None),
        (_scored_facts_metadata(), "zeroed_feature_groups"),
        (_scored_facts_metadata(zeroed_feature_groups=["sources"]), "zeroed_feature_groups"),
    ],
)
def test_model_mismatch_checks_a_model_against_its_own_feature_set(metadata, expected):
    # A family on one set must not be rejected for disagreeing with another set's contract, and
    # a set this build cannot produce must not be scored on whatever matrix happens to be at hand.
    mismatch = model_mismatch(metadata)
    assert expected is None and mismatch is None or (mismatch is not None and expected in mismatch)


def test_build_examples_carries_the_columns_of_the_set_it_is_given():
    # The examples Parquet is per feature set, so a second set's object holds its own features.
    ids = ["a"]
    later = D0 + datetime.timedelta(days=HEADS_BY_NAME["open"].horizon_days)
    snapshots = {
        D0: Snapshot(date=D0, state=_state(ids), labels=_labels(ids)),
        later: Snapshot(date=later, state=_state(ids), labels=_labels(ids, open_count=[2])),
    }
    examples = build_examples(snapshots, HEADS_BY_NAME["open"], _AgeOnlyFeatureSet())
    assert list(examples.columns) == [
        "head",
        "report_id",
        "snapshot_date",
        "report_created_at",
        "team_id",
        "age_hours",
        "label",
    ]
    assert examples["age_hours"].tolist() == [12.0]


@pytest.mark.parametrize("feature_set", EMBEDDING_FEATURE_SETS)
def test_every_registered_set_is_reachable_by_the_name_a_model_records(feature_set):
    # A model names its set in `metadata.json`, and a name this build cannot resolve is left
    # unscored, so registering the set is what makes the family's boosters loadable at all.
    assert feature_set_by_name(feature_set.name) is feature_set


# Before every snapshot the tests build, so a vector counts as present unless a test says otherwise.
LANDED_EARLY = datetime.datetime(2026, 8, 1, tzinfo=datetime.UTC)
# The end of D0, the moment a D0 example or a D0 score is built as of.
SNAPSHOT_END = datetime.datetime(2026, 8, 11, tzinfo=datetime.UTC)


def _vector_frame(vectors: dict[str, object], landed: datetime.datetime = LANDED_EARLY) -> pd.DataFrame:
    """One rendering's snapshot rows, shaped like a dt=D embeddings partition."""
    return pd.DataFrame(
        {EMBEDDING_COLUMN: list(vectors.values()), EMBEDDING_INSERTED_AT_COLUMN: [landed] * len(vectors)},
        index=pd.Index(list(vectors), name="report_id"),
    )


def _report_vectors(
    vectors: dict[str, object],
    landed: datetime.datetime = LANDED_EARLY,
    *,
    feature_set: FeatureSet = REPORT_EMBEDDINGS_FEATURE_SET,
) -> Extras:
    """The side input one embedding set reads, under that set's own extras key."""
    return {feature_set.extras_keys[0]: _vector_frame(vectors, landed)}


def _embedding(*, first: float = 0.0) -> list[float]:
    return [first, *([0.5] * (EMBEDDING_DIMENSIONS - 1))]


@pytest.mark.parametrize("feature_set", EMBEDDING_FEATURE_SETS, ids=EMBEDDING_SET_IDS)
def test_report_embeddings_matrix_puts_the_vector_in_position_order(feature_set):
    # `emb_i` must be the vector's ith component: the booster is saved with these names, so a
    # transposed or reordered matrix would score a report against another dimension's splits.
    rows = _state(["a", "b"])
    ascending = [float(index) for index in range(EMBEDDING_DIMENSIONS)]
    extras = _report_vectors({"a": ascending, "b": list(reversed(ascending))}, feature_set=feature_set)

    matrix = feature_set.build_matrix(rows, extras)

    assert list(matrix.columns) == list(feature_set.feature_names)
    last = f"emb_{EMBEDDING_DIMENSIONS - 1}"
    assert matrix.loc["a", ["emb_0", last]].tolist() == [0.0, float(EMBEDDING_DIMENSIONS - 1)]
    assert matrix.loc["b", ["emb_0", last]].tolist() == [float(EMBEDDING_DIMENSIONS - 1), 0.0]


def test_the_priority_set_puts_one_column_per_level_after_the_vector():
    feature_set = REPORT_EMBEDDINGS_PRIORITY_FEATURE_SET
    rows = _state(["a", "b", "c", "d"]).assign(priority=["P0", "P3", None, "urgent"])
    extras = _report_vectors({report_id: _embedding(first=1.0) for report_id in rows.index}, feature_set=feature_set)

    matrix = feature_set.build_matrix(rows, extras)

    assert list(matrix.columns) == list(feature_set.feature_names)
    assert matrix["emb_0"].tolist() == [1.0] * 4
    levels = matrix[[f"priority_{level}" for level in PRIORITY_LEVELS]].to_numpy().tolist()
    assert levels == [[1, 0, 0, 0, 0], [0, 0, 0, 1, 0], [0] * 5, [0] * 5]
    # A frame without the column must not read as "no priority" on every row.
    with pytest.raises(ValueError, match="priority"):
        feature_set.build_matrix(rows.drop(columns=["priority"]), extras)


@pytest.mark.parametrize("feature_set", EMBEDDING_FEATURE_SETS, ids=EMBEDDING_SET_IDS)
@pytest.mark.parametrize(
    "vectors",
    [
        pytest.param({"a": None}, id="tombstoned"),  # the report keeps its row with a null vector
        pytest.param({"a": [0.5] * 8}, id="another_models_width"),
        pytest.param({"other": _embedding()}, id="no_row_for_this_report"),
        pytest.param(None, id="snapshot_missing"),  # the day's snapshot for this rendering is gone
    ],
)
def test_a_report_without_this_models_vector_is_not_an_embeddings_example(feature_set, vectors):
    # An all-missing row would teach the booster nothing but the base rate, and the source table's
    # TTL runs from report creation, so a long-lived report does lose its vector while still live.
    rows = _state(["a"])
    extras = NO_EXTRAS if vectors is None else _report_vectors(vectors, feature_set=feature_set)

    assert feature_set.buildable(rows, extras).tolist() == [False]
    assert feature_set.build_matrix(rows, extras).isna().to_numpy().all()


@pytest.mark.parametrize("feature_set", EMBEDDING_FEATURE_SETS, ids=EMBEDDING_SET_IDS)
def test_report_grain_keeps_one_example_per_report_and_needs_a_vector(feature_set):
    # The scoring-moment grain emits a near-duplicate row per snapshot, which is what 1536 columns
    # cannot afford; the report grain keeps the first snapshot a report is usable on.
    head = HEADS_BY_NAME["open"]
    snapshots = _daily_snapshots(["a", "b"], head, [BIRTH, BIRTH])
    extras = _report_vectors({"a": _embedding()}, feature_set=feature_set)

    examples = build_examples(snapshots, head, _at_grain(feature_set, REPORT_GRAIN), extras)

    assert examples["report_id"].tolist() == ["a"]
    assert examples["snapshot_date"].tolist() == [D0]
    assert examples["emb_0"].tolist() == [0.0]
    # The same snapshots at the moment grain: both reports, both days.
    moments = build_examples(snapshots, head, _at_grain(STATE_FEATURE_SET, SCORING_MOMENT_GRAIN))
    assert moments["report_id"].tolist() == ["a", "b", "a", "b"]


def _dated_moments(labels_by_day: dict[int, list[int]]) -> pd.DataFrame:
    rows = [
        (f"r{day}-{index}", pd.Timestamp(D0, tz="UTC") + pd.Timedelta(days=day, hours=index % 20), label)
        for day, labels in labels_by_day.items()
        for index, label in enumerate(labels)
    ]
    return pd.DataFrame(rows, columns=["report_id", "report_created_at", "label"])


@pytest.mark.parametrize(
    "limit,expected_days",
    [
        (None, {0, 1, 2}),
        (100, {0, 1, 2}),
        # Days 2 and 1 fit in 12 rows; day 0 would push the total past the budget.
        (12, {1, 2}),
        # Day 1 does not fit whole, so it goes rather than a subset of its reports.
        (7, {2}),
        # The newest day alone exceeds the budget and is still kept, so the head has something to fit.
        (3, {2}),
    ],
)
def test_cap_examples_keeps_whole_days_newest_first(limit, expected_days):
    # Day 0 is rich in positives, so a positive-keeping sample would raise the rate of what is kept.
    moments = _dated_moments({0: [1] * 6 + [0] * 4, 1: [1] + [0] * 5, 2: [1] + [0] * 5})

    capped = cap_examples(moments, limit)

    kept_days = set(pd.to_datetime(capped["report_created_at"]).dt.date - D0)
    assert {delta.days for delta in kept_days} == expected_days
    source_days = (pd.to_datetime(moments["report_created_at"]).dt.date - D0).map(lambda delta: delta.days)
    population = moments[source_days.isin(expected_days)]
    assert len(capped) == len(population)
    assert capped["label"].mean() == pytest.approx(population["label"].mean())
    assert cap_examples(moments, None) is moments


@pytest.mark.parametrize("feature_set", EMBEDDING_FEATURE_SETS, ids=EMBEDDING_SET_IDS)
def test_a_vector_that_landed_after_the_moment_is_not_that_moments_feature(feature_set):
    # The snapshot holds the latest vector per report, and a report is re-embedded whenever its text
    # changes (the summary workflow and every re-research run rewrite it). Taking the latest vector
    # for an earlier moment would train the family on text that did not exist when the report was
    # scored, which is the one defect that would invalidate the comparison it exists for.
    rows = _state(["a"])
    extras = _report_vectors(
        {"a": _embedding()}, landed=SNAPSHOT_END + datetime.timedelta(days=1), feature_set=feature_set
    )

    assert feature_set.buildable(rows, extras, as_of=SNAPSHOT_END).tolist() == [False]
    assert feature_set.build_matrix(rows, extras, as_of=SNAPSHOT_END).isna().to_numpy().all()
    later = SNAPSHOT_END + datetime.timedelta(days=2)
    assert feature_set.buildable(rows, extras, as_of=later).tolist() == [True]


@pytest.mark.parametrize("feature_set", EMBEDDING_FEATURE_SETS, ids=EMBEDDING_SET_IDS)
def test_report_grain_moves_the_example_to_the_first_moment_its_vector_existed_for(feature_set):
    # A report whose vector landed after its first snapshot must not be dropped outright: its
    # example belongs on the first snapshot where that vector was already the report's own.
    head = HEADS_BY_NAME["open"]
    snapshots = _daily_snapshots(["a"], head, [BIRTH])
    # Landed during D0 + 1, so D0 cannot have it and D0 + 1 can.
    extras = _report_vectors(
        {"a": _embedding()}, landed=SNAPSHOT_END + datetime.timedelta(hours=6), feature_set=feature_set
    )

    examples = build_examples(snapshots, head, _at_grain(feature_set, REPORT_GRAIN), extras)

    assert examples["snapshot_date"].tolist() == [D0 + datetime.timedelta(days=1)]
    # At the birth grain there is no later moment to move to, so the report is no example at all.
    assert build_examples(snapshots, head, feature_set, extras).empty


@pytest.mark.parametrize("feature_set", EMBEDDING_FEATURE_SETS, ids=EMBEDDING_SET_IDS)
def test_reading_a_moment_needs_the_vectors_landing_time(feature_set):
    # A side input without the landing time cannot answer "did this vector exist yet", and silently
    # treating it as current is the leak this check exists to stop.
    vectors = {feature_set.extras_keys[0]: pd.DataFrame({EMBEDDING_COLUMN: [_embedding()]}, index=["a"])}
    with pytest.raises(ValueError, match=EMBEDDING_INSERTED_AT_COLUMN):
        feature_set.buildable(_state(["a"]), vectors, as_of=SNAPSHOT_END)


@pytest.mark.parametrize("as_of", [None, SNAPSHOT_END], ids=["serving", "as_of_a_moment"])
def test_the_light_vector_side_input_keeps_the_rows_the_vectors_keep(as_of):
    # The nn examples step selects its rows from the vector lengths alone, so any drift from the
    # vector frame would change the examples while no vector is ever read.
    report_ids = ["landed", "landed_later", "no_landing_time", "tombstoned", "another_width", "twice", "twice"]
    embeddings = pa.table(
        {
            "report_id": report_ids,
            EMBEDDING_COLUMN: [_embedding(), _embedding(), _embedding(), None, [0.5] * 8, [0.5] * 8, _embedding()],
            EMBEDDING_INSERTED_AT_COLUMN: [
                LANDED_EARLY,
                SNAPSHOT_END + datetime.timedelta(days=1),
                None,
                LANDED_EARLY,
                LANDED_EARLY,
                LANDED_EARLY,
                LANDED_EARLY,
            ],
        },
        schema=pa.schema(
            [
                ("report_id", pa.string()),
                (EMBEDDING_COLUMN, pa.list_(pa.float32())),
                (EMBEDDING_INSERTED_AT_COLUMN, pa.timestamp("us", tz="UTC")),
            ]
        ),
    )
    sink = io.BytesIO()
    pq.write_table(embeddings, sink)
    rows = _state([*report_ids[:-1], "absent"])
    expected = [True, as_of is None, as_of is None, False, False, False, False]
    # Two rows per batch, so a report's rows and the batches do not line up.
    presence = report_vector_presence(pq.ParquetFile(pa.BufferReader(sink.getvalue())), batch_rows=2)

    assert REPORT_EMBEDDINGS_FEATURE_SET.buildable(rows, report_vectors(embeddings), as_of=as_of).tolist() == expected
    assert REPORT_EMBEDDINGS_FEATURE_SET.buildable(rows, presence, as_of=as_of).tolist() == expected


@pytest.mark.parametrize(
    "feature_set,extras,expected",
    [
        (STATE_FEATURE_SET, NO_EXTRAS, ()),
        (REPORT_EMBEDDINGS_FEATURE_SET, _report_vectors({"a": _embedding()}), ()),
        (REPORT_EMBEDDINGS_FEATURE_SET, NO_EXTRAS, (REPORT_EMBEDDINGS_EXTRA,)),
    ],
)
def test_a_set_declares_the_side_inputs_it_needs(feature_set, extras, expected):
    # The examples asset skips a set with a missing side input instead of rebuilding it from
    # nothing, and the scorer skips its models, so both need to ask the set what it reads.
    assert feature_set.missing_extras(extras) == expected


def _serving_metadata(
    model_name: str, version: str, *, heads=("open", "action"), readable=True, model_file=None, **overrides
):
    return {
        "model_name": model_name,
        "model_version": version,
        "heads": [{"head": head, "readable": readable, "file": model_file or f"{head}.ubj"} for head in heads],
        **overrides,
    }


def _manifest_entry(model_name: str, version: str, *, roles, heads=("open",)):
    key = model_key(model_name, version)
    return ServingManifestEntry(
        key=key,
        model_name=model_name,
        model_version=version,
        model_kind=DEFAULT_MODEL_KIND,
        roles=list(roles),
        prefix=serving_model_prefix("inbox_ranking", key),
        heads=list(heads),
    )


@pytest.mark.parametrize(
    "models,message",
    [
        # The sweep reads the served score as `results[served_key]`, so each of these makes that
        # expression ambiguous, empty or unresolvable at scoring time instead of at write time.
        (
            [
                _manifest_entry(STATE_MODEL_NAME, "2026-08-19", roles=[SERVED_ROLE]),
                _manifest_entry(EMBEDDINGS_MODEL_NAME, "2026-08-19", roles=[SERVED_ROLE]),
            ],
            "exactly one model",
        ),
        ([_manifest_entry(STATE_MODEL_NAME, "2026-08-19", roles=[CROSS_FAMILY_ROLE])], "exactly one model"),
        (
            [
                _manifest_entry(STATE_MODEL_NAME, "2026-08-19", roles=[SERVED_ROLE]),
                _manifest_entry(STATE_MODEL_NAME, "2026-08-19", roles=[CROSS_FAMILY_ROLE]),
            ],
            "must be unique",
        ),
        ([], "at least 1 item"),
        (
            [
                _manifest_entry(STATE_MODEL_NAME, "2026-08-19", roles=[SERVED_ROLE]),
                *(
                    _manifest_entry(EMBEDDINGS_MODEL_NAME, f"2026-08-{day:02d}", roles=[CROSS_FAMILY_ROLE])
                    for day in range(1, MAX_RANKING_MODEL_RESULTS + 1)
                ),
            ],
            f"at most {MAX_RANKING_MODEL_RESULTS} items",
        ),
    ],
)
def test_a_manifest_the_sweep_could_not_act_on_is_refused(models, message):
    with pytest.raises(ValidationError, match=message):
        ServingManifest(manifest_version="2026-08-19T06:00:00+00:00", models=models)


@pytest.mark.parametrize(
    "overrides,message",
    [
        # The key is the join between a manifest entry, a stored score and a model prefix. A key that
        # names a different version sends the sweep to the wrong prefix and stores the wrong identity.
        ({"key": "state_xgb@2026-08-18"}, "does not match its model"),
        # Without the file name the copy step and the store look for per-head boosters that do not exist.
        ({"model_kind": ONNX_MODEL_KIND}, f"must name {ONNX_MODEL_FILE}"),
    ],
)
def test_a_manifest_entry_the_sweep_could_not_load_is_refused(overrides, message):
    with pytest.raises(ValidationError, match=message):
        ServingManifestEntry(
            **{
                "key": "state_xgb@2026-08-19",
                "model_name": STATE_MODEL_NAME,
                "model_version": "2026-08-19",
                "model_kind": DEFAULT_MODEL_KIND,
                "roles": [SERVED_ROLE],
                "prefix": "inbox_ranking/serving/models/state_xgb@2026-08-19",
                "heads": ["open"],
                **overrides,
            }
        )


def _compose(families, served, recent=(), recent_versions=3, pinned=()):
    return compose_manifest(
        families,
        served=served,
        prefix="inbox_ranking",
        now=datetime.datetime(2026, 8, 19, 6, tzinfo=datetime.UTC),
        recent=recent,
        recent_versions=recent_versions,
        pinned=pinned,
    )


def test_no_served_pointer_publishes_nothing():
    # Composing a manifest off a champion or a recent version instead would move the served
    # model without a person choosing it.
    decision = _compose(
        [FamilyModels(name=EMBEDDINGS_MODEL_NAME, champion=_serving_metadata(EMBEDDINGS_MODEL_NAME, "2026-08-15"))],
        served=None,
        recent=[_serving_metadata(EMBEDDINGS_MODEL_NAME, "2026-08-19")],
    )
    assert decision.manifest is None
    assert "no served pointer" in decision.reason


def test_the_served_pointer_wins_over_the_champion_of_its_own_family():
    # A rollback names an older version of a family whose champion.json still names a newer one.
    decision = _compose(
        [
            FamilyModels(
                name=EMBEDDINGS_MODEL_NAME,
                champion=_serving_metadata(EMBEDDINGS_MODEL_NAME, "2026-08-15"),
            ),
            FamilyModels(name=STATE_MODEL_NAME, champion=_serving_metadata(STATE_MODEL_NAME, "2026-08-10")),
        ],
        served=_serving_metadata(EMBEDDINGS_MODEL_NAME, "2026-08-01"),
    )
    assert decision.manifest is not None
    assert [(entry.key, entry.roles) for entry in decision.manifest.models] == [
        (model_key(EMBEDDINGS_MODEL_NAME, "2026-08-01"), [SERVED_ROLE]),
        (model_key(STATE_MODEL_NAME, "2026-08-10"), [CROSS_FAMILY_ROLE]),
    ]


@pytest.mark.parametrize(
    "recent,recent_versions,expected_recent",
    [
        # The newest versions are the paired reads the sweep exists for, newest first.
        (
            [("2026-08-19", True), ("2026-08-18", True), ("2026-08-17", True), ("2026-08-16", True)],
            3,
            ["2026-08-19", "2026-08-18", "2026-08-17"],
        ),
        # The served version is already an entry, so it gains no second one and frees its slot.
        (
            [("2026-08-19", True), ("2026-08-15", True), ("2026-08-14", True), ("2026-08-13", True)],
            3,
            ["2026-08-19", "2026-08-14", "2026-08-13"],
        ),
        # An unreadable version has no holdout number to pair the served model against.
        ([("2026-08-19", False), ("2026-08-18", True)], 3, ["2026-08-18"]),
        # The same version read twice is one entry.
        ([("2026-08-19", True), ("2026-08-19", True), ("2026-08-18", True)], 3, ["2026-08-19", "2026-08-18"]),
        ([("2026-08-19", True)], 0, []),
    ],
)
def test_the_served_family_keeps_its_newest_distinct_readable_versions(recent, recent_versions, expected_recent):
    decision = _compose(
        [],
        served=_serving_metadata(EMBEDDINGS_MODEL_NAME, "2026-08-15"),
        recent=[_serving_metadata(EMBEDDINGS_MODEL_NAME, version, readable=readable) for version, readable in recent],
        recent_versions=recent_versions,
    )
    assert decision.manifest is not None
    assert [(entry.roles, entry.model_version) for entry in decision.manifest.models] == [
        ([SERVED_ROLE], "2026-08-15"),
        *(([RECENT_ROLE], version) for version in expected_recent),
    ]


def test_a_family_with_no_readable_head_is_left_out():
    # A manifest lists only models a store can load and a reader can judge, so it must not gain an entry the sweep would score blind.
    decision = _compose(
        [
            FamilyModels(
                name=EMBEDDINGS_MODEL_NAME,
                champion=_serving_metadata(EMBEDDINGS_MODEL_NAME, "2026-08-15"),
            ),
            FamilyModels(name=STATE_MODEL_NAME, champion=_serving_metadata(STATE_MODEL_NAME, "2026-08-10")),
            FamilyModels(
                name=NN_MODEL_NAME,
                champion=_serving_metadata(NN_MODEL_NAME, "2026-08-12", readable=False),
            ),
        ],
        served=_serving_metadata(EMBEDDINGS_MODEL_NAME, "2026-08-15"),
    )
    assert decision.manifest is not None
    assert [entry.model_name for entry in decision.manifest.models] == [EMBEDDINGS_MODEL_NAME, STATE_MODEL_NAME]


def test_the_cap_drops_cross_family_entries_before_the_paired_read():
    # `RankingScore` refuses a row over the cap, so the manifest is capped at the same number. The
    # served entry and its recent version are the reads the sweep exists for.
    families = [
        FamilyModels(name=EMBEDDINGS_MODEL_NAME, champion=_serving_metadata(EMBEDDINGS_MODEL_NAME, "2026-08-15")),
        *(
            FamilyModels(name=f"family_{index}", champion=_serving_metadata(f"family_{index}", "2026-08-10"))
            for index in range(5)
        ),
    ]
    decision = _compose(
        families,
        served=_serving_metadata(EMBEDDINGS_MODEL_NAME, "2026-08-15"),
        recent=[_serving_metadata(EMBEDDINGS_MODEL_NAME, "2026-08-19")],
    )
    assert decision.manifest is not None
    assert [entry.roles[0] for entry in decision.manifest.models] == [
        SERVED_ROLE,
        RECENT_ROLE,
        *[CROSS_FAMILY_ROLE] * (MAX_RANKING_MODEL_RESULTS - 2),
    ]


@pytest.mark.parametrize("served", [family.name for family in serving_families()])
def test_the_default_manifest_scores_every_serving_family(served):
    # A serving family past the cap trains every day and never gets an online score.
    decision = compose_manifest(
        [],
        served=_serving_metadata(served, "2026-08-15"),
        prefix="inbox_ranking",
        now=datetime.datetime(2026, 8, 19, 6, tzinfo=datetime.UTC),
        recent=[_serving_metadata(served, f"2026-08-{day}") for day in (19, 18, 17, 16)],
        recent_versions=settings.INBOX_RANKING_SERVING_RECENT_VERSIONS,
        challengers=[_serving_metadata(family.name, "2026-08-18") for family in serving_families()],
    )
    assert decision.manifest is not None
    roles = [entry.roles[0] for entry in decision.manifest.models]
    assert roles.count(RECENT_ROLE) == settings.INBOX_RANKING_SERVING_RECENT_VERSIONS
    assert {entry.model_name for entry in decision.manifest.models if entry.roles == [CHALLENGER_ROLE]} == {
        family.name for family in serving_families() if family.name != served
    }


def test_a_pinned_model_is_kept_and_capped_after_the_recent_versions():
    families = [
        FamilyModels(name=EMBEDDINGS_MODEL_NAME, champion=_serving_metadata(EMBEDDINGS_MODEL_NAME, "2026-08-15")),
        FamilyModels(name=STATE_MODEL_NAME, champion=_serving_metadata(STATE_MODEL_NAME, "2026-08-10")),
    ]
    pinned = [_serving_metadata(EMBEDDINGS_MODEL_NAME, f"2026-08-0{day}", readable=False) for day in range(1, 5)]
    # A pin of a model the manifest already names gains no second entry.
    pinned.insert(0, _serving_metadata(EMBEDDINGS_MODEL_NAME, "2026-08-19"))

    decision = _compose(
        families,
        served=_serving_metadata(EMBEDDINGS_MODEL_NAME, "2026-08-15"),
        recent=[_serving_metadata(EMBEDDINGS_MODEL_NAME, f"2026-08-{day}") for day in (19, 18, 17)],
        pinned=pinned,
    )

    assert decision.manifest is not None
    assert [(entry.roles[0], entry.model_version) for entry in decision.manifest.models] == [
        (SERVED_ROLE, "2026-08-15"),
        (RECENT_ROLE, "2026-08-19"),
        (RECENT_ROLE, "2026-08-18"),
        (RECENT_ROLE, "2026-08-17"),
        *((PINNED_ROLE, f"2026-08-0{day}") for day in range(1, 5)),
    ][:MAX_RANKING_MODEL_RESULTS]


def test_a_model_published_before_model_kind_existed_reads_as_xgboost():
    # The early models were written without the field; reading it as missing would leave the
    # model store with nothing to dispatch on.
    decision = _compose([], served=_serving_metadata(EMBEDDINGS_MODEL_NAME, "2026-08-15"))
    assert decision.manifest is not None
    assert decision.manifest.served.model_kind == DEFAULT_MODEL_KIND


class _AppObjectStore:
    """The deployment's object store, the one the Temporal workers can reach."""

    def __init__(
        self,
        existing: dict[str, bytes] | None = None,
        fail_on: str | None = None,
        metadata: dict[str, dict[str, str]] | None = None,
    ):
        self.objects = dict(existing or {})
        self.metadata = dict(metadata or {})
        self.fail_on = fail_on
        self.written: list[str] = []
        self.extras: dict[str, dict[str, Any] | None] = {}

    def head_object(self, bucket: str, file_key: str) -> dict[str, Any] | None:
        if file_key not in self.objects:
            return None
        return {"ContentLength": len(self.objects[file_key]), "Metadata": self.metadata.get(file_key, {})}

    def write(self, bucket: str, key: str, content: str | bytes, extras: dict[str, Any] | None) -> None:
        if self.fail_on is not None and self.fail_on in key:
            raise RuntimeError("object store write failed")
        self.objects[key] = content if isinstance(content, bytes) else content.encode()
        self.written.append(key)
        self.extras[key] = extras


_FEATURE_FIELDS: dict[str, Any] = {
    "feature_set": REPORT_EMBEDDINGS_FEATURE_SET.name,
    "feature_schema_version": REPORT_EMBEDDINGS_FEATURE_SET.schema_version,
    "feature_names": list(REPORT_EMBEDDINGS_FEATURE_SET.feature_names),
}


def _served_pointer(model_name: str, version: str) -> bytes:
    return json.dumps(
        {"model_key": model_key(model_name, version), "model_name": model_name, "model_version": version}
    ).encode()


def _serving_dataset_s3(
    prefix: str, partition_key: str, model_kind: str = DEFAULT_MODEL_KIND, project_vector_kinds: tuple[str, ...] = ()
):
    """The dataset bucket holding the served model, the pointer that names it, and one candidate of
    the same family. The family's `champion.json` names the candidate, so a publish that read it
    instead of the pointer would serve the wrong version."""
    onnx = model_kind == ONNX_MODEL_KIND
    model_file = ONNX_MODEL_FILE if onnx else "open.ubj"

    def metadata(version: str) -> dict[str, Any]:
        kind: dict[str, Any] = {"model_kind": model_kind, "model_file": ONNX_MODEL_FILE} if onnx else {}
        if project_vector_kinds:
            kind["project_vector_kinds"] = list(project_vector_kinds)
        return _serving_metadata(EMBEDDINGS_MODEL_NAME, version, heads=("open",), **_FEATURE_FIELDS, **kind)

    objects: dict[str, bytes] = {}
    for version in ("2026-08-15", partition_key):
        folder = model_object_key(prefix, EMBEDDINGS_MODEL_NAME, version, "")
        objects[folder + METADATA_FILE] = json.dumps(metadata(version)).encode()
        objects[folder + model_file] = f"booster-{version}".encode()
    objects[champion_object_key(prefix, EMBEDDINGS_MODEL_NAME)] = json.dumps(metadata(partition_key)).encode()
    objects[served_object_key(prefix)] = _served_pointer(EMBEDDINGS_MODEL_NAME, "2026-08-15")
    return _ModelStoreS3(objects)


def _run_serving_manifest(
    monkeypatch: pytest.MonkeyPatch,
    store: _AppObjectStore,
    dataset_objects: dict[str, bytes] | None = None,
    mirror: _AppObjectStore | None = None,
    dataset_client: _ModelStoreS3 | None = None,
    families: tuple[ModelFamily, ...] = (
        ModelFamily(name=EMBEDDINGS_MODEL_NAME, feature_set=REPORT_EMBEDDINGS_FEATURE_SET),
    ),
) -> _FakeClient:
    partition_key = "2026-08-19"
    prefix = settings.INBOX_RANKING_DATASET_S3_PREFIX
    capture = _patch_capture(monkeypatch, cloud=True, debug=False)
    monkeypatch.setattr("products.signals.dags.inbox_ranking.training.dag.MODEL_FAMILIES", families)
    client = dataset_client or (
        _ModelStoreS3(dataset_objects) if dataset_objects is not None else _serving_dataset_s3(prefix, partition_key)
    )
    monkeypatch.setattr("products.signals.dags.inbox_ranking.training.dag.s3_client", lambda: client)
    monkeypatch.setattr("posthog.storage.object_storage.object_storage_client", lambda: store)
    monkeypatch.setattr(settings, "INBOX_RANKING_SERVING_MIRROR_BUCKET", "mirror-bucket" if mirror else "")

    def mirror_storage() -> _AppObjectStore:
        assert mirror is not None, "no mirror is set, so nothing may reach a second store"
        return mirror

    monkeypatch.setattr("products.signals.dags.inbox_ranking.training.dag.serving_mirror_storage", mirror_storage)
    _publish_manifest(dagster.build_asset_context(partition_key=partition_key), partition_key, "run-1")
    return capture


def _manifest_event(capture: _FakeClient) -> dict[str, Any]:
    [event] = [call["properties"] for call in capture.calls if call["event"] == SERVING_MANIFEST_PUBLISHED_EVENT]
    # Both the published and the refused path report when the step really ran.
    assert event["run_started_at"] <= event["run_finished_at"]
    return event


@pytest.mark.parametrize(
    "mirrored,model_kind,model_file",
    [
        (False, DEFAULT_MODEL_KIND, "open.ubj"),
        (True, DEFAULT_MODEL_KIND, "open.ubj"),
        (False, ONNX_MODEL_KIND, ONNX_MODEL_FILE),
    ],
)
def test_publishing_copies_every_model_the_manifest_names_and_writes_the_manifest_last(
    monkeypatch: pytest.MonkeyPatch, mirrored: bool, model_kind: str, model_file: str
) -> None:
    # The EU sweep reads the mirror, so it needs the same files, in the same order, as the primary.
    prefix = settings.INBOX_RANKING_DATASET_S3_PREFIX
    store = _AppObjectStore()
    mirror = _AppObjectStore() if mirrored else None
    dataset = _serving_dataset_s3(prefix, "2026-08-19", model_kind=model_kind)
    capture = _run_serving_manifest(monkeypatch, store, mirror=mirror, dataset_client=dataset)

    manifest = ServingManifest.model_validate_json(store.objects[serving_manifest_key(prefix)])
    assert manifest.served.key == model_key(EMBEDDINGS_MODEL_NAME, "2026-08-15")
    # Every entry the manifest names has its record and its model file in the store the sweep reads.
    for entry in manifest.models:
        assert (entry.model_kind, entry.heads, entry.files) == (model_kind, ["open"], [model_file])
        assert f"{entry.prefix}/{METADATA_FILE}" in store.objects
        assert f"{entry.prefix}/{model_file}" in store.objects
    assert store.written[-1] == serving_manifest_key(prefix)
    assert all("ACL" not in (extras or {}) for extras in store.extras.values())
    if mirror is not None:
        assert mirror.objects == store.objects
        assert mirror.written[-1] == serving_manifest_key(prefix)
        # The mirror bucket is in another account, and its policy refuses a write without this ACL.
        assert all((extras or {}).get("ACL") == "bucket-owner-full-control" for extras in mirror.extras.values())
    assert _manifest_event(capture).get("mirror_published") is (True if mirrored else None)


def test_a_failed_mirror_leaves_the_primary_publish_intact(monkeypatch: pytest.MonkeyPatch) -> None:
    prefix = settings.INBOX_RANKING_DATASET_S3_PREFIX
    store = _AppObjectStore()
    mirror = _AppObjectStore(fail_on="open.ubj")
    capture = _run_serving_manifest(monkeypatch, store, mirror=mirror)

    assert serving_manifest_key(prefix) in store.objects
    assert serving_manifest_key(prefix) not in mirror.objects
    event = _manifest_event(capture)
    assert event["published"] is True
    assert event["mirror_published"] is False


@pytest.mark.parametrize(
    "source_present,already_published,mirrored",
    [(True, False, False), (True, True, False), (True, False, True), (False, False, False)],
)
def test_project_vectors_are_published_before_the_manifest_that_names_them(
    monkeypatch: pytest.MonkeyPatch, source_present: bool, already_published: bool, mirrored: bool
) -> None:
    prefix = settings.INBOX_RANKING_DATASET_S3_PREFIX
    partition_key = "2026-08-19"
    target = serving_project_vectors_key(prefix, partition_key)
    previous = b'{"manifest_version": "2026-08-18T06:00:00+00:00"}'
    existing = {serving_manifest_key(prefix): previous}
    if already_published:
        existing[target] = b"published before"
    store = _AppObjectStore(existing)
    mirror = _AppObjectStore() if mirrored else None
    dataset = _serving_dataset_s3(
        prefix, partition_key, model_kind=ONNX_MODEL_KIND, project_vector_kinds=("typical", "open", "action", "dismiss")
    )
    if source_present:
        dataset.objects[partition_object_key(prefix, PROJECT_VECTORS_TABLE, partition_key)] = b"vectors"

    if not source_present:
        with pytest.raises(dagster.Failure, match="project vectors"):
            _run_serving_manifest(monkeypatch, store, dataset_client=dataset)
        assert store.objects[serving_manifest_key(prefix)] == previous
        return
    _run_serving_manifest(monkeypatch, store, mirror=mirror, dataset_client=dataset)

    manifest = ServingManifest.model_validate_json(store.objects[serving_manifest_key(prefix)])
    assert manifest.project_vectors == target
    assert all(entry.reads_project_vectors for entry in manifest.models)
    assert store.objects[target] == (b"published before" if already_published else b"vectors")
    assert store.written[-1] == serving_manifest_key(prefix)
    assert (target in store.written) is not already_published
    if mirror is not None:
        # Team-level vectors stay in the deployment that owns the teams, and a served model that
        # reads them could not score there, so the mirror keeps its previous manifest.
        assert mirror.objects == {}


@pytest.mark.parametrize(
    "source_present,already_published,write_fails",
    [(True, False, False), (True, True, False), (False, False, False), (True, False, True)],
)
def test_user_vectors_are_published_when_present_and_never_block_the_manifest_or_reach_the_mirror(
    monkeypatch: pytest.MonkeyPatch, source_present: bool, already_published: bool, write_fails: bool
) -> None:
    prefix = settings.INBOX_RANKING_DATASET_S3_PREFIX
    partition_key = "2026-08-19"
    target = serving_user_vectors_key(prefix, partition_key)
    store = _AppObjectStore(
        {target: b"published before"} if already_published else None, fail_on="/user_vectors/" if write_fails else None
    )
    mirror = _AppObjectStore()
    dataset = _serving_dataset_s3(prefix, partition_key)
    if source_present:
        dataset.objects[partition_object_key(prefix, USER_VECTORS_TABLE, partition_key)] = b"user vectors"
    capture = _run_serving_manifest(monkeypatch, store, mirror=mirror, dataset_client=dataset)

    named = source_present and not write_fails
    manifest = ServingManifest.model_validate_json(store.objects[serving_manifest_key(prefix)])
    assert manifest.user_vectors == (target if named else None)
    assert _manifest_event(capture)["user_vectors_key"] == manifest.user_vectors
    assert store.written[-1] == serving_manifest_key(prefix)
    if named and not already_published:
        assert store.objects[target] == b"user vectors"
        assert store.extras[target] == {
            "Metadata": {PROJECT_VECTORS_SCHEMA_VERSION_METADATA_KEY: str(USER_VECTORS_SCHEMA_VERSION)}
        }
    # Per-user data stays in the deployment that owns the users.
    assert not any("/user_vectors/" in key for key in mirror.objects)
    assert ServingManifest.model_validate_json(mirror.objects[serving_manifest_key(prefix)]).user_vectors is None


_MIRROR_PARTITION = "2026-08-19"


def _mirror_day(offset: int) -> str:
    return (datetime.date.fromisoformat(_MIRROR_PARTITION) - datetime.timedelta(days=offset)).isoformat()


def _mirror_vectors_metadata(engagement_offset: int, schema_version: int = PROJECT_VECTORS_SCHEMA_VERSION):
    return {
        PROJECT_VECTORS_SCHEMA_VERSION_METADATA_KEY: str(schema_version),
        PROJECT_VECTORS_ENGAGEMENT_DATE_METADATA_KEY: _mirror_day(engagement_offset),
    }


@pytest.mark.parametrize(
    "mirror_days,expected_offset,skip_reason",
    [
        ({0: _mirror_vectors_metadata(1)}, 0, None),
        ({0: _mirror_vectors_metadata(1, schema_version=1)}, 0, None),
        ({1: _mirror_vectors_metadata(2)}, 1, None),
        (
            {
                0: _mirror_vectors_metadata(1, schema_version=PROJECT_VECTORS_SCHEMA_VERSION + 1),
                1: _mirror_vectors_metadata(2),
            },
            1,
            None,
        ),
        ({}, None, NO_FRESH_PROJECT_VECTORS),
        ({4: _mirror_vectors_metadata(5)}, None, NO_FRESH_PROJECT_VECTORS),
        (
            {0: _mirror_vectors_metadata(1, schema_version=PROJECT_VECTORS_SCHEMA_VERSION + 1)},
            None,
            UNKNOWN_SCHEMA_VERSION,
        ),
        ({0: _mirror_vectors_metadata(4)}, None, STALE_ENGAGEMENT_EXPORT),
        (
            {0: {PROJECT_VECTORS_SCHEMA_VERSION_METADATA_KEY: str(PROJECT_VECTORS_SCHEMA_VERSION)}},
            None,
            STALE_ENGAGEMENT_EXPORT,
        ),
    ],
)
def test_the_mirror_manifest_names_the_mirror_regions_own_fresh_project_vectors(
    monkeypatch: pytest.MonkeyPatch,
    mirror_days: dict[int, dict[str, str]],
    expected_offset: int | None,
    skip_reason: str | None,
) -> None:
    prefix = settings.INBOX_RANKING_DATASET_S3_PREFIX
    mirror_keys = {offset: serving_project_vectors_key(prefix, _mirror_day(offset)) for offset in mirror_days}
    # The fake has no read method, so a publish that read a mirror object body would fail the mirror.
    mirror = _AppObjectStore(
        dict.fromkeys(mirror_keys.values(), b"mirror region vectors"),
        metadata={key: mirror_days[offset] for offset, key in mirror_keys.items()},
    )
    before = dict(mirror.objects)
    dataset = _serving_dataset_s3(
        prefix,
        _MIRROR_PARTITION,
        model_kind=ONNX_MODEL_KIND,
        project_vector_kinds=("typical", "open", "action", "dismiss"),
    )
    dataset.objects[partition_object_key(prefix, PROJECT_VECTORS_TABLE, _MIRROR_PARTITION)] = b"this region vectors"
    capture = _run_serving_manifest(monkeypatch, _AppObjectStore(), mirror=mirror, dataset_client=dataset)

    event = _manifest_event(capture)
    assert b"this region vectors" not in mirror.objects.values()
    assert not any("/project_vectors/" in key for key in mirror.written)
    if expected_offset is None:
        assert mirror.objects == before
        assert event["mirror_published"] is False
        assert event["mirror_skip_reason"] == skip_reason
        assert event["mirror_project_vectors_key"] is None
        return
    manifest = ServingManifest.model_validate_json(mirror.objects[serving_manifest_key(prefix)])
    assert manifest.served.reads_project_vectors
    assert manifest.project_vectors == mirror_keys[expected_offset]
    assert mirror.written[-1] == serving_manifest_key(prefix)
    assert event["mirror_published"] is True
    assert "mirror_skip_reason" not in event
    assert event["mirror_project_vectors_key"] == mirror_keys[expected_offset]
    assert event["mirror_project_vectors_date"] == _mirror_day(expected_offset)
    assert event["mirror_engagement_export_date"] == _mirror_day(expected_offset + 1)


def test_recent_versions_and_challengers_come_from_the_window_and_skip_a_version_missing_its_booster(monkeypatch):
    # A booster deleted by a re-run would fail the whole publish, and a version older than the
    # window would keep a stale model in every pass. A challenger is one version per other family,
    # from its last 2 days.
    prefix = settings.INBOX_RANKING_DATASET_S3_PREFIX
    client = _serving_dataset_s3(prefix, "2026-08-19")
    for name, version, booster in (
        (EMBEDDINGS_MODEL_NAME, "2026-08-18", True),
        (EMBEDDINGS_MODEL_NAME, "2026-08-17", False),
        (EMBEDDINGS_MODEL_NAME, "2026-08-13", True),
        (NN_WITH_PRIO_MODEL_NAME, "2026-08-19", False),
        (NN_WITH_PRIO_MODEL_NAME, "2026-08-18", True),
        (NN_MODEL_NAME, "2026-08-17", True),
        # Readable, with every file, and newest in the window: an experiment never serves, so it is
        # no challenger either.
        (EXPERIMENT_MODEL_NAME, "2026-08-19", True),
    ):
        folder = model_object_key(prefix, name, version, "")
        client.objects[folder + METADATA_FILE] = json.dumps(
            _serving_metadata(name, version, heads=("open",), **_FEATURE_FIELDS)
        ).encode()
        if booster:
            client.objects[folder + "open.ubj"] = b"booster"
    monkeypatch.setattr(settings, "INBOX_RANKING_SERVING_RECENT_VERSIONS", 3)
    store = _AppObjectStore()

    _run_serving_manifest(monkeypatch, store, dataset_client=client, families=(*MODEL_FAMILIES, _EXPERIMENT_FAMILY))

    manifest = ServingManifest.model_validate_json(store.objects[serving_manifest_key(prefix)])
    assert [(entry.model_name, entry.model_version, entry.roles) for entry in manifest.models] == [
        (EMBEDDINGS_MODEL_NAME, "2026-08-15", [SERVED_ROLE]),
        (EMBEDDINGS_MODEL_NAME, "2026-08-19", [RECENT_ROLE]),
        (EMBEDDINGS_MODEL_NAME, "2026-08-18", [RECENT_ROLE]),
        (NN_WITH_PRIO_MODEL_NAME, "2026-08-18", [CHALLENGER_ROLE]),
    ]


class _FailingVersionS3(_ModelStoreS3):
    def __init__(self, objects: dict[str, bytes], *, failing_prefix: str, code: str):
        super().__init__(objects)
        self.failing_prefix = failing_prefix
        self.code = code

    def get_object(self, *, Bucket, Key):
        if Key.startswith(self.failing_prefix):
            raise ClientError({"Error": {"Code": self.code}}, "GetObject")
        return super().get_object(Bucket=Bucket, Key=Key)


@pytest.mark.parametrize("code,published", [("AccessDenied", True), ("SlowDown", False), ("InternalError", False)])
def test_a_recent_version_read_error_skips_only_a_missing_key(monkeypatch, code, published):
    # A throttled read that skipped the version would publish a manifest without it and bypass
    # the asset retry, so only the 403 S3 gives for a missing key may drop a recent version.
    prefix = settings.INBOX_RANKING_DATASET_S3_PREFIX
    base = _serving_dataset_s3(prefix, "2026-08-19")
    client = _FailingVersionS3(
        base.objects,
        failing_prefix=model_object_key(prefix, EMBEDDINGS_MODEL_NAME, "2026-08-19", ""),
        code=code,
    )
    store = _AppObjectStore()

    if published:
        _run_serving_manifest(monkeypatch, store, dataset_client=client)
        manifest = ServingManifest.model_validate_json(store.objects[serving_manifest_key(prefix)])
        assert [entry.model_version for entry in manifest.models] == ["2026-08-15"]
    else:
        with pytest.raises(ClientError):
            _run_serving_manifest(monkeypatch, store, dataset_client=client)
        assert serving_manifest_key(prefix) not in store.objects


def test_a_version_already_in_the_store_is_not_copied_again(monkeypatch):
    # A model version is immutable, so re-copying it every day would move the boosters of every
    # entry, one of which is 1536 columns wide, for no change.
    champion_prefix = serving_model_prefix(
        settings.INBOX_RANKING_DATASET_S3_PREFIX, model_key(EMBEDDINGS_MODEL_NAME, "2026-08-15")
    )
    store = _AppObjectStore({f"{champion_prefix}/{METADATA_FILE}": b"already here"})
    _run_serving_manifest(monkeypatch, store)
    prefix = settings.INBOX_RANKING_DATASET_S3_PREFIX

    assert store.objects[f"{champion_prefix}/{METADATA_FILE}"] == b"already here"
    assert f"{champion_prefix}/open.ubj" not in store.objects
    # The recent version was not there, so it was copied and the manifest still names both.
    manifest = ServingManifest.model_validate_json(store.objects[serving_manifest_key(prefix)])
    assert len(manifest.models) == 2


@pytest.mark.parametrize("source_present", [True, False])
def test_a_failed_copy_leaves_the_previous_manifest_serving(monkeypatch, source_present):
    # Writing the manifest before the copies finished would point the sweep at a model whose
    # booster never arrived, which fails every report rather than leaving yesterday's order.
    prefix = settings.INBOX_RANKING_DATASET_S3_PREFIX
    previous = b'{"manifest_version": "2026-08-18T06:00:00+00:00"}'
    store = _AppObjectStore({serving_manifest_key(prefix): previous}, fail_on="open.ubj" if source_present else None)
    # Without its booster the served model fails the pin check, so nothing is composed or copied.
    pointer_only = {
        served_object_key(prefix): _served_pointer(EMBEDDINGS_MODEL_NAME, "2026-08-15"),
        model_object_key(prefix, EMBEDDINGS_MODEL_NAME, "2026-08-15", METADATA_FILE): json.dumps(
            _serving_metadata(EMBEDDINGS_MODEL_NAME, "2026-08-15", heads=("open",), **_FEATURE_FIELDS)
        ).encode(),
    }

    if source_present:
        with pytest.raises(RuntimeError):
            _run_serving_manifest(monkeypatch, store)
    else:
        capture = _run_serving_manifest(monkeypatch, store, dataset_objects=pointer_only)
        assert "missing model files" in _manifest_event(capture)["reason"]

    assert store.objects[serving_manifest_key(prefix)] == previous

    store.fail_on = None
    _run_serving_manifest(monkeypatch, store)
    manifest = ServingManifest.model_validate_json(store.objects[serving_manifest_key(prefix)])
    for entry in manifest.models:
        assert store.objects[f"{entry.prefix}/open.ubj"] == f"booster-{entry.model_version}".encode()


def test_no_manifest_is_written_without_a_served_pointer(monkeypatch):
    prefix = settings.INBOX_RANKING_DATASET_S3_PREFIX
    folder = model_object_key(prefix, EMBEDDINGS_MODEL_NAME, "2026-08-19", "")
    store = _AppObjectStore()
    _run_serving_manifest(
        monkeypatch,
        store,
        dataset_objects={
            folder + METADATA_FILE: json.dumps(_serving_metadata(EMBEDDINGS_MODEL_NAME, "2026-08-19")).encode()
        },
    )
    assert store.objects == {}


def test_a_missing_pin_is_dropped_and_the_manifest_still_publishes(monkeypatch):
    prefix = settings.INBOX_RANKING_DATASET_S3_PREFIX
    client = _serving_dataset_s3(prefix, "2026-08-19")
    pin_version = "2026-08-01"
    pin_metadata = _serving_metadata(EMBEDDINGS_MODEL_NAME, pin_version, heads=("open",), **_FEATURE_FIELDS)
    # The metadata is there, but the booster is not, so a copy of this pin would fail the publish.
    client.objects[model_object_key(prefix, EMBEDDINGS_MODEL_NAME, pin_version, METADATA_FILE)] = json.dumps(
        pin_metadata
    ).encode()
    # A retired family's model is still in the bucket with every booster, but no set here can build its matrix.
    retired_key = model_key("tabular_xgb", pin_version)
    client.objects[model_object_key(prefix, "tabular_xgb", pin_version, METADATA_FILE)] = json.dumps(
        _serving_metadata("tabular_xgb", pin_version, heads=("open",), feature_set="tabular")
    ).encode()
    client.objects[model_object_key(prefix, "tabular_xgb", pin_version, "open.ubj")] = b"booster"
    missing_key = model_key(EMBEDDINGS_MODEL_NAME, pin_version)
    absent_key = model_key(EMBEDDINGS_MODEL_NAME, "2026-07-01")
    denied_key = model_key(EMBEDDINGS_MODEL_NAME, "2026-06-01")
    experiment_key = model_key(EXPERIMENT_MODEL_NAME, pin_version)
    client.objects[model_object_key(prefix, EXPERIMENT_MODEL_NAME, pin_version, METADATA_FILE)] = json.dumps(
        _serving_metadata(EXPERIMENT_MODEL_NAME, pin_version, heads=("open",), **_FEATURE_FIELDS)
    ).encode()
    client.objects[model_object_key(prefix, EXPERIMENT_MODEL_NAME, pin_version, "open.ubj")] = b"booster"
    pins = (missing_key, absent_key, denied_key, retired_key, experiment_key)
    monkeypatch.setattr(
        "products.signals.dags.inbox_ranking.training.dag.read_ranking_overrides",
        lambda now: RankingOverrides(pin=pins),
    )
    denied_client = _DeniedPrefixS3(
        client.objects, denied_prefix=model_object_key(prefix, EMBEDDINGS_MODEL_NAME, "2026-06-01", "")
    )
    store = _AppObjectStore()

    _run_serving_manifest(
        monkeypatch, store, dataset_client=denied_client, families=(_EMBEDDINGS_FAMILY, _EXPERIMENT_FAMILY)
    )

    manifest = ServingManifest.model_validate_json(store.objects[serving_manifest_key(prefix)])
    assert not set(pins) & {entry.key for entry in manifest.models}
    assert manifest.served.key == model_key(EMBEDDINGS_MODEL_NAME, "2026-08-15")
    _, dropped = _pinned_models(denied_client, "bucket", prefix, pins)
    assert dropped.keys() == set(pins)
    assert "missing model files" in dropped[missing_key]
    assert METADATA_FILE in dropped[absent_key]
    assert "AccessDenied" in dropped[denied_key]
    assert "this build can produce" in dropped[retired_key]
    assert "is an experiment family" in dropped[experiment_key]


def test_the_serving_prefix_layout_is_stable():
    # The scoring sweep resolves these keys, so a change here is a change to the serving contract.
    assert serving_manifest_key("inbox_ranking") == "inbox_ranking/serving/manifest.json"
    assert (
        serving_model_prefix("inbox_ranking", model_key(EMBEDDINGS_MODEL_NAME, "2026-08-19"))
        == "inbox_ranking/serving/models/report_embeddings_xgb@2026-08-19"
    )
    # The mirror's write grant covers only the serving prefix.
    assert (
        serving_engagement_key("inbox_ranking", "2026-08-19")
        == "inbox_ranking/serving/engagement/2026-08-19/engagement.parquet"
    )


def _served_event(report_id: str, at: str, **properties: Any) -> tuple[pd.Timestamp, dict[str, Any]]:
    timestamp = pd.Timestamp(at)
    assert isinstance(timestamp, pd.Timestamp)
    return (
        timestamp,
        {"report_id": report_id, "team_id": 2, "status": "scored", "roles": [SERVED_ROLE], **properties},
    )


def _served_events(*events: tuple[pd.Timestamp, dict[str, Any]]) -> pd.DataFrame:
    return pd.DataFrame(list(events), columns=["scored_at", "properties"])


V1, V2 = "2026-08-08", "2026-08-09"
_V1_EVENT = {"model_name": EMBEDDINGS_MODEL_NAME, "model_version": V1, "readable_heads": ["open"]}
_V2_EVENT = {"model_name": EMBEDDINGS_MODEL_NAME, "model_version": V2}
CANDIDATE_VERSION = "2026-08-10"
_CANDIDATE_EVENT = {
    "model_key": model_key(EMBEDDINGS_MODEL_NAME, CANDIDATE_VERSION),
    "model_name": EMBEDDINGS_MODEL_NAME,
    "model_version": CANDIDATE_VERSION,
    "roles": [RECENT_ROLE],
}
_NN_EVENT = {"model_name": NN_MODEL_NAME, "model_version": V1, "roles": [CROSS_FAMILY_ROLE]}
_SERVED_POOL = ["tie", "low", "legacy_low", "legacy_high", "challenger_only", "late"]


def _served_rows() -> pd.DataFrame:
    events = _served_events(
        # The promotion lands part of the way through D, so the day's cohort splits across V1 and V2.
        _served_event("tie", "2026-08-10T13:00:00Z", p_open=0.4, threshold_open=0.4, **_V1_EVENT),
        _served_event("tie", "2026-08-10T20:00:00Z", p_open=0.9, **_V2_EVENT),
        _served_event("low", "2026-08-10T13:00:00Z", p_open=0.1, threshold_open=0.4, **_V1_EVENT),
        # V2 predates thresholds, so its events carry no threshold and no readable heads.
        _served_event("legacy_low", "2026-08-10T21:00:00Z", p_open=0.2, **_V2_EVENT),
        _served_event("legacy_high", "2026-08-10T21:00:00Z", p_open=0.6, **_V2_EVENT),
        # The sweep scores the same report with the daily candidate too, under its own model key.
        _served_event("tie", "2026-08-10T14:00:00Z", p_open=0.7, **_CANDIDATE_EVENT),
        _served_event("tie", "2026-08-10T22:00:00Z", p_open=0.1, **_CANDIDATE_EVENT),
        _served_event("challenger_only", "2026-08-10T13:00:00Z", p_open=0.5, **_NN_EVENT),
        _served_event("challenger_only", "2026-08-10T14:00:00Z", p_open=0.5, status="skipped", **_V1_EVENT),
        # Born before D, so not a newborn of the pool.
        _served_event("older", "2026-08-10T13:00:00Z", p_open=0.5, **_V1_EVENT),
    )
    # "late" has no event inside D: its first score came after D ended, so it stays uncovered.
    pool = _state(_SERVED_POOL)
    return served_score_rows(events, pool, _labels(_SERVED_POOL), snapshot_date=D0)


def test_served_score_rows_keep_the_earliest_score_of_each_newborn_per_model_key():
    rows = _served_rows()
    served = rows[rows["model_role"] == SERVED_ROLE].set_index(["report_id", "model_version"])

    # The promotion lands part of the way through D, so "tie" holds one row per served version.
    assert sorted(served.index) == [
        ("legacy_high", V2),
        ("legacy_low", V2),
        ("low", V1),
        ("tie", V1),
        ("tie", V2),
    ]
    assert served.loc[("tie", V1), "score"] == 0.4
    assert served.loc[("tie", V1), "age_hours"] == 1.0
    assert served.loc[("tie", V2), "score"] == 0.9
    assert served["classification_threshold"].to_dict() == pytest.approx(
        {
            ("tie", V1): 0.4,
            ("low", V1): 0.4,
            ("tie", V2): np.nan,
            ("legacy_low", V2): np.nan,
            ("legacy_high", V2): np.nan,
        },
        nan_ok=True,
    )
    # An event without `readable_heads` is unknown, which the grader reads as readable.
    assert {key: None if pd.isna(value) else bool(value) for key, value in served["head_readable"].items()} == {
        ("tie", V1): True,
        ("low", V1): True,
        ("tie", V2): None,
        ("legacy_low", V2): None,
        ("legacy_high", V2): None,
    }
    # The other keys keep their own earliest score and take their role from the event.
    others = rows[rows["model_role"] != SERVED_ROLE]
    assert sorted(
        zip(others["report_id"], others["model_name"], others["model_version"], others["model_role"], others["score"])
    ) == [
        ("challenger_only", NN_MODEL_NAME, V1, CROSS_FAMILY_ROLE, 0.5),
        ("tie", EMBEDDINGS_MODEL_NAME, CANDIDATE_VERSION, RECENT_ROLE, 0.7),
    ]
    metadata = served_metadata(_state(_SERVED_POOL), rows)
    assert metadata["served_pool_coverage"] == dagster.MetadataValue.float(4 / 6)
    assert metadata["pool_coverage_by_model"].value == {
        f"{EMBEDDINGS_MODEL_NAME}@{V1}/{SERVED_ROLE}": 2 / 6,
        f"{EMBEDDINGS_MODEL_NAME}@{V2}/{SERVED_ROLE}": 3 / 6,
        f"{EMBEDDINGS_MODEL_NAME}@{CANDIDATE_VERSION}/{RECENT_ROLE}": 1 / 6,
        f"{NN_MODEL_NAME}@{V1}/{CROSS_FAMILY_ROLE}": 1 / 6,
    }


@pytest.mark.parametrize(
    "roles,expected",
    [
        ([SERVED_ROLE, RECENT_ROLE], SERVED_ROLE),
        ([RECENT_ROLE, CROSS_FAMILY_ROLE], RECENT_ROLE),
        ([], CANDIDATE_ROLE),
        (None, CANDIDATE_ROLE),
    ],
)
def test_a_scored_row_takes_one_role_from_the_event(roles, expected):
    assert event_model_role({"roles": roles}) == expected


def test_served_scores_grade_per_version_at_the_threshold_that_was_served(monkeypatch):
    graded_day = D0 + datetime.timedelta(days=HEADS_BY_NAME["open"].horizon_days)
    ids = _SERVED_POOL
    labels = _labels(ids, open_count=[1, 0, 0, 1, 0, 0])
    prefix = settings.INBOX_RANKING_DATASET_S3_PREFIX
    served_table = scores_table(_served_rows())
    buffer = io.BytesIO()
    pq.write_table(served_table, buffer)
    # No older served object: that is a skip, never a failure.
    storage = _ParquetS3(
        {
            partition_object_key(prefix, STATE_TABLE, graded_day.isoformat()): _parquet(_state(ids)),
            partition_object_key(prefix, LABELS_TABLE, graded_day.isoformat()): _parquet(labels),
            partition_object_key(prefix, SERVED_SCORES_TABLE, D0.isoformat()): buffer.getvalue(),
        }
    )
    monkeypatch.setattr(settings, "INBOX_RANKING_DATASET_S3_BUCKET", "test-bucket")
    monkeypatch.setattr("products.signals.dags.inbox_ranking.training.dag.s3_client", lambda: storage)
    client = _patch_capture(monkeypatch, cloud=True, debug=False)

    with dagster.build_asset_context(partition_key=graded_day.isoformat()) as context:
        inbox_ranking_unseen_graded(context)

    graded_by_key = {
        (call["properties"]["model_name"], call["properties"]["model_version"], call["properties"]["model_role"]): call[
            "properties"
        ]
        for call in client.calls
        if call["event"] == "inbox_ranking_unseen_head_graded" and call["properties"]["head"] == "open"
    }
    # Every model key the sweep scored is graded on the same scoring day, under the role it scored with.
    assert set(graded_by_key) == {
        (EMBEDDINGS_MODEL_NAME, V1, SERVED_ROLE),
        (EMBEDDINGS_MODEL_NAME, V2, SERVED_ROLE),
        (EMBEDDINGS_MODEL_NAME, CANDIDATE_VERSION, RECENT_ROLE),
        (NN_MODEL_NAME, V1, CROSS_FAMILY_ROLE),
    }
    graded = {version: row for (_, version, role), row in graded_by_key.items() if role == SERVED_ROLE}
    # The tie is a positive, at the threshold V1 saved at birth.
    assert {
        "rows": 2,
        "auc": 1.0,
        "classification_threshold": 0.4,
        "true_positives": 1,
        "true_negatives": 1,
        "false_positives": 0,
    }.items() <= graded[V1].items()
    # V2 saved no threshold: its classification fields are null, and AUC and calibration stay.
    assert graded[V2]["auc"] == 1.0
    assert graded[V2]["expected_calibration_error"] is not None
    assert (graded[V2]["classification_threshold"], graded[V2]["true_positives"]) == (None, None)
    # The tie holds a score from each served version, so each version keeps its own report event.
    tie_reports = [
        (call["properties"]["model_version"], call["properties"]["p_open"])
        for call in client.calls
        if call["event"] == "inbox_ranking_unseen_report_graded"
        and call["properties"]["report_id"] == "tie"
        and call["properties"]["model_role"] == SERVED_ROLE
    ]
    assert sorted(tie_reports) == [(V1, 0.4), (V2, 0.9)]


class TestServedEventsQuery(ClickhouseTestMixin, BaseTest):
    def _scored(self, report_id: str, at: datetime.datetime, **properties: Any) -> None:
        _create_event(
            team=self.team,
            event=REPORT_SCORED_EVENT,
            distinct_id="inbox_ranking_scoring",
            timestamp=at,
            properties={
                "environment": "US",
                "report_id": report_id,
                "status": "scored",
                "roles": [SERVED_ROLE],
                "p_open": 0.5,
                **properties,
            },
        )

    def test_reads_only_this_deployments_scores_of_the_pool_inside_the_day(self) -> None:
        start = datetime.datetime(2026, 8, 10, tzinfo=datetime.UTC)
        end = start + datetime.timedelta(days=1)
        self._scored("in_day", start + datetime.timedelta(hours=3), threshold_open=0.4)
        self._scored("late", end + datetime.timedelta(hours=1))
        self._scored("other_region", start + datetime.timedelta(hours=3), environment="EU")
        self._scored("skipped", start + datetime.timedelta(hours=3), status="skipped")
        self._scored("not_in_pool", start + datetime.timedelta(hours=3))

        events = served_events(
            self.team,
            ["in_day", "late", "other_region", "skipped"],
            window_start=start,
            window_end=end,
            environment="US",
        )

        assert [properties["report_id"] for properties in events["properties"]] == ["in_day"]
        (properties,) = events["properties"]
        assert (properties["roles"], properties["threshold_open"]) == ([SERVED_ROLE], 0.4)
