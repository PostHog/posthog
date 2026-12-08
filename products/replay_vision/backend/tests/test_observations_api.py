import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import time_machine
from unittest.mock import MagicMock, patch

from django.test import override_settings
from django.utils import timezone

from parameterized import parameterized

from posthog.models import Organization, Team

from products.replay_vision.backend.highlight_rank.taxonomy import ANCHOR_VERSION
from products.replay_vision.backend.models.replay_observation import (
    ObservationStatus,
    ObservationTrigger,
    ReplayObservation,
)
from products.replay_vision.backend.models.replay_scanner import ReplayScanner, ScannerModel, ScannerOrigin, ScannerType
from products.replay_vision.backend.tests.helpers import (
    FROZEN_TIME,
    _VisionAPITestCase,
    set_rank,
    snapshot_for as _snapshot_for,
)
from products.signals.backend.facade.api import SignalSourceSliceReport


@time_machine.travel(FROZEN_TIME, tick=False)
class TestReplayObservationViewSet(_VisionAPITestCase):
    def setUp(self) -> None:
        super().setUp()
        self.scanner = self._create_scanner()

    def _create_observation(self, **overrides) -> ReplayObservation:
        defaults = {
            "scanner": self.scanner,
            "session_id": "sess-1",
            "scanner_snapshot": _snapshot_for(self.scanner),
            "triggered_by": ObservationTrigger.SCHEDULE,
        }
        defaults.update(overrides)
        return ReplayObservation.objects.create(**defaults)

    def test_list_filters_by_date_range(self) -> None:
        self._create_observation(session_id="recent")
        old = self._create_observation(session_id="old")
        ReplayObservation.objects.filter(pk=old.pk).update(created_at=timezone.now() - timedelta(days=10))

        resp = self.client.get(f"{self.observations_url(str(self.scanner.id))}?date_from=-7d")
        self.assertEqual(resp.status_code, 200, resp.json())
        self.assertEqual([r["session_id"] for r in resp.json()["results"]], ["recent"])

        old_day = (timezone.now() - timedelta(days=10)).strftime("%Y-%m-%d")
        resp = self.client.get(f"{self.observations_url(str(self.scanner.id))}?date_from={old_day}&date_to={old_day}")
        self.assertEqual(resp.status_code, 200, resp.json())
        self.assertEqual([r["session_id"] for r in resp.json()["results"]], ["old"])

        # Relative date_to stays an exact bound instead of extending to end of day.
        resp = self.client.get(f"{self.observations_url(str(self.scanner.id))}?date_to=-1h")
        self.assertEqual(resp.status_code, 200, resp.json())
        self.assertEqual([r["session_id"] for r in resp.json()["results"]], ["old"])

        # `now` is an accepted upper bound, so a caller can bound a query at the current time.
        resp = self.client.get(f"{self.observations_url(str(self.scanner.id))}?date_from=-7d&date_to=now")
        self.assertEqual(resp.status_code, 200, resp.json())
        self.assertEqual([r["session_id"] for r in resp.json()["results"]], ["recent"])

    def test_list_date_range_bounds_use_project_timezone(self) -> None:
        self.team.timezone = "US/Pacific"
        self.team.save()
        # 05:00 UTC is 21:00 the previous day in Pacific; 20:00 UTC is 12:00 the same day.
        previous_day = self._create_observation(session_id="pacific-previous-day")
        ReplayObservation.objects.filter(pk=previous_day.pk).update(created_at=datetime(2026, 3, 3, 5, 0, tzinfo=UTC))
        same_day = self._create_observation(session_id="pacific-same-day")
        ReplayObservation.objects.filter(pk=same_day.pk).update(created_at=datetime(2026, 3, 3, 20, 0, tzinfo=UTC))

        base_url = self.observations_url(str(self.scanner.id))
        resp = self.client.get(f"{base_url}?date_from=2026-03-03&date_to=2026-03-03")
        self.assertEqual(resp.status_code, 200, resp.json())
        self.assertEqual([r["session_id"] for r in resp.json()["results"]], ["pacific-same-day"])

        resp = self.client.get(f"{base_url}?date_from=2026-03-02&date_to=2026-03-02")
        self.assertEqual(resp.status_code, 200, resp.json())
        self.assertEqual([r["session_id"] for r in resp.json()["results"]], ["pacific-previous-day"])

    def test_retrieve_with_filters_resolves_object_and_scopes_neighbors_only(self) -> None:
        observation = self._create_observation(session_id="s-pending")
        self._create_observation(session_id="s-other")

        url = f"{self.observations_url(str(self.scanner.id))}{observation.id}/?status=succeeded"
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200, resp.json())
        body = resp.json()
        self.assertEqual(body["id"], str(observation.id))
        self.assertIsNone(body["previous_observation_id"])
        self.assertIsNone(body["next_observation_id"])

    @parameterized.expand(
        [
            ("in_flight_poll_tick", ObservationStatus.PENDING, []),
            ("terminal_result", ObservationStatus.SUCCEEDED, ["replay_vision_observation_viewed"]),
        ]
    )
    def test_retrieve_reports_viewed_only_for_terminal_observations(
        self, _name: str, status_value: ObservationStatus, expected_events: list[str]
    ) -> None:
        # An in-flight fetch is a poll tick (the scene polls every few seconds), not a person viewing results.
        completed_at = timezone.now() if status_value == ObservationStatus.SUCCEEDED else None
        observation = self._create_observation(session_id="viewed", status=status_value, completed_at=completed_at)
        with patch("products.replay_vision.backend.api.observations.report_user_action") as report:
            resp = self.client.get(f"{self.observations_url(str(self.scanner.id))}{observation.id}/")

        self.assertEqual(resp.status_code, 200, resp.json())
        self.assertEqual([call.args[1] for call in report.call_args_list], expected_events)

    def test_list_observations_for_scanner(self) -> None:
        self._create_observation(session_id="s1")
        self._create_observation(session_id="s2")
        resp = self.client.get(self.observations_url(str(self.scanner.id)))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.json()["results"]), 2)

    @override_settings(SERVER_GATEWAY_INTERFACE="ASGI")
    @patch("products.replay_vision.backend.api.observations.stream_observation_progress")
    def test_progress_endpoint_accepts_event_stream_accept_header(self, mock_stream: MagicMock) -> None:
        # The SSE client sends `Accept: text/event-stream`; without ServerSentEventRenderer on the action,
        # DRF content negotiation rejects it with 406 before the view runs, so no progress ever reaches the
        # page and it falls back to polling. Guard that the negotiated stream stays reachable.
        mock_stream.return_value = iter(["event: observation-complete\ndata: {}\n\n"])
        obs = self._create_observation(status=ObservationStatus.SUCCEEDED, completed_at=timezone.now())
        url = f"/api/projects/{self.team.id}/vision/observations/{obs.id}/progress/"
        resp = self.client.get(url, HTTP_ACCEPT="text/event-stream")
        # A 406 here would mean content negotiation rejected the SSE Accept header before the view ran.
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["content-type"], "text/event-stream")
        mock_stream.assert_called_once()

    def test_malformed_scanner_id_returns_404(self) -> None:
        resp = self.client.get(self.observations_url("not-a-uuid"))
        self.assertEqual(resp.status_code, 404)

    def test_unknown_scanner_id_returns_404(self) -> None:
        import uuid as _uuid

        resp = self.client.get(self.observations_url(str(_uuid.uuid4())))
        self.assertEqual(resp.status_code, 404)

    def test_other_team_scanner_id_returns_404(self) -> None:
        other_org = Organization.objects.create(name="other")
        other_team = Team.objects.create(organization=other_org, name="other")
        other_scanner = ReplayScanner.objects.create(
            team=other_team,
            name="theirs",
            scanner_type=ScannerType.MONITOR,
            scanner_config={"prompt": "p"},
            model=ScannerModel.GEMINI_3_8_FLASH,
        )
        resp = self.client.get(self.observations_url(str(other_scanner.id)))
        self.assertEqual(resp.status_code, 404)

    def test_list_excludes_observations_from_other_scanner(self) -> None:
        other_scanner = self._create_scanner(name="other-scanner")
        self._create_observation(session_id="ours")
        ReplayObservation.objects.create(
            scanner=other_scanner,
            session_id="theirs",
            scanner_snapshot=_snapshot_for(other_scanner),
            triggered_by=ObservationTrigger.SCHEDULE,
        )
        resp = self.client.get(self.observations_url(str(self.scanner.id)))
        sessions = [r["session_id"] for r in resp.json()["results"]]
        self.assertEqual(sessions, ["ours"])

    def test_retrieve_observation(self) -> None:
        obs = self._create_observation()
        resp = self.client.get(f"{self.observations_url(str(self.scanner.id))}{obs.id}/")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["session_id"], obs.session_id)
        self.assertIsNone(resp.json()["scanner_result"])  # null until succeeded

    def test_recording_subject_email_exposed(self) -> None:
        self._create_observation(session_id="s1", distinct_id="sub-1", recording_subject_email="subject@acme.com")
        resp = self.client.get(self.observations_url(str(self.scanner.id)))
        self.assertEqual(resp.status_code, 200)
        row = resp.json()["results"][0]
        self.assertEqual(row["distinct_id"], "sub-1")
        self.assertEqual(row["recording_subject_email"], "subject@acme.com")

    def test_recording_subject_email_null_when_unset(self) -> None:
        self._create_observation(session_id="s1")
        resp = self.client.get(self.observations_url(str(self.scanner.id)))
        row = resp.json()["results"][0]
        self.assertIsNone(row["distinct_id"])
        self.assertIsNone(row["recording_subject_email"])

    def test_filter_by_recording_subject(self) -> None:
        self._create_observation(session_id="s1", recording_subject_email="alice@acme.com")
        self._create_observation(session_id="s2", recording_subject_email="bob@other.com")
        resp = self.client.get(f"{self.observations_url(str(self.scanner.id))}?recording_subject=ACME")
        self.assertEqual([r["session_id"] for r in resp.json()["results"]], ["s1"])

    def test_order_by_recording_subject_sorts_nulls_last(self) -> None:
        self._create_observation(session_id="s1", recording_subject_email="zoe@acme.com")
        self._create_observation(session_id="s2", recording_subject_email="alice@acme.com")
        self._create_observation(session_id="s3")  # no subject — sorts last regardless of direction
        resp = self.client.get(f"{self.observations_url(str(self.scanner.id))}?order_by=recording_subject_email")
        self.assertEqual([r["session_id"] for r in resp.json()["results"]], ["s2", "s1", "s3"])

    def test_order_by_completed_at_descending_sorts_in_flight_rows_last(self) -> None:
        now = timezone.now()
        self._create_observation(
            session_id="done-old",
            status=ObservationStatus.SUCCEEDED,
            completed_at=now - timedelta(hours=2),
        )
        self._create_observation(session_id="done-new", status=ObservationStatus.SUCCEEDED, completed_at=now)
        self._create_observation(
            session_id="in-flight"
        )  # pending, completed_at null — Postgres puts nulls first on DESC by default
        resp = self.client.get(f"{self.observations_url(str(self.scanner.id))}?order_by=-completed_at")
        self.assertEqual([r["session_id"] for r in resp.json()["results"]], ["done-new", "done-old", "in-flight"])

    def test_retrieve_observation_exposes_scanner_result_when_succeeded(self) -> None:
        obs = self._create_observation(
            status=ObservationStatus.SUCCEEDED,
            completed_at=timezone.now(),
            scanner_result={
                "model_output": {
                    "scanner_type": "monitor",
                    "verdict": "yes",
                    "reasoning": "user completed checkout",
                    "confidence": 0.9,
                },
                "signals_count": 0,
            },
        )
        resp = self.client.get(f"{self.observations_url(str(self.scanner.id))}{obs.id}/")
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["scanner_result"]["signals_count"], 0)
        self.assertEqual(body["scanner_result"]["model_output"]["verdict"], "yes")
        self.assertEqual(body["scanner_result"]["model_output"]["confidence"], 0.9)

    @parameterized.expand(
        [
            ("failure", ObservationStatus.FAILED, "provider_transient:The model timed out.", "provider_transient"),
            ("ineligible", ObservationStatus.INELIGIBLE, "too_short:Under a second.", "too_short"),
            ("unknown_kind", ObservationStatus.FAILED, "mystery:Something else.", None),
            ("no_kind", ObservationStatus.FAILED, "oops", None),
            ("succeeded", ObservationStatus.SUCCEEDED, "", None),
        ]
    )
    def test_error_kind_is_parsed_from_error_reason(
        self, _name: str, status: str, error_reason: str, expected: str | None
    ) -> None:
        self._create_observation(session_id="s", status=status, error_reason=error_reason, completed_at=timezone.now())
        resp = self.client.get(self.observations_url(str(self.scanner.id)))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["results"][0]["error_kind"], expected)

    @parameterized.expand(
        [
            ("status", ObservationStatus.FAILED, 1),
            ("triggered_by", ObservationTrigger.ON_DEMAND, 1),
            ("session_id", "needle", 1),
        ]
    )
    def test_filterset(self, field: str, value: str, expected_count: int) -> None:
        if field == "status":
            self._create_observation(session_id="ok")
            self._create_observation(
                session_id="bad",
                status=ObservationStatus.FAILED,
                error_reason="oops",
                completed_at=timezone.now(),
            )
        elif field == "triggered_by":
            self._create_observation(session_id="auto")
            self._create_observation(session_id="manual", triggered_by=ObservationTrigger.ON_DEMAND)
        elif field == "session_id":
            self._create_observation(session_id="needle")
            self._create_observation(session_id="haystack")
        resp = self.client.get(f"{self.observations_url(str(self.scanner.id))}?{field}={value}")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.json()["results"]), expected_count)

    @parameterized.expand(
        [
            ("single", "a", {"a"}),
            ("multiple", "a,b", {"a", "b"}),
            ("all", "a,b,c", {"a", "b", "c"}),
            ("unknown_ignored", "a,zzz", {"a"}),
            ("no_match", "zzz", set()),
        ]
    )
    def test_filter_by_session_ids(self, _name: str, filter_value: str, expected: set[str]) -> None:
        self._create_observation(session_id="a")
        self._create_observation(session_id="b")
        self._create_observation(session_id="c")
        resp = self.client.get(f"{self.observations_url(str(self.scanner.id))}?session_id={filter_value}")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual({r["session_id"] for r in resp.json()["results"]}, expected)

    @parameterized.expand(
        [
            ("asked_by_the_root", "root"),
            ("asked_by_a_copy", "copy"),
            ("unknown_id", None),
            ("another_teams_row", "other_team"),
            ("kept_to_the_chosen_kinds", "copy", "failure,revenue"),
        ]
    )
    def test_filter_by_highlight_group(self, _name: str, asked: str | None, categories: str | None = None) -> None:
        rows = {
            name: self._create_observation(
                session_id=name, status=ObservationStatus.SUCCEEDED, completed_at=timezone.now()
            )
            for name in ("root", "copy", "struggle", "routine", "stale", "other")
        }
        root_id = str(rows["root"].id)

        for name, (member_group, category, anchor_version) in {
            "root": (None, "failure", ANCHOR_VERSION),
            "copy": (root_id, "failure", ANCHOR_VERSION),
            "struggle": (root_id, "struggle", ANCHOR_VERSION),
            "routine": (root_id, "routine", ANCHOR_VERSION),
            "stale": (root_id, "failure", ANCHOR_VERSION - 1),
            "other": (None, "failure", ANCHOR_VERSION),
        }.items():
            set_rank(rows[name], category=category, group=member_group, anchor_version=anchor_version)

        other_team = Team.objects.create(organization=self.organization, name="other")
        other_row = ReplayObservation.objects.create(
            team=other_team,
            scanner=self._create_scanner(team=other_team),
            session_id="other-team",
            status=ObservationStatus.SUCCEEDED,
            completed_at=timezone.now(),
        )
        set_rank(other_row, group=root_id)
        member = {"other_team": str(other_row.id), None: str(uuid.uuid4())}.get(asked) or str(rows[str(asked)].id)
        query = f"highlight_group={member}" + (f"&highlight_category={categories}" if categories else "")
        resp = self.client.get(f"{self.observations_url(str(self.scanner.id))}?{query}")

        self.assertEqual(resp.status_code, 200)
        group = {"root", "copy"} if categories else {"root", "copy", "struggle"}
        expected = group if asked in ("root", "copy") else set()
        self.assertEqual({r["session_id"] for r in resp.json()["results"]}, expected)

    def test_order_by_created_at_descending(self) -> None:
        first = self._create_observation(session_id="first")
        # On the frozen clock both rows would share a `created_at`, leaving only the id tie-break to order them.
        with time_machine.travel(FROZEN_TIME + timedelta(seconds=1), tick=False):
            second = self._create_observation(session_id="second")
        resp = self.client.get(f"{self.observations_url(str(self.scanner.id))}?order_by=-created_at")
        self.assertEqual(resp.status_code, 200)
        ids = [r["id"] for r in resp.json()["results"]]
        self.assertEqual(ids, [str(second.id), str(first.id)])

    def test_pagination(self) -> None:
        for i in range(3):
            self._create_observation(session_id=f"s{i}")
        resp = self.client.get(f"{self.observations_url(str(self.scanner.id))}?limit=2")
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(len(body["results"]), 2)
        self.assertIsNotNone(body.get("next"))

    def test_stats_status_counts_and_coverage(self) -> None:
        self._create_observation(
            session_id="a",
            status=ObservationStatus.SUCCEEDED,
            completed_at=timezone.now(),
            scanner_result={
                "model_output": {
                    "scanner_type": "monitor",
                    "verdict": "yes",
                    "reasoning": "r",
                    "confidence": 0.9,
                },
                "signals_count": 0,
            },
        )
        self._create_observation(
            session_id="a-failed",
            status=ObservationStatus.FAILED,
            error_reason="provider_transient:nope",
            completed_at=timezone.now(),
        )
        self._create_observation(
            session_id="b",
            status=ObservationStatus.INELIGIBLE,
            error_reason="too_short:tiny",
            completed_at=timezone.now(),
        )
        self._create_observation(session_id="c")  # pending
        resp = self.client.get(f"{self.observations_url(str(self.scanner.id))}stats/")
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["status_counts"]["total"], 4)
        self.assertEqual(body["status_counts"]["succeeded"], 1)
        self.assertEqual(body["status_counts"]["failed"], 1)
        self.assertEqual(body["status_counts"]["ineligible"], 1)
        self.assertEqual(body["status_counts"]["in_flight"], 1)
        self.assertEqual(body["status_counts"]["success_rate"], 50)
        self.assertEqual(body["coverage"]["total_sessions"], 4)
        self.assertEqual(body["coverage"]["recent_days"], 14)
        # Monitor scanner: monitor stats populated, classifier/scorer null.
        self.assertEqual(body["monitor"], {"yes_total": 1, "no_total": 0, "inconclusive_total": 0})
        self.assertIsNone(body["classifier"])
        self.assertIsNone(body["scorer"])

    def test_stats_status_counts_with_multiple_rows_per_status(self) -> None:
        for i in range(5):
            self._create_observation(session_id=f"p-{i}", status=ObservationStatus.PENDING)
        for i in range(3):
            self._create_observation(
                session_id=f"yes-{i}",
                status=ObservationStatus.SUCCEEDED,
                completed_at=timezone.now(),
                scanner_result={
                    "model_output": {
                        "scanner_type": "monitor",
                        "verdict": "yes",
                        "reasoning": "r",
                        "confidence": 0.9,
                    },
                    "signals_count": 0,
                },
            )
        for i in range(2):
            self._create_observation(
                session_id=f"no-{i}",
                status=ObservationStatus.SUCCEEDED,
                completed_at=timezone.now(),
                scanner_result={
                    "model_output": {
                        "scanner_type": "monitor",
                        "verdict": "no",
                        "reasoning": "r",
                        "confidence": 0.9,
                    },
                    "signals_count": 0,
                },
            )
        resp = self.client.get(f"{self.observations_url(str(self.scanner.id))}stats/")
        body = resp.json()
        self.assertEqual(body["status_counts"]["total"], 10)
        self.assertEqual(body["status_counts"]["succeeded"], 5)
        self.assertEqual(body["status_counts"]["in_flight"], 5)
        self.assertEqual(body["monitor"], {"yes_total": 3, "no_total": 2, "inconclusive_total": 0})

    def test_stats_classifier_tag_rankings(self) -> None:
        classifier = self._create_scanner(
            name="intent",
            scanner_type=ScannerType.CLASSIFIER,
            scanner_config={"prompt": "p", "tags": ["onboarding", "support"], "multi_label": True},
        )
        for idx, (tags, freeform) in enumerate(
            [
                (["onboarding"], []),
                (["onboarding", "support"], ["surprise"]),
                (["support"], ["surprise"]),
                ([], []),
            ]
        ):
            ReplayObservation.objects.create(
                scanner=classifier,
                session_id=f"sess-{idx}",
                scanner_snapshot=_snapshot_for(classifier),
                triggered_by=ObservationTrigger.SCHEDULE,
                status=ObservationStatus.SUCCEEDED,
                completed_at=timezone.now(),
                scanner_result={
                    "model_output": {
                        "scanner_type": "classifier",
                        "tags": tags,
                        "tags_freeform": freeform,
                        "reasoning": "r",
                        "confidence": 0.5,
                    },
                    "signals_count": 0,
                },
            )
        resp = self.client.get(f"{self.observations_url(str(classifier.id))}stats/")
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["classifier"]["total_with_tags"], 3)
        self.assertEqual(
            body["classifier"]["fixed_ranked"],
            [{"tag": "onboarding", "count": 2}, {"tag": "support", "count": 2}],
        )
        self.assertEqual(body["classifier"]["freeform_ranked"], [{"tag": "surprise", "count": 2}])
        self.assertEqual(sorted(body["available_tags"]), ["onboarding", "support", "surprise"])
        self.assertIsNone(body["monitor"])
        self.assertIsNone(body["scorer"])

    def test_filterset_status_multi_value(self) -> None:
        self._create_observation(session_id="ok", status=ObservationStatus.SUCCEEDED, completed_at=timezone.now())
        self._create_observation(
            session_id="bad",
            status=ObservationStatus.FAILED,
            error_reason="x:y",
            completed_at=timezone.now(),
        )
        self._create_observation(session_id="pending")
        resp = self.client.get(f"{self.observations_url(str(self.scanner.id))}?status=succeeded,failed")
        self.assertEqual(resp.status_code, 200)
        sessions = sorted(r["session_id"] for r in resp.json()["results"])
        self.assertEqual(sessions, ["bad", "ok"])

    def test_filterset_verdict_multi_value(self) -> None:
        for verdict in ["yes", "no", "inconclusive"]:
            self._create_observation(
                session_id=f"sess-{verdict}",
                status=ObservationStatus.SUCCEEDED,
                completed_at=timezone.now(),
                scanner_result={
                    "model_output": {
                        "scanner_type": "monitor",
                        "verdict": verdict,
                        "reasoning": "r",
                        "confidence": 0.5,
                    },
                    "signals_count": 0,
                },
            )
        resp = self.client.get(f"{self.observations_url(str(self.scanner.id))}?verdict=yes,inconclusive")
        self.assertEqual(resp.status_code, 200)
        sessions = sorted(r["session_id"] for r in resp.json()["results"])
        self.assertEqual(sessions, ["sess-inconclusive", "sess-yes"])

    @parameterized.expand(
        [
            ("status=bogus", "status"),
            ("triggered_by=hack", "triggered_by"),
            ("verdict=maybe", "verdict"),
            ("highlight_category=routine", "highlight_category"),
            ("min_score=low", "min_score"),
            ("max_score=high", "max_score"),
            ("order_by=garbage", "order_by"),
            ("order_by=-result_score_typo", "order_by"),
        ]
    )
    def test_invalid_filter_or_order_returns_400(self, query: str, attr: str) -> None:
        resp = self.client.get(f"{self.observations_url(str(self.scanner.id))}?{query}")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json().get("attr"), attr)

    @parameterized.expand(
        [
            (endpoint, retired, replacement, with_replacement)
            for endpoint in ("list", "retrieve", "stats", "session_list")
            for retired, replacement in (("watch_group", "highlight_group"), ("watch_category", "highlight_category"))
            for with_replacement in (False, True)
        ]
    )
    def test_retired_filter_names_return_400_unless_replaced(
        self, endpoint: str, retired: str, replacement: str, with_replacement: bool
    ) -> None:
        observation = self._create_observation(session_id="s1")
        session_url = f"/api/environments/{self.team.id}/vision/observations/"
        base = {
            "list": self.observations_url(str(self.scanner.id)),
            "retrieve": f"{self.observations_url(str(self.scanner.id))}{observation.id}/",
            "stats": f"{self.observations_url(str(self.scanner.id))}stats/",
            "session_list": session_url,
        }[endpoint]
        params = {retired: str(observation.id), "session_id": "s1"}
        if with_replacement:
            params[replacement] = str(uuid.uuid4()) if replacement == "highlight_group" else "failure"
        resp = self.client.get(base, params)

        if not with_replacement:
            self.assertEqual(resp.status_code, 400)
            self.assertEqual(resp.json()["attr"], retired)
            self.assertIn(replacement, resp.json()["detail"])
            return
        self.assertEqual(resp.status_code, 200)
        if endpoint == "list":
            # Nothing is ranked, so the new name filters every row out while the old one is ignored.
            self.assertEqual(resp.json()["results"], [])

    def test_order_by_result_score_ignores_non_numeric_payloads(self) -> None:
        scorer = self._create_scanner(
            name="frustration",
            scanner_type=ScannerType.SCORER,
            scanner_config={"prompt": "p", "scale": {"min": 0, "max": 100}},
        )
        # Schema drift / bad write: `score` may be a string. The cast must not 500 the request.
        for idx, score in enumerate([3.0, "not-a-number", 1.0]):
            ReplayObservation.objects.create(
                scanner=scorer,
                session_id=f"sess-{idx}",
                scanner_snapshot=_snapshot_for(scorer),
                triggered_by=ObservationTrigger.SCHEDULE,
                status=ObservationStatus.SUCCEEDED,
                completed_at=timezone.now(),
                scanner_result={
                    "model_output": {"scanner_type": "scorer", "score": score, "reasoning": "r", "confidence": 0.5},
                    "signals_count": 0,
                },
            )
        resp = self.client.get(f"{self.observations_url(str(scorer.id))}?order_by=result_score")
        self.assertEqual(resp.status_code, 200)
        sessions = [r["session_id"] for r in resp.json()["results"]]
        # Numeric scores first (ascending), bad row last via nulls_last.
        self.assertEqual(sessions, ["sess-2", "sess-0", "sess-1"])

    def test_order_by_result_score_numeric(self) -> None:
        scorer = self._create_scanner(
            name="frustration",
            scanner_type=ScannerType.SCORER,
            scanner_config={"prompt": "p", "scale": {"min": 0, "max": 100}},
        )
        for idx, score in enumerate([2.0, 10.0, 1.0]):
            ReplayObservation.objects.create(
                scanner=scorer,
                session_id=f"sess-{idx}",
                scanner_snapshot=_snapshot_for(scorer),
                triggered_by=ObservationTrigger.SCHEDULE,
                status=ObservationStatus.SUCCEEDED,
                completed_at=timezone.now(),
                scanner_result={
                    "model_output": {"scanner_type": "scorer", "score": score, "reasoning": "r", "confidence": 0.5},
                    "signals_count": 0,
                },
            )
        # Lexicographic ordering would put "10" before "2"; numeric ordering puts 1 < 2 < 10.
        resp = self.client.get(f"{self.observations_url(str(scorer.id))}?order_by=result_score")
        sessions = [r["session_id"] for r in resp.json()["results"]]
        self.assertEqual(sessions, ["sess-2", "sess-0", "sess-1"])
        resp = self.client.get(f"{self.observations_url(str(scorer.id))}?order_by=-result_score")
        sessions = [r["session_id"] for r in resp.json()["results"]]
        self.assertEqual(sessions, ["sess-1", "sess-0", "sess-2"])

    def _create_scorer_with_scores(self, scores: list[Any]) -> ReplayScanner:
        scorer = self._create_scanner(
            name="frustration",
            scanner_type=ScannerType.SCORER,
            scanner_config={"prompt": "p", "scale": {"min": 0, "max": 10}},
        )
        for idx, score in enumerate(scores):
            ReplayObservation.objects.create(
                scanner=scorer,
                session_id=f"sess-{idx}",
                scanner_snapshot=_snapshot_for(scorer),
                triggered_by=ObservationTrigger.SCHEDULE,
                status=ObservationStatus.SUCCEEDED,
                completed_at=timezone.now(),
                scanner_result={
                    "model_output": {"scanner_type": "scorer", "score": score, "reasoning": "r", "confidence": 0.5},
                    "signals_count": 0,
                },
            )
        return scorer

    @parameterized.expand(
        [
            ("at_least", "min_score=7", ["sess-1", "sess-3"]),
            ("at_most", "max_score=3", ["sess-0", "sess-2"]),
            ("range", "min_score=3&max_score=7", ["sess-0", "sess-3"]),
            # Bounds are inclusive, and 10 must not lose to a lexicographic comparison against 7.
            ("boundary", "min_score=10", ["sess-1"]),
        ]
    )
    def test_filterset_score_bounds(self, _name: str, query: str, expected: list[str]) -> None:
        scorer = self._create_scorer_with_scores([3.0, 10.0, 0.5, 7.0])
        resp = self.client.get(f"{self.observations_url(str(scorer.id))}?{query}")
        self.assertEqual(resp.status_code, 200, resp.json())
        self.assertEqual(sorted(r["session_id"] for r in resp.json()["results"]), expected)

    def test_filterset_score_bounds_exclude_rows_without_a_numeric_score(self) -> None:
        # A pending run has no result at all, and schema drift can leave `score` a string; neither may 500 or match.
        scorer = self._create_scorer_with_scores([5.0, "not-a-number"])
        ReplayObservation.objects.create(
            scanner=scorer,
            session_id="sess-pending",
            scanner_snapshot=_snapshot_for(scorer),
            triggered_by=ObservationTrigger.SCHEDULE,
        )
        resp = self.client.get(f"{self.observations_url(str(scorer.id))}?min_score=0&max_score=10")
        self.assertEqual(resp.status_code, 200, resp.json())
        self.assertEqual([r["session_id"] for r in resp.json()["results"]], ["sess-0"])

    def test_filterset_score_bounds_combine_with_ordering(self) -> None:
        # Both annotate the score off the same JSONB path; applying them together must not collide.
        scorer = self._create_scorer_with_scores([3.0, 10.0, 0.5, 7.0])
        resp = self.client.get(f"{self.observations_url(str(scorer.id))}?min_score=3&order_by=-result_score")
        self.assertEqual(resp.status_code, 200, resp.json())
        self.assertEqual([r["session_id"] for r in resp.json()["results"]], ["sess-1", "sess-3", "sess-0"])

    def test_stats_respect_score_bounds(self) -> None:
        # The scorer stats embed the filtered queryset into raw SQL, so the annotation-based
        # filter must survive that path, not just the plain list.
        scorer = self._create_scorer_with_scores([3.0, 10.0, 0.5, 7.0])
        resp = self.client.get(f"{self.observations_url(str(scorer.id))}stats/?min_score=7")
        self.assertEqual(resp.status_code, 200, resp.json())
        body = resp.json()
        self.assertEqual(body["status_counts"]["total"], 2)
        self.assertEqual(body["status_counts"]["succeeded"], 2)

    def test_order_by_scanner_version_numeric(self) -> None:
        snap_v1 = {**_snapshot_for(self.scanner), "scanner_version": 1}
        snap_v2 = {**_snapshot_for(self.scanner), "scanner_version": 2}
        snap_v10 = {**_snapshot_for(self.scanner), "scanner_version": 10}
        for idx, snap in enumerate([snap_v2, snap_v10, snap_v1]):
            ReplayObservation.objects.create(
                scanner=self.scanner,
                session_id=f"sess-{idx}",
                scanner_snapshot=snap,
                triggered_by=ObservationTrigger.SCHEDULE,
            )
        resp = self.client.get(f"{self.observations_url(str(self.scanner.id))}?order_by=scanner_version")
        sessions = [r["session_id"] for r in resp.json()["results"]]
        self.assertEqual(sessions, ["sess-2", "sess-0", "sess-1"])

    def test_filterset_tags_match_fixed_or_freeform(self) -> None:
        classifier = self._create_scanner(
            name="intent",
            scanner_type=ScannerType.CLASSIFIER,
            scanner_config={"prompt": "p", "tags": ["onboarding", "support"], "multi_label": True},
        )
        for idx, (tags, freeform) in enumerate(
            [
                (["onboarding"], []),
                (["support"], []),
                ([], ["surprise"]),
                ([], []),
            ]
        ):
            ReplayObservation.objects.create(
                scanner=classifier,
                session_id=f"sess-{idx}",
                scanner_snapshot=_snapshot_for(classifier),
                triggered_by=ObservationTrigger.SCHEDULE,
                status=ObservationStatus.SUCCEEDED,
                completed_at=timezone.now(),
                scanner_result={
                    "model_output": {
                        "scanner_type": "classifier",
                        "tags": tags,
                        "tags_freeform": freeform,
                        "reasoning": "r",
                        "confidence": 0.5,
                    },
                    "signals_count": 0,
                },
            )
        for query in ("onboarding,surprise", "Onboarding,SURPRISE"):
            resp = self.client.get(f"{self.observations_url(str(classifier.id))}?tags={query}")
            self.assertEqual(resp.status_code, 200)
            sessions = sorted(r["session_id"] for r in resp.json()["results"])
            self.assertEqual(sessions, ["sess-0", "sess-2"])

    def test_stats_scorer_summary_and_histogram(self) -> None:
        scorer = self._create_scanner(
            name="frustration",
            scanner_type=ScannerType.SCORER,
            scanner_config={"prompt": "p", "scale": {"min": 0, "max": 10}},
        )
        # Schema drift can leave `score` a string or absent; those rows must drop out, not 500 the stats.
        for idx, score in enumerate([1.0, 2.0, 3.0, 4.0, 5.0, "not-a-number", None]):
            model_output: dict[str, Any] = {"scanner_type": "scorer", "reasoning": "r", "confidence": 0.5}
            if score is not None:
                model_output["score"] = score
            ReplayObservation.objects.create(
                scanner=scorer,
                session_id=f"sess-{idx}",
                scanner_snapshot=_snapshot_for(scorer),
                triggered_by=ObservationTrigger.SCHEDULE,
                status=ObservationStatus.SUCCEEDED,
                completed_at=timezone.now(),
                scanner_result={"model_output": model_output, "signals_count": 0},
            )
        resp = self.client.get(f"{self.observations_url(str(scorer.id))}stats/")
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        summary = body["scorer"]["summary"]
        self.assertEqual(summary["count"], 5)
        self.assertEqual(summary["min"], 1.0)
        self.assertEqual(summary["max"], 5.0)
        self.assertEqual(summary["median"], 3.0)
        self.assertAlmostEqual(summary["mean"], 3.0)
        histogram = body["scorer"]["histogram"]
        self.assertEqual(sum(histogram["counts"]), 5)
        self.assertEqual(len(histogram["labels"]), len(histogram["counts"]))
        self.assertIsNone(body["monitor"])
        self.assertIsNone(body["classifier"])

    def test_stats_respects_status_filter(self) -> None:
        self._create_observation(session_id="ok", status=ObservationStatus.SUCCEEDED, completed_at=timezone.now())
        self._create_observation(
            session_id="bad",
            status=ObservationStatus.FAILED,
            error_reason="x:y",
            completed_at=timezone.now(),
        )
        resp = self.client.get(f"{self.observations_url(str(self.scanner.id))}stats/?status=failed")
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["status_counts"]["total"], 1)
        self.assertEqual(body["status_counts"]["failed"], 1)
        self.assertEqual(body["status_counts"]["succeeded"], 0)


@time_machine.travel(FROZEN_TIME, tick=False)
class TestSessionReplayObservationViewSet(_VisionAPITestCase):
    def setUp(self) -> None:
        super().setUp()
        self.scanner_a = self._create_scanner(name="scanner-a")
        self.scanner_b = self._create_scanner(name="scanner-b")

    @property
    def session_observations_url(self) -> str:
        return f"/api/environments/{self.team.id}/vision/observations/"

    def _create_observation(self, scanner: ReplayScanner, session_id: str) -> ReplayObservation:
        return ReplayObservation.objects.create(
            scanner=scanner,
            session_id=session_id,
            scanner_snapshot=_snapshot_for(scanner),
            triggered_by=ObservationTrigger.SCHEDULE,
        )

    def test_list_returns_observations_from_every_scanner_for_the_session(self) -> None:
        inline_scanner = self._create_scanner(name="one-off", origin=ScannerOrigin.INLINE, inline_key="one-off")
        self._create_observation(self.scanner_a, "sess-target")
        self._create_observation(self.scanner_b, "sess-target")
        self._create_observation(inline_scanner, "sess-target")
        self._create_observation(self.scanner_a, "sess-other")

        resp = self.client.get(f"{self.session_observations_url}?session_id=sess-target")
        self.assertEqual(resp.status_code, 200)
        results = resp.json()["results"]
        self.assertEqual(
            {r["scanner_id"] for r in results},
            {str(self.scanner_a.id), str(self.scanner_b.id), str(inline_scanner.id)},
        )
        # This endpoint feeds the dock, seekbar and sidebar, where a one-off scan used to render a
        # blank label, so the origin has to survive the trip here and not only on the scanner route.
        self.assertEqual(
            {r["scanner_id"]: r["scanner_origin"] for r in results}[str(inline_scanner.id)],
            "inline",
        )

    def test_list_requires_session_id(self) -> None:
        resp = self.client.get(self.session_observations_url)
        self.assertEqual(resp.status_code, 400)

    def test_list_excludes_other_teams(self) -> None:
        other_org = Organization.objects.create(name="other")
        other_team = Team.objects.create(organization=other_org, name="other-team")
        other_scanner = ReplayScanner.objects.create(
            team=other_team,
            name="theirs",
            scanner_type=ScannerType.MONITOR,
            scanner_config={"prompt": "p"},
            model=ScannerModel.GEMINI_3_8_FLASH,
        )
        ReplayObservation.objects.create(
            scanner=other_scanner,
            session_id="sess-target",
            scanner_snapshot=_snapshot_for(other_scanner),
            triggered_by=ObservationTrigger.SCHEDULE,
        )
        self._create_observation(self.scanner_a, "sess-target")

        resp = self.client.get(f"{self.session_observations_url}?session_id=sess-target")
        self.assertEqual(resp.status_code, 200)
        results = resp.json()["results"]
        self.assertEqual([r["scanner_id"] for r in results], [str(self.scanner_a.id)])

    def test_retrieve(self) -> None:
        observation = self._create_observation(self.scanner_a, "sess-target")
        resp = self.client.get(f"{self.session_observations_url}{observation.id}/")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["id"], str(observation.id))

    def test_retrieve_exposes_same_scanner_prev_next_neighbors(self) -> None:
        now = timezone.now()
        old = self._create_observation(self.scanner_a, "s-old")
        mid = self._create_observation(self.scanner_a, "s-mid")
        new = self._create_observation(self.scanner_a, "s-new")
        # A different scanner's observation falling between mid and new must NOT be a neighbor.
        other = self._create_observation(self.scanner_b, "s-other")
        ReplayObservation.objects.filter(pk=old.id).update(created_at=now - timedelta(minutes=2))
        ReplayObservation.objects.filter(pk=mid.id).update(created_at=now - timedelta(minutes=1))
        ReplayObservation.objects.filter(pk=new.id).update(created_at=now)
        ReplayObservation.objects.filter(pk=other.id).update(created_at=now - timedelta(seconds=30))

        body = self.client.get(f"{self.session_observations_url}{mid.id}/").json()
        self.assertEqual(body["previous_observation_id"], str(new.id))  # newer sibling
        self.assertEqual(body["next_observation_id"], str(old.id))  # older sibling

        newest = self.client.get(f"{self.session_observations_url}{new.id}/").json()
        self.assertIsNone(newest["previous_observation_id"])
        self.assertEqual(newest["next_observation_id"], str(mid.id))

        oldest = self.client.get(f"{self.session_observations_url}{old.id}/").json()
        self.assertEqual(oldest["previous_observation_id"], str(mid.id))
        self.assertIsNone(oldest["next_observation_id"])

    def test_retrieve_neighbors_break_ties_on_id_for_same_timestamp(self) -> None:
        ts = timezone.now()
        trio = [self._create_observation(self.scanner_a, f"s-tie-{i}") for i in range(3)]
        ReplayObservation.objects.filter(pk__in=[o.id for o in trio]).update(created_at=ts)
        # Identical created_at falls back to id ASC (the list's tiebreak), so the middle id's neighbors are its siblings.
        lo, mid, hi = sorted(trio, key=lambda o: o.id)
        body = self.client.get(f"{self.session_observations_url}{mid.id}/").json()
        self.assertEqual(body["previous_observation_id"], str(lo.id))
        self.assertEqual(body["next_observation_id"], str(hi.id))

    def test_retrieve_neighbors_honor_list_filters(self) -> None:
        now = timezone.now()
        old = self._create_observation(self.scanner_a, "s-old")
        failed = self._create_observation(self.scanner_a, "s-failed")
        new = self._create_observation(self.scanner_a, "s-new")
        ReplayObservation.objects.filter(pk=old.id).update(
            created_at=now - timedelta(minutes=2), status=ObservationStatus.SUCCEEDED, completed_at=now
        )
        ReplayObservation.objects.filter(pk=failed.id).update(
            created_at=now - timedelta(minutes=1),
            status=ObservationStatus.FAILED,
            completed_at=now,
            error_reason="boom",
        )
        ReplayObservation.objects.filter(pk=new.id).update(
            created_at=now, status=ObservationStatus.SUCCEEDED, completed_at=now
        )

        unfiltered = self.client.get(f"{self.session_observations_url}{new.id}/").json()
        self.assertEqual(unfiltered["next_observation_id"], str(failed.id))

        filtered = self.client.get(f"{self.session_observations_url}{new.id}/?status=succeeded").json()
        self.assertEqual(filtered["next_observation_id"], str(old.id))
        self.assertIsNone(filtered["previous_observation_id"])

    def test_retrieve_neighbors_honor_score_bounds(self) -> None:
        scorer = self._create_scanner(
            name="frustration",
            scanner_type=ScannerType.SCORER,
            scanner_config={"prompt": "p", "scale": {"min": 0, "max": 10}},
        )
        now = timezone.now()
        ids = []
        # created_at ascends with idx, so the default -created_at listing is sess-2, sess-1, sess-0.
        for idx, score in enumerate([9.0, 2.0, 8.0]):
            obs = self._create_observation(scorer, f"sess-{idx}")
            ReplayObservation.objects.filter(pk=obs.id).update(
                created_at=now - timedelta(minutes=2 - idx),
                status=ObservationStatus.SUCCEEDED,
                completed_at=now,
                scanner_result={
                    "model_output": {"scanner_type": "scorer", "score": score, "reasoning": "r", "confidence": 0.5},
                    "signals_count": 0,
                },
            )
            ids.append(obs.id)

        unfiltered = self.client.get(f"{self.session_observations_url}{ids[2]}/").json()
        self.assertEqual(unfiltered["next_observation_id"], str(ids[1]))

        # min_score=7 drops the 2.0 row, so next skips to the 9.0 row.
        filtered = self.client.get(f"{self.session_observations_url}{ids[2]}/?min_score=7").json()
        self.assertEqual(filtered["next_observation_id"], str(ids[0]))
        self.assertIsNone(filtered["previous_observation_id"])

    def test_retrieve_neighbors_honor_order_by(self) -> None:
        now = timezone.now()
        old = self._create_observation(self.scanner_a, "s-old")
        mid = self._create_observation(self.scanner_a, "s-mid")
        new = self._create_observation(self.scanner_a, "s-new")
        ReplayObservation.objects.filter(pk=old.id).update(created_at=now - timedelta(minutes=2))
        ReplayObservation.objects.filter(pk=mid.id).update(created_at=now - timedelta(minutes=1))
        ReplayObservation.objects.filter(pk=new.id).update(created_at=now)

        # Ascending created_at reverses the list, so prev/next flip relative to the default ordering.
        body = self.client.get(f"{self.session_observations_url}{mid.id}/?order_by=created_at").json()
        self.assertEqual(body["previous_observation_id"], str(old.id))
        self.assertEqual(body["next_observation_id"], str(new.id))

    def test_retrieve_neighbors_empty_when_observation_outside_filtered_set(self) -> None:
        observation = self._create_observation(self.scanner_a, "s-pending")
        self._create_observation(self.scanner_a, "s-sibling")

        body = self.client.get(f"{self.session_observations_url}{observation.id}/?status=succeeded").json()
        self.assertIsNone(body["previous_observation_id"])
        self.assertIsNone(body["next_observation_id"])


@time_machine.travel(FROZEN_TIME, tick=False)
class TestObservationSignalReportsAPI(_VisionAPITestCase):
    def test_returns_the_reports_this_observations_signals_landed_in(self) -> None:
        # Wiring guard: the endpoint must narrow the signals slice to this observation; a dropped
        # extra filter would list every report the scanner ever contributed to.
        scanner = self._create_scanner()
        observation = ReplayObservation.objects.create(
            scanner=scanner,
            session_id="sess-signal-reports",
            scanner_snapshot=_snapshot_for(scanner),
            triggered_by=ObservationTrigger.SCHEDULE,
        )
        report_id = uuid.uuid4()
        created_at = timezone.now()
        reports = [
            SignalSourceSliceReport(id=str(report_id), title="Checkout stalls", status="ready", created_at=created_at)
        ]
        with patch(
            "products.replay_vision.backend.api.observations.get_reports_for_signal_source_slice",
            return_value=reports,
        ) as mock_reports:
            response = self.client.get(
                f"/api/environments/{self.team.id}/vision/observations/{observation.id}/signal_reports/"
            )

        assert response.status_code == 200, response.json()
        assert response.json() == [
            {
                "id": str(report_id),
                "title": "Checkout stalls",
                "status": "ready",
                "created_at": created_at.isoformat().replace("+00:00", "Z"),
            }
        ]
        kwargs = mock_reports.call_args.kwargs
        assert kwargs["source_product"] == "replay_vision"
        assert kwargs["source_type"] == "scanner_finding"
        assert kwargs["extra_equals"] == {"observation_id": str(observation.id)}

    def test_denied_without_inbox_read_access(self) -> None:
        # Scopes only gate API keys, so a session member denied inbox access must not read titles here.
        scanner = self._create_scanner()
        observation = ReplayObservation.objects.create(
            scanner=scanner,
            session_id="sess-no-inbox",
            scanner_snapshot=_snapshot_for(scanner),
            triggered_by=ObservationTrigger.SCHEDULE,
        )
        with patch(
            "products.access_control.backend.facade.user_access_control.UserAccessControl.check_access_level_for_resource",
            side_effect=lambda resource, required_level=None, **_: resource != "task",
        ):
            response = self.client.get(
                f"/api/environments/{self.team.id}/vision/observations/{observation.id}/signal_reports/"
            )

        assert response.status_code == 403, response.json()

    def test_resolves_the_observation_through_a_list_filter(self) -> None:
        # Without the detail-read exemption, a filter the observation does not match 404s the reports.
        scanner = self._create_scanner()
        observation = ReplayObservation.objects.create(
            scanner=scanner,
            session_id="sess-filtered",
            scanner_snapshot=_snapshot_for(scanner),
            triggered_by=ObservationTrigger.SCHEDULE,
        )
        with patch(
            "products.replay_vision.backend.api.observations.get_reports_for_signal_source_slice",
            return_value=[],
        ):
            response = self.client.get(
                f"{self.observations_url(str(scanner.id))}{observation.id}/signal_reports/?status=succeeded"
            )

        assert response.status_code == 200, response.json()
        assert response.json() == []
