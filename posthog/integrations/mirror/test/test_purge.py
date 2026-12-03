import tempfile
from io import StringIO
from typing import Any

from posthog.test.base import BaseTest
from unittest.mock import MagicMock, patch

from django.core.management import CommandError, call_command
from django.db import OperationalError
from django.test import SimpleTestCase, override_settings

import requests
from parameterized import parameterized
from posthoganalytics import FeatureFlagResult
from prometheus_client import REGISTRY

from posthog.integrations import rollout
from posthog.integrations.backend.fake_backend import FakeBackend
from posthog.integrations.backend.service_transport import IntegrationServiceError, ServiceTransport
from posthog.integrations.mirror import purge
from posthog.integrations.mirror.purge import MAX_RETRIES, purge_integration_mirror, purge_kind
from posthog.integrations.rollout import DUAL_WRITE_FLAG, dual_write_kinds, reset_caches
from posthog.integrations.test.credentials_service_stub import CredentialsServiceStub, write_signing_key
from posthog.models import Team
from posthog.models.integration import Integration

URL = "http://credentials-service.test"
# A flag payload that makes the fake flag evaluation raise.
EVALUATION_FAILS = object()


def _stub(test: SimpleTestCase) -> CredentialsServiceStub:
    directory = tempfile.TemporaryDirectory()
    test.addCleanup(directory.cleanup)
    key_path, public_key = write_signing_key(directory.name)
    settings_override = override_settings(
        CREDENTIALS_SERVICE_URL=URL, CREDENTIALS_SERVICE_INTEGRATIONS_SIGNING_KEY_PATH=key_path
    )
    settings_override.enable()
    test.addCleanup(settings_override.disable)
    return CredentialsServiceStub(FakeBackend(), public_key)


def _copy(kind: str, owner: int) -> dict[str, Any]:
    return {"kind": kind, "owner": owner, "deleted": False}


def _runs(result: str) -> float:
    return REGISTRY.get_sample_value("integrations_mirror_purge_runs_total", {"kind": "slack", "result": result}) or 0.0


class TestPurgeKind(SimpleTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.stub = _stub(self)
        session: Any = self.stub
        self.transport = ServiceTransport(session=session)
        self.stub.mirrored = {
            **{legacy_id: _copy("slack", 1) for legacy_id in range(1, 6)},
            6: _copy("slack", 2),
            7: _copy("slack", 2),
            8: _copy("github", 1),
        }

    @parameterized.expand(
        [
            ("every_team", None, 2, {8}, 7, 4),
            ("every_team_full_last_page", None, 7, {8}, 7, 2),
            ("one_team", [2], 2, {1, 2, 3, 4, 5, 8}, 2, 2),
            ("team_with_no_copies", [3], 2, {1, 2, 3, 4, 5, 6, 7, 8}, 0, 1),
        ]
    )
    def test_pages_until_the_last_page(
        self,
        _name: str,
        team_ids: list[int] | None,
        page_size: int,
        remaining: set[int],
        purged: int,
        pages: int,
    ) -> None:
        summary = purge_kind("slack", team_ids, transport=self.transport, page_size=page_size)

        assert (summary.purged, summary.pages, summary.complete) == (purged, pages, True)
        assert set(self.stub.mirrored) == remaining
        # One cross-team token per page, scoped to the kind.
        assert [claims["ops"] for _, _, claims, _ in self.stub.calls] == [["mirror_purge"]] * pages
        assert all("owner" not in claims and claims["kinds"] == ["slack"] for _, _, claims, _ in self.stub.calls)

    def test_splits_teams_into_requests_the_service_accepts(self) -> None:
        self.stub.mirrored[9] = _copy("slack", 2500)

        summary = purge_kind("slack", [*range(1, 2501), 2500], transport=self.transport)

        assert [len(body["team_ids"]) for body in self.stub.purge_bodies] == [1000, 1000, 500]
        assert (summary.purged, summary.complete) == (8, True)
        assert set(self.stub.mirrored) == {8}

    def test_stops_at_the_page_bound(self) -> None:
        self.stub.purge_answers = [
            {"purged": 1, "legacy_ids": [cursor], "next_after_legacy_id": cursor} for cursor in range(1, 10)
        ]

        summary = purge_kind("slack", transport=self.transport, max_pages=3)

        assert (summary.purged, summary.pages, summary.complete) == (3, 3, False)
        assert len(self.stub.purge_bodies) == 3

    @parameterized.expand(
        [
            ("cursor_does_not_advance", [{"purged": 1, "legacy_ids": [5], "next_after_legacy_id": 5}] * 2),
            (
                "cursor_goes_back",
                [
                    {"purged": 1, "legacy_ids": [5], "next_after_legacy_id": 5},
                    {"purged": 1, "legacy_ids": [4], "next_after_legacy_id": 4},
                ],
            ),
            ("not_an_object", [[1, 2]]),
            ("purged_missing", [{"legacy_ids": [], "next_after_legacy_id": None}]),
            ("cursor_missing", [{"purged": 0, "legacy_ids": []}]),
            ("purged_does_not_match_ids", [{"purged": 500, "legacy_ids": [], "next_after_legacy_id": None}]),
            ("cursor_is_not_the_last_id", [{"purged": 2, "legacy_ids": [1, 2], "next_after_legacy_id": 1}]),
            ("cursor_on_an_empty_page", [{"purged": 0, "legacy_ids": [], "next_after_legacy_id": 7}]),
            ("purged_is_a_bool", [{"purged": True, "legacy_ids": [], "next_after_legacy_id": None}]),
            ("legacy_ids_not_a_list", [{"purged": 0, "legacy_ids": None, "next_after_legacy_id": None}]),
            ("legacy_id_is_a_string", [{"purged": 1, "legacy_ids": ["1"], "next_after_legacy_id": None}]),
            ("cursor_is_a_string", [{"purged": 1, "legacy_ids": [1], "next_after_legacy_id": "1"}]),
        ]
    )
    def test_refuses_a_page_it_does_not_understand(self, _name: str, answers: list[Any]) -> None:
        self.stub.purge_answers = answers

        with self.assertRaises(IntegrationServiceError) as raised:
            purge_kind("slack", transport=self.transport)

        assert raised.exception.code == "bad_response"


class TestPurgeIntegrationMirror(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.stub = _stub(self)
        session_patch = patch("posthog.integrations.backend.service_transport.internal_requests", self.stub)
        session_patch.start()
        self.addCleanup(session_patch.stop)
        conf = purge_integration_mirror._get_app().conf
        self.addCleanup(conf.__setitem__, "task_eager_propagates", conf.get("task_eager_propagates"))
        conf["task_eager_propagates"] = False

        reset_caches()
        self.addCleanup(reset_caches)
        self.flag_payloads: dict[int, Any] = {}
        self.sdk_disabled = False
        for name, value in (
            ("setup", MagicMock(side_effect=lambda: MagicMock(disabled=self.sdk_disabled))),
            ("get_feature_flag_result", MagicMock(side_effect=self._flag_result)),
            ("feature_flag_definitions", MagicMock(return_value=None)),
        ):
            patcher = patch.object(rollout.posthoganalytics, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

        self.other_team = Team.objects.create(organization=self.organization, name="other")
        rows = [
            Integration.objects.create(team=team, kind=kind, sensitive_config={"access_token": "fake"})
            for team, kind in ((self.team, "slack"), (self.other_team, "slack"), (self.team, "github"))
        ]
        self.ours, self.theirs, self.github = (row.id for row in rows)
        # A delete tombstone of a team that has no Django row of the kind.
        self.tombstone = max(self.ours, self.theirs, self.github) + 1
        self.stub.mirrored = {
            self.ours: _copy("slack", self.team.id),
            self.theirs: _copy("slack", self.other_team.id),
            self.github: _copy("github", self.team.id),
            self.tombstone: {**_copy("slack", 999_999), "deleted": True},
        }

    def _flag_result(self, _key: str, _distinct_id: str, **kwargs: Any) -> FeatureFlagResult:
        payload = self.flag_payloads.get(int(kwargs["groups"]["project"]))
        if payload is EVALUATION_FAILS:
            raise TimeoutError("flags API timed out")
        return FeatureFlagResult(
            key=DUAL_WRITE_FLAG, enabled=payload is not None, variant=None, payload=payload, reason=None
        )

    def _command(self, *args: str) -> str:
        out = StringIO()
        call_command("purge_integration_mirror", "--kind", "slack", *args, stdout=out)
        return out.getvalue()

    @parameterized.expand(
        [
            ("flag_off", {}, [], {"github"}),
            ("flag_enables_another_kind", {"ours": {"kinds": ["github"]}}, [], {"github"}),
            ("flag_on_force", {"ours": {"kinds": ["slack"]}}, ["--force"], {"github"}),
            (
                "flag_on_unselected_team",
                {"ours": {"kinds": ["slack"]}},
                ["--team", "theirs"],
                {"ours", "github", "tombstone"},
            ),
            (
                "named_team_with_flag_off",
                {"theirs": {"kinds": ["*"]}},
                ["--team", "ours"],
                {"theirs", "github", "tombstone"},
            ),
        ]
    )
    def test_command_purges_the_selected_copies(
        self, _name: str, payloads: dict[str, Any], args: list[str], remaining: set[str]
    ) -> None:
        teams = {"ours": self.team.id, "theirs": self.other_team.id}
        self.flag_payloads = {teams[name]: payload for name, payload in payloads.items()}

        self._command(*(str(teams.get(arg, arg)) for arg in args))

        legacy_ids = {"ours": self.ours, "theirs": self.theirs, "github": self.github, "tombstone": self.tombstone}
        assert set(self.stub.mirrored) == {legacy_ids[name] for name in remaining}

    @parameterized.expand(
        [
            (
                "kind_enabled",
                {"kinds": ["slack"]},
                False,
                [],
                "kind on in the rollout flag: 1. Selected teams whose flag could not be evaluated: 0.",
            ),
            (
                "every_kind_enabled",
                {"kinds": ["*"]},
                False,
                [],
                "kind on in the rollout flag: 1. Selected teams whose flag could not be evaluated: 0.",
            ),
            (
                "named_team_enabled",
                {"kinds": ["slack"]},
                False,
                ["--team", "ours"],
                "kind on in the rollout flag: 1. Selected teams whose flag could not be evaluated: 0.",
            ),
            (
                "evaluation_fails",
                EVALUATION_FAILS,
                False,
                [],
                "kind on in the rollout flag: 0. Selected teams whose flag could not be evaluated: 1.",
            ),
            (
                "sdk_disabled",
                None,
                True,
                [],
                "kind on in the rollout flag: 0. Selected teams whose flag could not be evaluated: 2.",
            ),
        ]
    )
    def test_command_refuses_unless_the_flag_is_known_off(
        self, _name: str, payload: Any, sdk_disabled: bool, args: list[str], message: str
    ) -> None:
        self.flag_payloads = {self.team.id: payload}
        self.sdk_disabled = sdk_disabled
        before = dict(self.stub.mirrored)

        with self.assertRaisesMessage(CommandError, message):
            self._command(*(str(self.team.id) if arg == "ours" else arg for arg in args))

        assert self.stub.mirrored == before
        assert self.stub.purge_bodies == []

    def test_dry_run_reports_and_enqueues_nothing(self) -> None:
        self.flag_payloads = {self.team.id: {"kinds": ["slack"]}}
        before = dict(self.stub.mirrored)

        with patch.object(purge_integration_mirror, "delay") as delay:
            output = self._command("--dry-run")

        delay.assert_not_called()
        assert self.stub.mirrored == before
        assert "Django rows of the kind: 2 in 2 teams" in output
        assert f"team {self.team.id}: 1 rows" in output
        assert f"still enables the kind for 1 teams: {self.team.id}" in output

    def test_command_reads_the_flag_past_a_cached_off_result(self) -> None:
        assert dual_write_kinds(self.team.id) == frozenset()
        self.flag_payloads = {self.team.id: {"kinds": ["slack"]}}

        with self.assertRaisesMessage(CommandError, "kind on in the rollout flag: 1."):
            self._command()

        assert self.ours in self.stub.mirrored

    @parameterized.expand([("not_forced", False), ("forced", True)])
    def test_task_checks_the_flag_again_unless_forced(self, _name: str, force: bool) -> None:
        self.flag_payloads = {self.team.id: {"kinds": ["slack"]}}

        purge_integration_mirror.apply(kwargs={"kind": "slack", "team_ids": [self.team.id], "force": force})

        assert (self.ours in self.stub.mirrored) == (not force)

    def test_task_does_nothing_without_a_service_url(self) -> None:
        before = dict(self.stub.mirrored)
        runs = _runs("unconfigured")

        with override_settings(CREDENTIALS_SERVICE_URL=""):
            purge_integration_mirror.apply(kwargs={"kind": "slack"})

        assert self.stub.mirrored == before
        assert self.stub.purge_bodies == []
        assert _runs("unconfigured") == runs + 1

    @parameterized.expand([("retries_then_purges", 0, True, "retry"), ("gives_up", MAX_RETRIES, False, "gave_up")])
    def test_task_on_a_database_failure_in_the_guard(self, _name: str, retries: int, purges: bool, result: str) -> None:
        before = dict(self.stub.mirrored)
        runs = _runs(result)
        rows = purge.django_rows_by_team("slack", None)

        with patch.object(purge, "django_rows_by_team", side_effect=[OperationalError("failover"), rows]):
            purge_integration_mirror.apply(kwargs={"kind": "slack"}, retries=retries)

        assert _runs(result) == runs + 1
        assert set(self.stub.mirrored) == ({self.github} if purges else set(before))

    @parameterized.expand([("retries_then_purges", 0, True, "retry"), ("gives_up", MAX_RETRIES, False, "gave_up")])
    def test_task_on_an_unavailable_service(self, _name: str, retries: int, purges: bool, result: str) -> None:
        before = dict(self.stub.mirrored)
        runs = _runs(result)
        # Both attempts of the first request fail.
        self.stub.failures = [requests.ConnectionError(), requests.ConnectionError()]

        purge_integration_mirror.apply(kwargs={"kind": "slack"}, retries=retries)

        assert _runs(result) == runs + 1
        assert set(self.stub.mirrored) == ({self.github} if purges else set(before))
