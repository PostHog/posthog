from typing import Any

from unittest.mock import patch

from django.test import SimpleTestCase

from parameterized import parameterized
from prometheus_client import REGISTRY
from rest_framework.exceptions import ValidationError as DRFValidationError

from posthog.models import Team

from products.replay_vision.backend.api.scanners.scanner_fields import ScannerScopeField
from products.replay_vision.backend.models.replay_scanner import ScannerModel, ScannerType
from products.replay_vision.backend.tests.helpers import _VisionAPITestCase, create_experiment


class TestScannerExperimentTargeting(_VisionAPITestCase):
    def setUp(self) -> None:
        super().setUp()
        self.experiment = create_experiment(self.team, "checkout-redesign")
        self.targeting = {
            "experiment_id": self.experiment.id,
            "variant": "test",
        }

    def _create_payload(self, name: str, **extra: Any) -> dict[str, Any]:
        return {
            "name": name,
            "scanner_type": ScannerType.MONITOR,
            "scanner_config": {"prompt": "p"},
            "model": ScannerModel.GEMINI_3_8_FLASH,
            **extra,
        }

    def test_experiment_targeting_round_trips_and_clears(self) -> None:
        resp = self.client.post(
            self.scanners_url, data=self._create_payload("ctx", experiment_targeting=self.targeting), format="json"
        )
        self.assertEqual(resp.status_code, 201, resp.json())
        self.assertEqual(resp.json()["experiment_targeting"], self.targeting)

        scanner_id = resp.json()["id"]
        resp = self.client.patch(
            f"{self.scanners_url}{scanner_id}/", data={"experiment_targeting": None}, format="json"
        )
        self.assertEqual(resp.status_code, 200, resp.json())
        self.assertIsNone(resp.json()["experiment_targeting"])

    def test_draft_experiment_targeting_saves_without_an_estimate_error(self) -> None:
        # The create wizard makes a scanner next to a fresh draft, so the exposed population cannot
        # resolve yet. The real estimate call runs here, because that is what must stay quiet.
        labels = {"outcome": "experiment_linkage_unresolved"}
        before = REGISTRY.get_sample_value("replay_vision_estimate_outcomes_total", labels) or 0.0
        self.refresh_estimate_patcher.stop()
        try:
            with patch("products.replay_vision.backend.api.scanners.lifecycle.logger") as mock_logger:
                resp = self.client.post(
                    self.scanners_url,
                    data=self._create_payload("draft-target", experiment_targeting=self.targeting),
                    format="json",
                )
        finally:
            self.mock_refresh_estimate = self.refresh_estimate_patcher.start()

        self.assertEqual(resp.status_code, 201, resp.json())
        self.assertEqual(resp.json()["experiment_targeting"], self.targeting)
        self.assertIsNone(resp.json()["estimated_monthly_observations"])
        mock_logger.exception.assert_not_called()
        # The save path records the skip, so the scanner is visible before the first hourly tick.
        self.assertEqual(REGISTRY.get_sample_value("replay_vision_estimate_outcomes_total", labels), before + 1)

    def test_unbuildable_query_keeps_the_estimate_failure_loud(self) -> None:
        # A deleted action or a bad cohort reference in the scanner's own query does not heal at
        # launch, so it must stay in error tracking instead of the quiet linkage outcome.
        self.mock_refresh_estimate.side_effect = DRFValidationError("Action ID 424242 does not exist!")
        labels = {"outcome": "experiment_linkage_unresolved"}
        before = REGISTRY.get_sample_value("replay_vision_estimate_outcomes_total", labels) or 0.0

        with patch("products.replay_vision.backend.api.scanners.lifecycle.logger") as mock_logger:
            resp = self.client.post(self.scanners_url, data=self._create_payload("broken-query"), format="json")

        self.assertEqual(resp.status_code, 201, resp.json())
        mock_logger.exception.assert_called_once()
        self.assertEqual(REGISTRY.get_sample_value("replay_vision_estimate_outcomes_total", labels) or 0.0, before)

    @parameterized.expand(
        [
            ("missing_experiment", {"variant": "test"}),
            ("bad_experiment_id", {"experiment_id": 0, "variant": "test"}),
            ("blank_variant", {"experiment_id": 9, "variant": ""}),
        ]
    )
    def test_experiment_targeting_rejects_malformed(self, _name: str, targeting: dict[str, Any]) -> None:
        resp = self.client.post(
            self.scanners_url, data=self._create_payload("bad-ctx", experiment_targeting=targeting), format="json"
        )
        self.assertEqual(resp.status_code, 400, resp.json())
        # The field's nested validation reports the exact offending key (e.g.
        # experiment_targeting__variant), so match on the prefix rather than the exact attr.
        self.assertTrue(resp.json()["attr"].startswith("experiment_targeting"), resp.json())

    def test_partial_update_cannot_save_a_half_filled_targeting(self) -> None:
        # PATCH makes the parent serializer partial; the custom field validates every write through
        # a fresh non-partial serializer, so a half-filled object can't persist.
        scanner = self._create_scanner(name="patch-me", experiment_targeting=self.targeting)
        resp = self.client.patch(
            f"{self.scanners_url}{scanner.id}/",
            data={"experiment_targeting": {"variant": "control"}},
            format="json",
        )
        self.assertEqual(resp.status_code, 400)
        scanner.refresh_from_db()
        self.assertEqual(scanner.experiment_targeting, self.targeting)

    def test_rejects_an_experiment_from_another_team(self) -> None:
        other_team = Team.objects.create(organization=self.organization, name="other")
        foreign = create_experiment(other_team, "foreign-flag")
        resp = self.client.post(
            self.scanners_url,
            data=self._create_payload(
                "cross-team", experiment_targeting={**self.targeting, "experiment_id": foreign.id}
            ),
            format="json",
        )
        self.assertEqual(resp.status_code, 400)

    def test_list_filters_by_experiment_id(self) -> None:
        other = create_experiment(self.team, "other-flag")
        self._create_scanner(name="for-exp", experiment_targeting=self.targeting)
        self._create_scanner(name="for-other-exp", experiment_targeting={**self.targeting, "experiment_id": other.id})
        self._create_scanner(name="no-context")

        resp = self.client.get(f"{self.scanners_url}?experiment_id={self.experiment.id}")
        self.assertEqual(resp.status_code, 200, resp.json())
        self.assertEqual([row["name"] for row in resp.json()["results"]], ["for-exp"])

    @parameterized.expand(
        [
            ("superscript", "\u00b2"),
            ("zero", "0"),
            ("negative", "-1"),
            ("word", "abc"),
            # One past the Postgres bigint max: feeding it to the id lookup would raise
            # NumericValueOutOfRange (a 500) rather than the 400 a malformed filter should get.
            ("above_bigint_max", "9223372036854775808"),
        ]
    )
    def test_list_filter_rejects_non_positive_integers(self, _name: str, value: str) -> None:
        resp = self.client.get(f"{self.scanners_url}?experiment_id={value}")
        self.assertEqual(resp.status_code, 400)


class TestScannerScopeShape(SimpleTestCase):
    """Field-level scope validation, which runs in `to_internal_value` before anything reads a row."""

    @parameterized.expand(
        [
            ("unknown_kind", {"kind": "funnel", "experiment_id": 9, "variants": ["a"]}, "kind"),
            ("missing_kind", {"experiment_id": 9, "variants": ["a"]}, "kind"),
            ("missing_experiment", {"kind": "experiment", "variants": ["a"]}, "experiment_id"),
            ("bad_experiment_id", {"kind": "experiment", "experiment_id": 0, "variants": ["a"]}, "experiment_id"),
            ("empty_variants", {"kind": "experiment", "experiment_id": 9, "variants": []}, "variants"),
            ("blank_variant", {"kind": "experiment", "experiment_id": 9, "variants": [""]}, "variants"),
            # A scope rides into every observation's snapshot, so neither padding nor repeats may
            # reach the column.
            (
                "too_many_variants",
                {"kind": "experiment", "experiment_id": 9, "variants": [f"v{i}" for i in range(129)]},
                "variants",
            ),
            (
                "repeated_variant",
                {"kind": "experiment", "experiment_id": 9, "variants": ["control", "control"]},
                "variants",
            ),
            ("not_an_object", "nope", None),
        ]
    )
    def test_rejects_a_malformed_scope(self, _name: str, scope: Any, field: str | None) -> None:
        with self.assertRaises(DRFValidationError) as caught:
            ScannerScopeField().to_internal_value(scope)
        if field is not None:
            self.assertIn(field, str(caught.exception.detail))

    def test_accepts_a_scope_whose_legacy_store_named_no_variant(self) -> None:
        # The mirror derives this shape from a targeting column that watched every variant, so a
        # read returns it and an editor save sends it back. An empty list stays refused, because
        # that names no variant rather than leaving the choice unstated.
        value = ScannerScopeField().to_internal_value({"kind": "experiment", "experiment_id": 9})

        self.assertEqual(value["experiment_id"], 9)
        self.assertNotIn("variants", value)

    def test_accepts_a_scope_and_adds_no_key_the_caller_left_out(self) -> None:
        value = ScannerScopeField().to_internal_value(
            {"kind": "experiment", "experiment_id": 9, "variants": ["control", "test"]}
        )

        self.assertEqual(value["experiment_id"], 9)
        self.assertEqual(value["variants"], ["control", "test"])
        # A default here would make a resent scope differ from the stored one, and every guard that
        # asks whether the scope changed would read an ordinary rename as a new scope write.
        self.assertNotIn("variants_source", value)


class TestScannerScope(_VisionAPITestCase):
    def setUp(self) -> None:
        super().setUp()
        self.experiment = create_experiment(self.team, "scope-exp", launched=True, variants=["control", "test"])
        self.scope = {"kind": "experiment", "experiment_id": self.experiment.id, "variants": ["control", "test"]}
        # Writing a scope needs the flag; without it the API keeps today's shapes.
        flag = patch("products.replay_vision.backend.scope.flag.posthoganalytics.feature_enabled", return_value=True)
        flag.start()
        self.addCleanup(flag.stop)

    def _payload(self, name: str, **extra: Any) -> dict[str, Any]:
        return {
            "name": name,
            "scanner_type": ScannerType.MONITOR,
            "scanner_config": {"prompt": "p"},
            "model": ScannerModel.GEMINI_3_8_FLASH,
            **extra,
        }

    def test_an_experiment_type_edit_that_sends_no_scope_keeps_its_config(self) -> None:
        # A written scope retires the config this type reads its experiment from. The mirror keeps
        # the column current on its own, so sending none loses nothing.
        scanner = self._create_scanner(
            name="native",
            scanner_type=ScannerType.EXPERIMENT,
            scanner_config={
                "prompt": "p",
                "length": "medium",
                "experiment_id": self.experiment.id,
                "variants": ["control", "test"],
                "balance_variants": True,
            },
        )
        scanner.refresh_from_db()

        resp = self.client.patch(f"{self.scanners_url}{scanner.id}/", data={"name": "renamed"}, format="json")

        self.assertEqual(resp.status_code, 200, resp.json())
        scanner.refresh_from_db()
        self.assertEqual((scanner.scanner_config or {}).get("experiment_id"), self.experiment.id)
        self.assertIsNotNone(scanner.scope)

    def test_a_legacy_targeted_edit_that_sends_no_scope_is_accepted(self) -> None:
        # Resending the older store beside a rebuilt scope is refused as two writers for one
        # experiment.
        scanner = self._create_scanner(name="legacy", experiment_targeting={"experiment_id": self.experiment.id})
        scanner.refresh_from_db()
        stored = scanner.scope

        resp = self.client.patch(
            f"{self.scanners_url}{scanner.id}/",
            data={"name": "renamed", "experiment_targeting": scanner.experiment_targeting},
            format="json",
        )

        self.assertEqual(resp.status_code, 200, resp.json())
        scanner.refresh_from_db()
        self.assertEqual(scanner.scope, stored)

    def test_a_scope_edit_drops_the_store_it_replaces(self) -> None:
        # The older store is left out, not cleared: clearing it is refused as a scope removal.
        scanner = self._create_scanner(name="moving", experiment_targeting={"experiment_id": self.experiment.id})
        scanner.refresh_from_db()

        resp = self.client.patch(
            f"{self.scanners_url}{scanner.id}/",
            data={"scope": {**self.scope, "variants": ["test"], "variants_source": "user"}},
            format="json",
        )

        self.assertEqual(resp.status_code, 200, resp.json())
        self.assertEqual(resp.json()["scope"]["variants"], ["test"])
        self.assertEqual(resp.json()["scope"]["variants_source"], "user")

    def test_the_editors_payload_stores_a_scope_on_every_answer_format(self) -> None:
        # The scope replaces what the experiment type used to mean, so each format has to take one.
        built = {**self.scope, "variants_source": "all_at_creation"}
        for scanner_type, config in (
            (ScannerType.MONITOR, {"prompt": "did they check out?"}),
            (ScannerType.SUMMARIZER, {"prompt": "p", "length": "medium"}),
        ):
            resp = self.client.post(
                self.scanners_url,
                data=self._payload(
                    f"scoped-{scanner_type}", scanner_type=scanner_type, scanner_config=config, scope=built
                ),
                format="json",
            )
            self.assertEqual(resp.status_code, 201, resp.json())
            self.assertEqual(resp.json()["scope"]["variants_source"], "all_at_creation")

    def test_the_editor_can_narrow_the_variants_of_a_stored_scope(self) -> None:
        # The one part of a scope an edit may move: the experiment stays fixed, the variants do not.
        created = self.client.post(
            self.scanners_url,
            data=self._payload("narrowing", scope={**self.scope, "variants_source": "all_at_creation"}),
            format="json",
        )
        self.assertEqual(created.status_code, 201, created.json())

        narrowed = {**created.json()["scope"], "variants": ["test"], "variants_source": "user"}
        resp = self.client.patch(f"{self.scanners_url}{created.json()['id']}/", data={"scope": narrowed}, format="json")

        self.assertEqual(resp.status_code, 200, resp.json())
        self.assertEqual(resp.json()["scope"]["variants"], ["test"])
        self.assertEqual(resp.json()["scope"]["variants_source"], "user")

    def test_a_rename_resending_the_stored_scope_changes_nothing(self) -> None:
        # The editor PATCHes the whole form back, so an ordinary rename carries the scope with it.
        created = self.client.post(
            self.scanners_url,
            data=self._payload("renaming", scope={**self.scope, "variants_source": "all_at_creation"}),
            format="json",
        )
        stored = created.json()["scope"]

        resp = self.client.patch(
            f"{self.scanners_url}{created.json()['id']}/",
            data={"name": "renamed", "scope": stored},
            format="json",
        )

        self.assertEqual(resp.status_code, 200, resp.json())
        self.assertEqual(resp.json()["scope"], stored)

    def test_a_scope_round_trips_but_cannot_be_cleared(self) -> None:
        # Clearing is refused rather than allowed, because the fixed-experiment rule compares a
        # written scope against the stored one and a clear leaves it nothing to compare: two
        # writes would otherwise retarget a scanner that one write cannot.
        resp = self.client.post(self.scanners_url, data=self._payload("scoped", scope=self.scope), format="json")
        self.assertEqual(resp.status_code, 201, resp.json())
        self.assertEqual(resp.json()["scope"]["experiment_id"], self.experiment.id)
        self.assertEqual(resp.json()["scope"]["variants"], ["control", "test"])

        scanner_id = resp.json()["id"]
        resp = self.client.patch(f"{self.scanners_url}{scanner_id}/", data={"scope": None}, format="json")
        self.assertEqual(resp.status_code, 400, resp.json())
        self.assertIn("cannot be removed", str(resp.json()))

        kept = self.client.get(f"{self.scanners_url}{scanner_id}/")
        self.assertEqual(kept.json()["scope"]["experiment_id"], self.experiment.id)

    def test_a_new_scope_must_name_its_variants(self) -> None:
        # The field accepts the variant-less shape so an editor can resend a mirrored scope; a
        # scope written from scratch has no such history and would store the old wildcard.
        scope = {"kind": "experiment", "experiment_id": self.experiment.id}
        resp = self.client.post(self.scanners_url, data=self._payload("wildcard", scope=scope), format="json")

        self.assertEqual(resp.status_code, 400, resp.json())
        self.assertIn("variant", str(resp.json()).lower())

    def test_scope_rejects_an_experiment_the_caller_cannot_view(self) -> None:
        with patch(
            "products.replay_vision.backend.api.scanners.scanner_serializer.is_experiment_accessible",
            return_value=False,
        ):
            resp = self.client.post(self.scanners_url, data=self._payload("denied", scope=self.scope), format="json")

        self.assertEqual(resp.status_code, 400, resp.json())
        self.assertIn("not found", str(resp.json()).lower())

    def test_scope_rejects_a_variant_the_experiment_does_not_define(self) -> None:
        bad = {**self.scope, "variants": ["control", "nope"]}

        resp = self.client.post(self.scanners_url, data=self._payload("bad-variant", scope=bad), format="json")

        self.assertEqual(resp.status_code, 400, resp.json())

    @parameterized.expand(
        [
            ("experiment_id", "experiment_id", 424242),
            ("kind", "kind", "funnel"),
        ]
    )
    def test_the_fixed_scope_keys_cannot_move(self, _name: str, key: str, value: Any) -> None:
        scanner = self._create_scanner(name="fixed", scope=self.scope)

        resp = self.client.patch(
            f"{self.scanners_url}{scanner.id}/", data={"scope": {**self.scope, key: value}}, format="json"
        )

        self.assertEqual(resp.status_code, 400, resp.json())

    def test_variants_stay_editable(self) -> None:
        scanner = self._create_scanner(name="editable", scope=self.scope)

        resp = self.client.patch(
            f"{self.scanners_url}{scanner.id}/", data={"scope": {**self.scope, "variants": ["control"]}}, format="json"
        )

        self.assertEqual(resp.status_code, 200, resp.json())
        self.assertEqual(resp.json()["scope"]["variants"], ["control"])

    def test_a_denied_caller_reads_no_scope_and_a_summary_without_the_variant_count(self) -> None:
        scanner = self._create_scanner(name="redacted", scope=self.scope)

        with patch(
            "products.replay_vision.backend.api.scanners.scanner_serializer.is_experiment_accessible",
            return_value=False,
        ):
            resp = self.client.get(f"{self.scanners_url}{scanner.id}/")

        self.assertEqual(resp.status_code, 200, resp.json())
        self.assertIsNone(resp.json()["scope"])
        self.assertEqual(resp.json()["scope_summary"], "An experiment")

    def test_a_denied_caller_is_not_told_whether_the_experiment_has_launched(self) -> None:
        draft = create_experiment(self.team, "unlaunched-flag", variants=["control", "test"])
        scanner = self._create_scanner(
            name="waiting",
            scope={"kind": "experiment", "experiment_id": draft.id, "variants": ["control"], "start_on_launch": True},
            enabled=False,
        )

        with patch(
            "products.replay_vision.backend.api.scanners.scanner_serializer.is_experiment_accessible",
            return_value=False,
        ):
            resp = self.client.patch(f"{self.scanners_url}{scanner.id}/", data={"enabled": True}, format="json")

        self.assertNotIn("hasn't launched", str(resp.json()))

    def test_an_allowed_caller_reads_the_variant_count(self) -> None:
        scanner = self._create_scanner(name="visible", scope=self.scope)

        resp = self.client.get(f"{self.scanners_url}{scanner.id}/")

        self.assertEqual(resp.status_code, 200, resp.json())
        self.assertEqual(resp.json()["scope_summary"], "An experiment, 2 variants")

    def test_a_denied_callers_save_does_not_clear_the_scope(self) -> None:
        scanner = self._create_scanner(name="keepme", scope=self.scope)

        with patch(
            "products.replay_vision.backend.api.scanners.scanner_serializer.is_experiment_accessible",
            return_value=False,
        ):
            resp = self.client.patch(
                f"{self.scanners_url}{scanner.id}/", data={"name": "renamed", "scope": None}, format="json"
            )

        self.assertEqual(resp.status_code, 200, resp.json())
        scanner.refresh_from_db()
        assert scanner.scope is not None
        self.assertEqual(scanner.scope["experiment_id"], self.experiment.id)

    def test_filters_by_scope_kind_and_experiment_id(self) -> None:
        scoped = self._create_scanner(name="has-scope", scope=self.scope)
        self._create_scanner(name="no-scope")

        by_kind = self.client.get(f"{self.scanners_url}?scope_kind=experiment")
        self.assertEqual([r["id"] for r in by_kind.json()["results"]], [str(scoped.id)])

        # Reads the scope column, which is the lookup the partial expression index serves.
        by_experiment = self.client.get(f"{self.scanners_url}?experiment_id={self.experiment.id}")
        self.assertEqual([r["id"] for r in by_experiment.json()["results"]], [str(scoped.id)])

    @parameterized.expand(
        [
            ("experiment_type", {"scanner_type": ScannerType.EXPERIMENT, "scanner_config": {"prompt": "p"}}),
            ("legacy_targeting", {"experiment_targeting": {"experiment_id": 9, "variant": "test"}}),
        ]
    )
    def test_the_flag_refuses_the_older_shapes(self, _name: str, extra: dict[str, Any]) -> None:
        resp = self.client.post(self.scanners_url, data=self._payload("legacy", **extra), format="json")

        self.assertEqual(resp.status_code, 400, resp.json())

    def test_without_the_flag_the_older_shapes_still_write(self) -> None:
        with patch("products.replay_vision.backend.scope.flag.posthoganalytics.feature_enabled", return_value=False):
            resp = self.client.post(
                self.scanners_url,
                data=self._payload("legacy-ok", experiment_targeting={"experiment_id": self.experiment.id}),
                format="json",
            )

        self.assertEqual(resp.status_code, 201, resp.json())

    def test_without_the_flag_a_scope_is_refused(self) -> None:
        with patch("products.replay_vision.backend.scope.flag.posthoganalytics.feature_enabled", return_value=False):
            resp = self.client.post(self.scanners_url, data=self._payload("early", scope=self.scope), format="json")

        self.assertEqual(resp.status_code, 400, resp.json())
        self.assertEqual(resp.json()["attr"], "scope")

    def test_writing_both_stores_in_one_request_is_refused(self) -> None:
        resp = self.client.post(
            self.scanners_url,
            data=self._payload("both", scope=self.scope, experiment_targeting={"experiment_id": self.experiment.id}),
            format="json",
        )

        self.assertEqual(resp.status_code, 400, resp.json())
        self.assertEqual(resp.json()["attr"], "experiment_targeting")

    def test_writing_the_legacy_store_cannot_repoint_a_scoped_scanner(self) -> None:
        other = create_experiment(self.team, "other-exp", launched=True, variants=["control"])
        scanner = self._create_scanner(name="scoped", scope=self.scope)

        with patch("products.replay_vision.backend.scope.flag.posthoganalytics.feature_enabled", return_value=False):
            resp = self.client.patch(
                f"{self.scanners_url}{scanner.id}/",
                data={"experiment_targeting": {"experiment_id": other.id}},
                format="json",
            )
        self.assertEqual(resp.status_code, 400, resp.json())

        scanner.refresh_from_db()
        assert scanner.scope is not None
        self.assertEqual(scanner.scope["experiment_id"], self.experiment.id)

    def test_the_flag_still_lets_an_existing_experiment_scanner_be_renamed(self) -> None:
        scanner = self._create_scanner(
            name="old-name",
            scanner_type=ScannerType.EXPERIMENT,
            scanner_config={"prompt": "p", "experiment_id": self.experiment.id, "variants": ["control"]},
        )

        resp = self.client.patch(
            f"{self.scanners_url}{scanner.id}/",
            data={"name": "new-name", "scanner_type": ScannerType.EXPERIMENT},
            format="json",
        )

        self.assertEqual(resp.status_code, 200, resp.json())

    def test_the_flag_refuses_retargeting_an_existing_scanner(self) -> None:
        # Resending unchanged targeting is an ordinary save and must pass; moving it to another
        # experiment is a new write of the retired shape and must not.
        other = create_experiment(self.team, "retarget-exp", launched=True, variants=["control"])
        scanner = self._create_scanner(name="legacy-targeted", experiment_targeting={"experiment_id": other.id})

        unchanged = self.client.patch(
            f"{self.scanners_url}{scanner.id}/",
            data={"name": "renamed", "experiment_targeting": {"experiment_id": other.id}},
            format="json",
        )
        self.assertEqual(unchanged.status_code, 200, unchanged.json())

        moved = self.client.patch(
            f"{self.scanners_url}{scanner.id}/",
            data={"experiment_targeting": {"experiment_id": self.experiment.id}},
            format="json",
        )
        self.assertEqual(moved.status_code, 400, moved.json())

    def test_a_rename_that_resends_the_mirrored_scope_passes_with_the_flag_off(self) -> None:
        # The editor sends the whole scanner back on save, and the mirror has put a scope on every
        # row that already watches an experiment.
        scanner = self._create_scanner(
            name="old-name",
            scanner_type=ScannerType.EXPERIMENT,
            scanner_config={"prompt": "p", "experiment_id": self.experiment.id, "variants": ["control"]},
        )
        scanner.refresh_from_db()
        self.assertIsNotNone(scanner.scope)

        with patch("products.replay_vision.backend.scope.flag.posthoganalytics.feature_enabled", return_value=False):
            resp = self.client.patch(
                f"{self.scanners_url}{scanner.id}/",
                data={"name": "new-name", "scope": scanner.scope},
                format="json",
            )

        self.assertEqual(resp.status_code, 200, resp.json())
        scanner.refresh_from_db()
        self.assertEqual(scanner.name, "new-name")

    def test_a_scope_cannot_be_cleared_and_re_added_to_retarget(self) -> None:
        # The fixed-experiment rule compares a written scope against the stored one, so a clear
        # would leave it nothing to compare and two writes could do what one retarget cannot. The
        # scanner's earlier observations stay, and a later per-variant readout would count them
        # under the new experiment.
        other = create_experiment(self.team, "other-scope-flag", launched=True, variants=["control", "test"])
        scanner = self._create_scanner(name="fixed-scope", experiment_targeting={"experiment_id": self.experiment.id})
        scanner.refresh_from_db()
        stored = scanner.scope
        assert isinstance(stored, dict)

        with patch("products.replay_vision.backend.scope.flag.posthoganalytics.feature_enabled", return_value=True):
            cleared = self.client.patch(f"{self.scanners_url}{scanner.id}/", data={"scope": None}, format="json")
            self.assertEqual(cleared.status_code, 400, cleared.json())
            scanner.refresh_from_db()
            self.assertEqual(scanner.scope, stored)

            retargeted = self.client.patch(
                f"{self.scanners_url}{scanner.id}/",
                data={"scope": {"kind": "experiment", "experiment_id": other.id, "variants": ["control"]}},
                format="json",
            )
            self.assertEqual(retargeted.status_code, 400, retargeted.json())

    def test_clearing_the_legacy_store_cannot_remove_a_scope(self) -> None:
        # The same removal through the older door: clearing `experiment_targeting` makes the mirror
        # derive None and write it, so the scope goes too and the fixed-experiment check has
        # nothing left to compare on the next write.
        scanner = self._create_scanner(name="mirror-backed", experiment_targeting={"experiment_id": self.experiment.id})
        scanner.refresh_from_db()
        stored = scanner.scope
        assert isinstance(stored, dict)

        with patch("products.replay_vision.backend.scope.flag.posthoganalytics.feature_enabled", return_value=True):
            resp = self.client.patch(
                f"{self.scanners_url}{scanner.id}/", data={"experiment_targeting": None}, format="json"
            )

        self.assertEqual(resp.status_code, 400, resp.json())
        scanner.refresh_from_db()
        self.assertEqual(scanner.scope, stored)

    def test_clearing_targeting_still_works_without_a_scope(self) -> None:
        # The refusal is about losing a scope, not about the older store: a scanner that never had
        # one still clears its targeting.
        scanner = self._create_scanner(name="unscoped")

        resp = self.client.patch(
            f"{self.scanners_url}{scanner.id}/", data={"experiment_targeting": None}, format="json"
        )

        self.assertEqual(resp.status_code, 200, resp.json())

    def test_a_rename_keeps_the_scope_settings_it_resends(self) -> None:
        # The settings the scope carries are not scan config the editor shows; it echoes back
        # whatever it read. A field left off the scope serializer is dropped from that resend, and
        # every changed-scope guard compares the stripped dict against the stored blob, so an
        # unchanged resend reads as a new scope write and overwrites the setting with its default:
        # the scanner would start sampling evenly, or stop waiting for its launch.
        scanner = self._create_scanner(
            name="settings-bearing",
            scanner_type=ScannerType.EXPERIMENT,
            scanner_config={
                "prompt": "p",
                "experiment_id": self.experiment.id,
                "variants": ["control"],
                "balance_variants": False,
                "start_on_launch": True,
            },
            enabled=False,
        )
        scanner.refresh_from_db()
        mirrored = scanner.scope
        assert isinstance(mirrored, dict)
        self.assertEqual(mirrored.get("balance"), False)
        self.assertEqual(mirrored.get("start_on_launch"), True)

        with patch("products.replay_vision.backend.scope.flag.posthoganalytics.feature_enabled", return_value=False):
            resp = self.client.patch(
                f"{self.scanners_url}{scanner.id}/",
                data={"name": "renamed", "scope": mirrored},
                format="json",
            )

        self.assertEqual(resp.status_code, 200, resp.json())
        scanner.refresh_from_db()
        self.assertEqual(scanner.name, "renamed")
        saved = scanner.scope
        assert isinstance(saved, dict)
        self.assertEqual(saved.get("balance"), False)
        self.assertEqual(saved.get("start_on_launch"), True)

    def test_a_save_that_resends_targeting_and_its_mirrored_scope_passes(self) -> None:
        # A read of a targeted scanner returns both stores, so the editor sends both back.
        scanner = self._create_scanner(name="targeted", experiment_targeting={"experiment_id": self.experiment.id})
        scanner.refresh_from_db()
        self.assertIsNotNone(scanner.scope)

        resp = self.client.patch(
            f"{self.scanners_url}{scanner.id}/",
            data={
                "name": "targeted-renamed",
                "experiment_targeting": {"experiment_id": self.experiment.id},
                "scope": scanner.scope,
            },
            format="json",
        )

        self.assertEqual(resp.status_code, 200, resp.json())
        scanner.refresh_from_db()
        self.assertEqual(scanner.name, "targeted-renamed")

    def test_a_scope_edit_on_a_legacy_targeted_scanner_is_applied(self) -> None:
        # The mirror derives `scope` from `experiment_targeting` on save, so leaving that store in
        # place would replace the written scope and return 200 without applying the edit.
        scanner = self._create_scanner(name="legacy", experiment_targeting={"experiment_id": self.experiment.id})

        resp = self.client.patch(
            f"{self.scanners_url}{scanner.id}/",
            data={"scope": {**self.scope, "variants": ["control"]}},
            format="json",
        )

        self.assertEqual(resp.status_code, 200, resp.json())
        scanner.refresh_from_db()
        assert scanner.scope is not None
        self.assertEqual(scanner.scope["variants"], ["control"])
        self.assertFalse(scanner.experiment_targeting)
