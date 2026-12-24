import json
import hashlib
from datetime import timedelta

import time_machine
from posthog.test.base import BaseTest
from unittest.mock import patch

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone as django_timezone

from parameterized import parameterized

from posthog.models.scoping import unscoped
from posthog.models.team import Team
from posthog.storage.object_storage import ObjectStorageError

from products.autoresearch.backend.inference.sandbox import SandboxInferenceError
from products.autoresearch.backend.models import (
    AutoresearchIteration,
    AutoresearchModel,
    AutoresearchPipeline,
    AutoresearchRun,
    AutoresearchTrainingRun,
)
from products.autoresearch.backend.query import QueryCost
from products.autoresearch.backend.testing import TeamScopedTestMixin
from products.autoresearch.backend.training.artifacts import ArtifactBundle, InvalidArtifactContent, PartialBundle
from products.autoresearch.backend.training.promotion import (
    SCORABILITY_TIME_BUDGET_S,
    PromotionError,
    complete_training_run,
)
from products.autoresearch.backend.training.schedule import research_schedule, schedule_runs_for
from products.autoresearch.backend.training.shadow_set import shadow_set
from products.autoresearch.backend.training.stub import run_stub_training
from products.notebooks.backend.facade import api as notebooks_facade

ANCHORED_FEATURE_SQL = "SELECT a.person_id AS distinct_id, count() AS c FROM {anchors} a GROUP BY a.person_id"
_DEFAULT_PARAMS = object()
LITERAL_FEATURE_SQL = (
    "SELECT a.person_id AS distinct_id, count() AS c, 'plan upgraded' AS marker FROM {anchors} a GROUP BY a.person_id"
)


class TestCompleteTrainingRun(TeamScopedTestMixin, BaseTest):
    def setUp(self):
        super().setUp()
        self.pipeline = AutoresearchPipeline.objects.create(
            team=self.team,
            created_by=self.user,
            name="Test",
            target_event="$pageview",
            horizon_days=7,
            iteration_budget=10,
            iteration_budget_remaining=10,
        )

    def _run(self, kickoff_reason: str | None = None) -> AutoresearchTrainingRun:
        return AutoresearchTrainingRun.objects.create(
            pipeline=self.pipeline,
            status=AutoresearchTrainingRun.Status.RUNNING,
            kickoff_reason=kickoff_reason,
            iteration_budget=10,
            started_at=django_timezone.now(),
        )

    def _iteration(
        self,
        run: AutoresearchTrainingRun,
        *,
        number: int,
        status: str = AutoresearchIteration.Status.KEPT,
        holdout: float | None = 0.8,
        feature_sql: str = ANCHORED_FEATURE_SQL,
        feature_transforms: list[dict[str, str]] | None = None,
        model_class: str = "sklearn.linear_model.LogisticRegression",
        model_params: object = _DEFAULT_PARAMS,
        baseline_of: AutoresearchModel | None = None,
    ) -> AutoresearchIteration:
        recipe_snapshot: dict[str, object] = {"feature_sql": feature_sql} if feature_sql else {}
        if feature_transforms:
            recipe_snapshot["feature_transforms"] = feature_transforms
        return AutoresearchIteration.objects.create(
            pipeline=self.pipeline,
            training_run=run,
            iteration_number=number,
            recipe_hash=f"hash{number}",
            recipe_snapshot=recipe_snapshot,
            model_spec={
                "model_class": model_class,
                "model_params": {} if model_params is _DEFAULT_PARAMS else model_params,
            },
            holdout_score=holdout,
            status=status,
            agent_description=f"iteration {number}",
            baseline_of_model=baseline_of,
        )

    def _champion(self) -> AutoresearchModel:
        return AutoresearchModel.objects.get(pipeline=self.pipeline, role=AutoresearchModel.Role.CHAMPION)

    @parameterized.expand(
        [
            # A null-score kept iteration must not outrank a scored one (Postgres puts
            # NULLs first on a bare DESC).
            ("kept_null_vs_scored", [("kept", None), ("kept", 0.6)], 0.6),
            # A discarded iteration never wins, however it scored.
            ("discarded_never_outranks_kept", [("discarded", 0.9), ("kept", 0.4)], 0.4),
        ]
    )
    def test_champion_selection_ranks_kept_scored_iterations(self, _name, iterations, expected_score):
        run = self._run()
        for number, (status, holdout) in enumerate(iterations):
            self._iteration(run, number=number, status=status, holdout=holdout)

        result = complete_training_run(run)

        assert result["best_holdout_score"] == expected_score
        assert self._champion().holdout_score == expected_score

    def test_completion_without_a_kept_scored_iteration_is_refused(self):
        # A run whose iterations all crashed or went unscored is a failed experiment, not a
        # champion at score 0.
        run = self._run()
        self._iteration(run, number=0, status=AutoresearchIteration.Status.CRASHED, holdout=None)
        self._iteration(run, number=1, status=AutoresearchIteration.Status.DISCARDED, holdout=0.9)

        with self.assertRaises(PromotionError):
            complete_training_run(run)
        assert not AutoresearchModel.objects.filter(pipeline=self.pipeline).exists()

    def test_nomination_cannot_beat_the_server_ranking(self):
        run = self._run()
        self._iteration(run, number=0, holdout=0.9)
        nominated = self._iteration(run, number=1, holdout=0.7)

        result = complete_training_run(run, best_iteration_id=nominated.id)

        # The nomination comes from the sandbox agent, so a lower-scoring pick never wins.
        assert result["best_holdout_score"] == 0.9

    @parameterized.expand(
        [
            ("discarded", AutoresearchIteration.Status.DISCARDED, 0.95),
            ("null_score", AutoresearchIteration.Status.KEPT, None),
        ]
    )
    def test_ineligible_nomination_falls_back_to_server_selection(self, _name, status, holdout):
        run = self._run()
        self._iteration(run, number=0, holdout=0.8)
        ineligible = self._iteration(run, number=1, status=status, holdout=holdout)

        result = complete_training_run(run, best_iteration_id=ineligible.id)

        # The nomination is ignored; the best scored kept iteration wins instead.
        assert result["best_holdout_score"] == 0.8
        assert self._champion().holdout_score == 0.8

    def test_nomination_breaks_a_tie_at_the_top_score(self):
        # Two iterations tie, so ranking alone cannot say which one the uploaded bundle came
        # from. The agent's nomination decides, and it still cannot lift a lower score.
        run = self._run()
        tied = self._iteration(run, number=0, holdout=0.8, model_class="xgboost.XGBClassifier")
        self._iteration(run, number=1, holdout=0.8)

        # Ranking alone takes the later iteration, so a nomination for the earlier one only
        # wins if the tie-break honors it.
        result = complete_training_run(run, best_iteration_id=tied.id)

        assert result["best_holdout_score"] == 0.8
        assert self._champion().model_recipe["model_class"] == "xgboost.XGBClassifier"

    def test_unknown_nominated_iteration_raises(self):
        run = self._run()
        self._iteration(run, number=0, holdout=0.8)
        foreign = self._iteration(self._run(), number=0, holdout=0.9)

        with self.assertRaises(PromotionError):
            complete_training_run(run, best_iteration_id=foreign.id)

    @parameterized.expand(
        [
            # The run stays RUNNING so completion can be retried once storage recovers.
            # Swallowing the error would pin the model to the legacy recipe path forever.
            ("storage_unavailable", RuntimeError("storage unavailable"), RuntimeError),
            # A bundle the storage layer refuses is agent input, so it fails the run instead
            # of reaching the caller as an internal error it would retry.
            ("unusable_bundle", InvalidArtifactContent("train.py is not valid UTF-8 text."), PromotionError),
            # An upload that wrote some of the three files is not "no bundle". Falling back to
            # the recipe path would serve an implementation the agent never authored.
            ("partial_bundle", PartialBundle("Bundle is missing required files: predict.py"), PromotionError),
        ]
    )
    def test_unreadable_bundle_aborts_completion(self, _name, raised, expected):
        run = self._run()
        self._iteration(run, number=0, holdout=0.8)

        with patch("products.autoresearch.backend.training.artifacts.read_bundle", side_effect=raised):
            with self.assertRaises(expected):
                complete_training_run(run)

        run.refresh_from_db()
        assert run.status == AutoresearchTrainingRun.Status.RUNNING
        assert not AutoresearchModel.objects.filter(pipeline=self.pipeline).exists()

    @parameterized.expand(
        [
            ("no_feature_sql", {"feature_sql": ""}),
            # Recording accepts any model_class, because a bundle runs its own code. The
            # in-process scorer resolves the class through importlib and refuses anything
            # off the allowlist, so this champion could never score.
            ("bundle_only_model_class", {"model_class": "my_package.MyClassifier"}),
            # The in-process scorer fits on the raw columns, so a recipe whose holdout score
            # was measured on transformed features would serve a different model.
            ("feature_transforms", {"feature_transforms": [{"column": "c", "transform": "log1p"}]}),
            ("string_model_params", {"model_params": "bad"}),
            ("trailing_limit", {"feature_sql": ANCHORED_FEATURE_SQL + " LIMIT 10"}),
            # sklearn refuses an unknown keyword only in the constructor, which inference would hit on
            # every cadence.
            ("unknown_model_param", {"model_params": {"unexpected": 1}}),
        ]
    )
    def test_recipe_the_legacy_scorer_cannot_run_is_refused(self, _name, iteration_kwargs):
        run = self._run()
        self._iteration(run, number=0, holdout=0.8, **iteration_kwargs)

        with self.assertRaises(PromotionError):
            complete_training_run(run)

        run.refresh_from_db()
        assert run.status == AutoresearchTrainingRun.Status.RUNNING
        assert not AutoresearchModel.objects.filter(pipeline=self.pipeline).exists()

    def test_overridden_nomination_drops_its_explanation(self):
        run = self._run()
        self._iteration(run, number=0, holdout=0.9)
        weaker = self._iteration(run, number=1, holdout=0.7)

        complete_training_run(run, best_iteration_id=weaker.id, model_explanation={"top_features": ["c"]})

        champion = self._champion()
        assert champion.source_training_run_id == run.id
        assert champion.model_explanation == {}

    def test_null_model_params_promote_with_constructor_defaults(self):
        run = self._run()
        self._iteration(run, number=0, holdout=0.8, model_params=None)

        result = complete_training_run(run)

        assert result["promoted"] is True
        assert self._champion().model_recipe["model_params"] == {}

    def test_bundle_matching_the_selected_iteration_completes(self):
        run = self._run()
        self._iteration(run, number=0, holdout=0.8)

        # Reindented on the way into the file, which is a formatting difference, not a
        # different model.
        reformatted = ANCHORED_FEATURE_SQL.replace(" FROM ", "\n  FROM ") + "\n"
        bundle = ArtifactBundle(train_py="pass", predict_py="pass", features_sql=reformatted)

        def read_under_the_run_lock(prefix: str) -> ArtifactBundle:
            # The artifact endpoints write under the run row lock, so a bundle read before it
            # can be replaced before the champion points at it.
            assert any("FOR UPDATE" in q["sql"] for q in queries.captured_queries)
            return bundle

        with (
            CaptureQueriesContext(connection) as queries,
            patch("products.autoresearch.backend.training.artifacts.read_bundle", side_effect=read_under_the_run_lock),
        ):
            result = complete_training_run(run)

        assert result["promoted"] is True
        assert self._champion().artifact_prefix != ""

    @parameterized.expand(
        [
            # The bundle is written once per run, so a losing iteration can overwrite it.
            ("different_query", ANCHORED_FEATURE_SQL.replace("count()", "count(DISTINCT a.person_id)")),
            # Whitespace inside a literal is content, not formatting: this one matches a
            # different event.
            ("whitespace_inside_a_literal", LITERAL_FEATURE_SQL.replace("plan upgraded", "plan  upgraded")),
        ]
    )
    def test_bundle_that_is_not_the_selected_query_is_refused(self, _name, uploaded_sql):
        # Promoting it would advertise the winner's recipe and score against code that never
        # produced them.
        run = self._run()
        self._iteration(run, number=0, holdout=0.9, feature_sql=LITERAL_FEATURE_SQL)

        bundle = ArtifactBundle(train_py="pass", predict_py="pass", features_sql=uploaded_sql)
        with patch("products.autoresearch.backend.training.artifacts.read_bundle", return_value=bundle):
            with self.assertRaises(PromotionError):
                complete_training_run(run)

        assert not AutoresearchModel.objects.filter(pipeline=self.pipeline).exists()

    def test_a_candidate_exactly_on_the_promotion_margin_is_promoted(self):
        # The margin is documented as inclusive, and 0.1 + 0.005 is above 0.105 in binary
        # floating point.
        first = self._run()
        self._iteration(first, number=0, holdout=0.1)
        complete_training_run(first)

        second = self._run()
        self._iteration(second, number=0, holdout=0.105)
        result = complete_training_run(second)

        assert result["promoted"] is True
        assert self._champion().holdout_score == 0.105

    @parameterized.expand(
        [
            # The stored 0.9 is a stale bar no candidate reaches on fresh data.
            ("candidate_beats_the_baseline", 0.9, 0.8, 0.806, "beat_champion", 0.806),
            ("candidate_within_the_margin", 0.9, 0.8, 0.804, "refreshed", 0.8),
            # The candidate clears the stored 0.7, but not the champion's own recipe on the same data.
            ("candidate_below_the_baseline", 0.7, 0.8, 0.76, "refreshed", 0.8),
        ]
    )
    def test_a_baseline_refit_of_the_champion_is_the_bar(
        self, _name, stored, baseline_score, candidate_score, reason, champion_score
    ):
        first = self._run()
        self._iteration(first, number=0, holdout=stored)
        complete_training_run(first)
        previous = self._champion()

        second = self._run()
        self._iteration(second, number=0, holdout=baseline_score, baseline_of=previous)
        self._iteration(second, number=1, holdout=candidate_score)
        result = complete_training_run(second)

        assert result["promoted"] is True
        champion = self._champion()
        assert champion.pk != previous.pk
        assert champion.holdout_score == champion_score
        assert champion.metrics["promotion_reason"] == reason
        assert champion.metrics["baseline_holdout_auc"] == baseline_score
        second.refresh_from_db()
        assert second.summary["champion_promoted"] is (reason == "beat_champion")
        assert second.summary["champion_refreshed"] is (reason == "refreshed")
        # A refresh found no better model, so explore ends as it does for a run that promotes nothing.
        schedule = research_schedule(
            research_interval_days=7,
            pipeline_created_at=self.pipeline.created_at,
            runs=schedule_runs_for([self.pipeline.pk], self.team.id)[self.pipeline.pk],
        )
        assert schedule.phase == ("explore" if reason == "beat_champion" else "maintain")

    def test_a_trained_candidate_below_the_stub_score_replaces_a_stub_champion(self):
        run_stub_training(pipeline=self.pipeline)
        run = self._run()
        self._iteration(run, number=0, holdout=0.6)

        result = complete_training_run(run)

        assert result["promoted"] is True
        assert self._champion().holdout_score == 0.6

    @parameterized.expand(
        [
            ("two_repeatable_failures", [("2026-09-02", "limit_exceeded"), ("2026-09-03", "query_failed")], True),
            ("a_single_failure", [("2026-09-03", "limit_exceeded")], False),
            (
                "a_success_in_between",
                [("2026-09-01", "limit_exceeded"), ("2026-09-02", None), ("2026-09-03", "limit_exceeded")],
                False,
            ),
            ("transport_failures", [("2026-09-02", "other"), ("2026-09-03", "other")], False),
            # An activity retry adds a second failed run for the same prediction date.
            ("one_day_retried", [("2026-09-03", "limit_exceeded"), ("2026-09-03", "limit_exceeded")], False),
        ]
    )
    def test_a_champion_that_cannot_score_is_replaced_below_the_margin(self, _name, scheduled_runs, replaced):
        first = self._run()
        self._iteration(first, number=0, holdout=0.8)
        complete_training_run(first)
        champion = self._champion()
        for prediction_date, failure_kind in scheduled_runs:
            AutoresearchRun.objects.create(
                pipeline=self.pipeline,
                model=champion,
                run_type=AutoresearchRun.RunType.INFERENCE,
                scheduled=True,
                status=AutoresearchRun.Status.COMPLETED if failure_kind is None else AutoresearchRun.Status.FAILED,
                metrics={
                    "prediction_date": prediction_date,
                    **({"failure_kind": failure_kind} if failure_kind else {}),
                },
            )

        second = self._run()
        self._iteration(second, number=0, holdout=0.7)
        result = complete_training_run(second)

        assert result["promoted"] is replaced
        assert self._champion().holdout_score == (0.7 if replaced else 0.8)
        if replaced:
            assert self._champion().metrics["promotion_reason"] == "replaced_unscorable"
            champion.refresh_from_db()
            assert champion.role == AutoresearchModel.Role.ARCHIVED
            assert champion.metrics["archived_reason"] == "unscorable"

    @parameterized.expand([("part_day_anchors", None, True), ("utc_day_anchors", "utc_day", False)])
    def test_a_champion_trained_on_part_day_anchors_is_replaced_below_the_margin(self, _name, alignment, replaced):
        first = self._run()
        self._iteration(first, number=0, holdout=0.95)
        complete_training_run(first)
        champion = self._champion()
        metrics = {key: value for key, value in champion.metrics.items() if key != "anchor_alignment"}
        champion.metrics = {**metrics, **({"anchor_alignment": alignment} if alignment else {})}
        champion.save(update_fields=["metrics"])

        second = self._run()
        self._iteration(second, number=0, holdout=0.89)
        result = complete_training_run(second)

        assert result["promoted"] is replaced
        assert self._champion().holdout_score == (0.89 if replaced else 0.95)
        assert self._champion().metrics["anchor_alignment"] == "utc_day"
        if replaced:
            assert self._champion().metrics["promotion_reason"] == "replaced_anchor_change"

    @parameterized.expand(
        [
            # SQL without {anchors} reads the outcome window whatever the iteration recorded.
            ("no_anchors", "SELECT person_id AS distinct_id, count() AS c FROM events GROUP BY person_id"),
            # Recording accepts a trailing LIMIT, but the fit appends its own and refuses the query,
            # which would leave the champion without a model.
            ("trailing_limit", ANCHORED_FEATURE_SQL + " LIMIT 10"),
        ]
    )
    def test_bundle_sql_the_fit_cannot_run_blocks_promotion(self, _name, features_sql):
        # The uploaded features.sql is what fitting runs.
        run = self._run()
        self._iteration(run, number=0, holdout=0.8, feature_sql=features_sql)

        bundle = ArtifactBundle(train_py="pass", predict_py="pass", features_sql=features_sql)
        with patch("products.autoresearch.backend.training.artifacts.read_bundle", return_value=bundle):
            with self.assertRaises(PromotionError):
                complete_training_run(run)

        assert not AutoresearchModel.objects.filter(pipeline=self.pipeline).exists()

    @parameterized.expand([("own_team", "own", True), ("other_team", "other", False), ("missing", "none", False)])
    def test_report_notebook_is_linked_only_when_it_exists_in_the_run_team(self, _name, owner, linked):
        if owner == "none":
            short_id = "doesnotexist"
        else:
            team_id = self.team.pk if owner == "own" else Team.objects.create(organization=self.organization).pk
            short_id = notebooks_facade.create_notebook(team_id, title="Report", content=None).short_id
        run = self._run()
        self._iteration(run, number=0, holdout=0.8)

        result = complete_training_run(run, report_notebook_short_id=short_id)

        assert result["promoted"] is True
        run.refresh_from_db()
        assert run.status == AutoresearchTrainingRun.Status.COMPLETED
        assert run.summary["report_notebook_short_id"] == (short_id if linked else "")

    def test_completion_runs_without_an_ambient_team_scope(self):
        # The TaskRun safety net finalizes a run from a worker thread, where no request has
        # set a scope. Every read in promotion goes through a fail-closed manager.
        run = self._run()
        self._iteration(run, number=0, holdout=0.8)

        with unscoped():
            result = complete_training_run(run)

        assert result["promoted"] is True

    def test_challenger_below_the_margin_leaves_the_incumbent_serving(self):
        first = self._run()
        self._iteration(first, number=0, holdout=0.8, model_class="xgboost.XGBClassifier")
        complete_training_run(first)

        second = self._run()
        self._iteration(second, number=0, holdout=0.801)
        bundle = ArtifactBundle(train_py="pass", predict_py="pass", features_sql=ANCHORED_FEATURE_SQL)
        with patch("products.autoresearch.backend.training.artifacts.read_bundle", return_value=bundle):
            with patch("products.autoresearch.backend.training.promotion.fit_champion_model") as fit:
                with self.captureOnCommitCallbacks(execute=True):
                    result = complete_training_run(second)

        assert result["promoted"] is False
        assert result["role"] == AutoresearchModel.Role.CHALLENGER
        assert self._champion().holdout_score == 0.8
        # The bundle-backed challenger enters the shadow set, so it needs a model.pkl to score.
        assert fit.call_args.kwargs["model_id"] == result["model_id"]
        assert result["model_id"] in {str(m.pk) for m in shadow_set(self.pipeline)}
        second.refresh_from_db()
        # The next run reads this summary as the champion it has to beat.
        assert second.summary["champion_model_class"] == "xgboost.XGBClassifier"

    def test_champion_fit_labels_at_the_run_anchor_the_agent_scored(self):
        run = self._run()
        self._iteration(run, number=0, holdout=0.8)

        bundle = ArtifactBundle(train_py="pass", predict_py="pass", features_sql=ANCHORED_FEATURE_SQL)
        cost = QueryCost(elapsed_s=12.5, rows_read=1000)
        with (
            patch("products.autoresearch.backend.training.artifacts.read_bundle", return_value=bundle),
            patch("products.autoresearch.backend.training.promotion.fit_champion_model") as fit,
            patch("products.autoresearch.backend.training.promotion.check_scorability", return_value=cost),
            self.captureOnCommitCallbacks(execute=True),
        ):
            complete_training_run(run)

        assert run.started_at is not None
        assert fit.call_args.kwargs["anchor_ts"] == int(run.started_at.timestamp())
        metrics = self._champion().metrics
        assert (
            metrics["scorability_elapsed_s"],
            metrics["scorability_rows_read"],
        ) == (12.5, 1000)

    @parameterized.expand(
        [
            # write_model raises this, and it is not a SandboxInferenceError.
            ("fit_fails", ObjectStorageError("object storage unavailable"), None, "fit failed"),
            ("check_fails", None, SandboxInferenceError("Feature query failed: timeout"), "failed against"),
            (
                "check_over_budget",
                None,
                QueryCost(elapsed_s=SCORABILITY_TIME_BUDGET_S + 1, rows_read=1),
                "budget",
            ),
        ]
    )
    def test_an_unscorable_champion_rolls_back_to_the_previous_one(self, _name, fit_error, check_result, reason):
        first = self._run()
        self._iteration(first, number=0, holdout=0.7)
        complete_training_run(first)
        previous = self._champion()

        second = self._run()
        self._iteration(second, number=0, holdout=0.9)
        bundle = ArtifactBundle(train_py="pass", predict_py="pass", features_sql=ANCHORED_FEATURE_SQL)
        check = {"side_effect": check_result} if isinstance(check_result, Exception) else {"return_value": check_result}
        with (
            patch("products.autoresearch.backend.training.artifacts.read_bundle", return_value=bundle),
            patch("products.autoresearch.backend.training.promotion.fit_champion_model", side_effect=fit_error),
            patch("products.autoresearch.backend.training.promotion.check_scorability", **check),
            self.captureOnCommitCallbacks(execute=True),
        ):
            result = complete_training_run(second)

        # The run is already committed, so the rollback must not reach the caller as a failed completion.
        assert result["promoted"] is True
        second.refresh_from_db()
        assert second.status == AutoresearchTrainingRun.Status.COMPLETED
        assert second.summary["champion_promoted"] is False
        assert self._champion().pk == previous.pk
        candidate = AutoresearchModel.objects.for_team(self.team.id).get(pk=result["model_id"])
        assert candidate.role == AutoresearchModel.Role.CHALLENGER
        assert reason in candidate.metrics["not_promoted_reason"]
        # A shadow set member is scored every cadence, so a candidate that cannot score must stay out.
        assert result["model_id"] not in {str(m.pk) for m in shadow_set(self.pipeline)}

        third = self._run()
        self._iteration(third, number=0, holdout=0.6)
        complete_training_run(third)
        third.refresh_from_db()
        # A promotion that rolled back is no gain, so every completed run counts.
        assert third.summary["research_evidence"]["research_runs_since_gain"] == 3

    def test_a_refreshed_champion_that_cannot_score_rolls_back(self):
        first = self._run()
        self._iteration(first, number=0, holdout=0.9)
        complete_training_run(first)
        previous = self._champion()

        second = self._run()
        self._iteration(second, number=0, holdout=0.8, baseline_of=previous)
        bundle = ArtifactBundle(train_py="pass", predict_py="pass", features_sql=ANCHORED_FEATURE_SQL)
        with (
            patch("products.autoresearch.backend.training.artifacts.read_bundle", return_value=bundle),
            patch("products.autoresearch.backend.training.promotion.fit_champion_model"),
            patch(
                "products.autoresearch.backend.training.promotion.check_scorability",
                side_effect=SandboxInferenceError("Feature query failed"),
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            result = complete_training_run(second)

        assert self._champion().pk == previous.pk
        candidate = AutoresearchModel.objects.for_team(self.team.id).get(pk=result["model_id"])
        assert candidate.role == AutoresearchModel.Role.CHALLENGER
        assert "failed against" in candidate.metrics["not_promoted_reason"]
        second.refresh_from_db()
        assert (second.summary["champion_promoted"], second.summary["champion_refreshed"]) == (False, False)

    def test_an_unscorable_first_champion_returns_the_pipeline_to_bootstrapping(self):
        self.pipeline.status = AutoresearchPipeline.Status.BOOTSTRAPPING
        self.pipeline.save(update_fields=["status"])
        run = self._run()
        self._iteration(run, number=0, holdout=0.8)
        bundle = ArtifactBundle(train_py="pass", predict_py="pass", features_sql=ANCHORED_FEATURE_SQL)
        with (
            patch("products.autoresearch.backend.training.artifacts.read_bundle", return_value=bundle),
            patch("products.autoresearch.backend.training.promotion.fit_champion_model"),
            patch(
                "products.autoresearch.backend.training.promotion.check_scorability",
                side_effect=SandboxInferenceError("Feature query failed"),
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            complete_training_run(run)

        # A live pipeline with no champion would fail every daily sweep.
        self.pipeline.refresh_from_db()
        assert self.pipeline.status == AutoresearchPipeline.Status.BOOTSTRAPPING
        assert not AutoresearchModel.objects.filter(
            pipeline=self.pipeline, role=AutoresearchModel.Role.CHAMPION
        ).exists()

    def test_model_recipe_hash_identifies_the_stored_recipe(self):
        run = self._run()
        iteration = self._iteration(run, number=0, holdout=0.8)

        complete_training_run(run)

        champion = self._champion()
        expected = hashlib.sha256(
            json.dumps(champion.model_recipe, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()
        assert champion.recipe_hash == expected
        # The iteration's hash is an agent-supplied string over different content, so copying
        # it would leave the model row's provenance pointing at a recipe it does not hold.
        assert champion.recipe_hash != iteration.recipe_hash

    def test_second_completion_is_a_noop(self):
        run = self._run()
        self._iteration(run, number=0, holdout=0.8)
        first = complete_training_run(run)

        # The stale instance simulates the TaskRun signal racing the complete action:
        # its out-of-transaction status guard saw RUNNING before the first call committed.
        # The no-op answer must not depend on object storage, which the retry never needs.
        with patch(
            "products.autoresearch.backend.training.artifacts.read_bundle",
            side_effect=RuntimeError("storage unavailable"),
        ):
            second = complete_training_run(run)

        assert first["model_id"] is not None
        assert second["model_id"] is None
        assert second["promoted"] is False
        assert AutoresearchModel.objects.filter(pipeline=self.pipeline).count() == 1

    def _evidence(self, run: AutoresearchTrainingRun) -> dict[str, object]:
        run.refresh_from_db()
        return run.summary["research_evidence"]

    def test_research_evidence_counts_runs_since_the_last_gain_and_failures_before_the_run(self):
        first = self._run()
        self._iteration(first, number=0, holdout=0.8)
        complete_training_run(first)
        # A cold start replaces no champion, so it is not a gain.
        assert self._evidence(first)["research_runs_since_gain"] == 1

        gain = self._run()
        self._iteration(gain, number=0, holdout=0.8, baseline_of=self._champion())
        self._iteration(gain, number=1, holdout=0.9)
        complete_training_run(gain)
        assert self._evidence(gain)["research_runs_since_gain"] == 0

        refresh = self._run()
        self._iteration(refresh, number=0, holdout=0.85, baseline_of=self._champion())
        self._iteration(refresh, number=1, holdout=0.852)
        complete_training_run(refresh)
        assert self._champion().metrics["promotion_reason"] == "refreshed"
        assert self._evidence(refresh)["research_runs_since_gain"] == 1

        for kickoff_reason in (None, AutoresearchTrainingRun.KickoffReason.RESCUE, None):
            AutoresearchTrainingRun.objects.create(
                pipeline=self.pipeline,
                status=AutoresearchTrainingRun.Status.FAILED,
                kickoff_reason=kickoff_reason,
                iteration_budget=10,
            )
        kept_champion = self._run()
        self._iteration(kept_champion, number=0, holdout=0.5)
        result = complete_training_run(kept_champion)

        assert result["promoted"] is False
        evidence = self._evidence(kept_champion)
        assert evidence["research_runs_since_gain"] == 2
        # The failed rescue run neither counts nor breaks the streak.
        assert evidence["consecutive_failed_runs"] == 2

    @parameterized.expand(
        [
            # Day offsets from today. The pipeline's horizon is 7 days.
            ("nothing_scored_yet", [], [], 0, 7),
            ("scored_not_validated", [-2, -4], [], 0, 3),
            ("validated", [-12, -11], [-12, -11], 2, None),
        ]
    )
    def test_research_evidence_dates_the_champions_first_outcome(
        self, _name, scored_offsets, validated_offsets, expected_validated, expected_due_offset
    ):
        with time_machine.travel(django_timezone.now(), tick=False):
            first = self._run()
            self._iteration(first, number=0, holdout=0.8)
            complete_training_run(first)
            champion = self._champion()
            today = django_timezone.now().date()
            for offset in scored_offsets:
                AutoresearchRun.objects.create(
                    pipeline=self.pipeline,
                    model=champion,
                    run_type=AutoresearchRun.RunType.INFERENCE,
                    status=AutoresearchRun.Status.COMPLETED,
                    rows_scored=100,
                    metrics={"prediction_date": (today + timedelta(days=offset)).isoformat(), "horizon_days": 7},
                )
            for offset in validated_offsets:
                AutoresearchRun.objects.create(
                    pipeline=self.pipeline,
                    run_type=AutoresearchRun.RunType.VALIDATION,
                    status=AutoresearchRun.Status.COMPLETED,
                    metrics={
                        "prediction_date": (today + timedelta(days=offset)).isoformat(),
                        "horizon_days": 7,
                        "per_model": {str(champion.pk): {"n_scored": 100, "realized_auc": 0.7}},
                    },
                )

            second = self._run()
            self._iteration(second, number=0, holdout=0.5)
            complete_training_run(second)

            evidence = self._evidence(second)
            assert evidence["champion_validated_dates"] == expected_validated
            assert evidence["first_outcome_due"] == (
                (today + timedelta(days=expected_due_offset)).isoformat() if expected_due_offset is not None else None
            )

    def test_a_failed_evidence_read_never_fails_completion(self):
        def failing_read(*args, **kwargs):
            # A real database error, which aborts the enclosing transaction unless a savepoint holds it.
            with connection.cursor() as cursor:
                cursor.execute("SELECT 1 / 0")

        run = self._run()
        self._iteration(run, number=0, holdout=0.8)
        with patch(
            "products.autoresearch.backend.training.evidence.schedule_runs_for",
            side_effect=failing_read,
        ):
            result = complete_training_run(run)

        assert result["promoted"] is True
        run.refresh_from_db()
        assert run.status == AutoresearchTrainingRun.Status.COMPLETED
        assert "research_evidence" not in run.summary
        assert self._champion().holdout_score == 0.8

    @parameterized.expand(
        [
            (
                "refresh_only_after_three_runs_without_a_gain",
                "scheduled",
                2,
                None,
                "refresh_only",
                "refresh",
                "agent",
                True,
            ),
            ("refresh_only_after_one_run_changes_nothing", "scheduled", 0, None, "refresh_only", "search", None, False),
            ("needs_attention_stops_research", "explore", 0, None, "needs_attention", "needs_attention", "agent", True),
            ("a_manual_run_is_advice_only", "manual", 0, None, "needs_attention", "search", None, False),
            ("a_persons_mode_wins", "scheduled", 0, "refresh", "continue", "refresh", "person", False),
        ]
    )
    def test_completion_applies_a_supported_verdict_to_the_research_mode(
        self,
        _name,
        kickoff_reason,
        prior_runs,
        person_mode,
        verdict,
        expected_mode,
        expected_source,
        expected_applied,
    ):
        for _ in range(prior_runs):
            prior = self._run(AutoresearchTrainingRun.KickoffReason.SCHEDULED)
            self._iteration(prior, number=0, holdout=0.8)
            complete_training_run(prior)
        if person_mode is not None:
            self.pipeline.research_mode = person_mode
            self.pipeline.research_mode_source = AutoresearchPipeline.ResearchModeSource.PERSON
            self.pipeline.save()
        run = self._run(kickoff_reason)
        self._iteration(run, number=0, holdout=0.5 if prior_runs else 0.8)

        complete_training_run(run, verdict=verdict, verdict_reason="The target event stopped arriving.")

        run.refresh_from_db()
        self.pipeline.refresh_from_db()
        assert run.summary["verdict_applied"] is expected_applied
        assert (self.pipeline.research_mode, self.pipeline.research_mode_source) == (expected_mode, expected_source)
        if expected_source == "agent":
            assert self.pipeline.research_mode_reason == "The target event stopped arriving."
            assert self.pipeline.research_mode_changed_at is not None

    def test_a_failed_verdict_application_never_fails_completion(self):
        def failing_apply(*args, **kwargs):
            with connection.cursor() as cursor:
                cursor.execute("SELECT 1 / 0")

        run = self._run(AutoresearchTrainingRun.KickoffReason.EXPLORE)
        self._iteration(run, number=0, holdout=0.8)
        with patch(
            "products.autoresearch.backend.training.promotion.research_mode.apply_verdict", side_effect=failing_apply
        ):
            result = complete_training_run(run, verdict="needs_attention")

        assert result["promoted"] is True
        run.refresh_from_db()
        assert run.status == AutoresearchTrainingRun.Status.COMPLETED
        assert "verdict_applied" not in run.summary
        assert "research_evidence" in run.summary
