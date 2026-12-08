import json
import base64
import tempfile
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import time_machine
from posthog.test.base import BaseTest
from unittest.mock import patch

from django.core.management import CommandError, call_command
from django.test import SimpleTestCase, override_settings

import jwt
import requests
import structlog
from parameterized import parameterized
from prometheus_client import CollectorRegistry

from posthog.integrations.backend.fake_backend import FakeBackend
from posthog.integrations.backend.service_transport import IntegrationServiceError, ServiceTransport
from posthog.integrations.kinds_generated import IntegrationKind
from posthog.integrations.mirror.canonical import DigestParts, content_digest
from posthog.integrations.mirror.digests import MAX_DIGEST_ROWS, DigestClient, DigestPage, DigestResult
from posthog.integrations.mirror.reconcile import (
    Category,
    ReconcileReport,
    confirm_integration_kinds,
    confirm_integrations_kind,
    confirm_kind,
    django_digest,
    known_kinds,
    reconcile_enrolled_integration_kinds,
    reconcile_integration_kinds,
    reconcile_integrations_kind,
    scan_kind,
)
from posthog.integrations.mirror.snapshot import MirrorUpsert, snapshot_of
from posthog.integrations.mirror.tasks import mirror_integration_row
from posthog.integrations.rollout import ALL_KINDS
from posthog.integrations.test.credentials_service_stub import CredentialsServiceStub, write_signing_key
from posthog.models import Organization, Project, Team
from posthog.models.integration import Integration

URL = "http://credentials-service.test"
SECRET = "fake-secret-value-never-logged"
VECTORS_PATH = (
    Path(__file__).resolve().parents[4] / "services/credentials-service/tests/fixtures/content-digest-vectors.json"
)
PARTS_VECTORS = [vector for vector in json.loads(VECTORS_PATH.read_text(encoding="utf-8")) if "parts" in vector]


class MirroredDigests(DigestClient):
    """`POST /mirror/digests` of the service, over the rows that the stub stored for `PUT /mirror`."""

    def __init__(self, stub: CredentialsServiceStub) -> None:
        super().__init__()
        self.stub = stub
        self.unreadable: set[int] = set()
        self.requests: list[dict[str, Any]] = []

    def digests(
        self,
        kind: str,
        *,
        salt: bytes,
        after_legacy_id: int | None = None,
        limit: int = MAX_DIGEST_ROWS,
        legacy_ids: Sequence[int] | None = None,
    ) -> DigestPage:
        self.requests.append(
            {"after_legacy_id": after_legacy_id, "legacy_ids": None if legacy_ids is None else sorted(legacy_ids)}
        )
        rows = sorted((legacy_id, row) for legacy_id, row in self.stub.mirrored.items() if row["kind"] == kind)
        more = False
        if legacy_ids is not None:
            wanted = set(legacy_ids)
            rows = [(legacy_id, row) for legacy_id, row in rows if legacy_id in wanted]
        else:
            rows = [
                (legacy_id, row) for legacy_id, row in rows if after_legacy_id is None or legacy_id > after_legacy_id
            ]
            more = len(rows) > limit
            rows = rows[:limit]
        results = [self._result(legacy_id, row, salt) for legacy_id, row in rows]
        return DigestPage(results=results, next_after_legacy_id=results[-1].legacy_id if more else None)

    def _result(self, legacy_id: int, row: dict[str, Any], salt: bytes) -> DigestResult:
        unreadable = legacy_id in self.unreadable
        digest = None
        if not row["deleted"] and not unreadable:
            parts = DigestParts(
                config=row["config"],
                errors=row["errors"],
                external_id=row["integration_id"],
                sensitive_config=row["sensitive_config"],
                unreadable_keys=row["legacy_unreadable_keys"],
            )
            digest = content_digest(salt, parts)
        return DigestResult(
            legacy_id=legacy_id,
            team_id=row["owner"],
            kind=row["kind"],
            deleted=row["deleted"],
            source_version=row.get("source_version") or 0,
            created_by_id=row.get("created_by_id"),
            digest=digest,
            digest_error="unreadable_secret" if unreadable and not row["deleted"] else None,
        )


def _upsert(parts: dict[str, Any]) -> MirrorUpsert:
    return MirrorUpsert(
        legacy_id=1,
        kind="slack",
        source_version=1,
        integration_id=parts["external_id"],
        auth_type="oauth",
        is_source_row=False,
        config=parts["config"],
        sensitive_config=parts["sensitive_config"],
        legacy_unreadable_keys=tuple(parts["unreadable_keys"]),
        errors=parts["errors"],
        created_by_id=None,
        created_at="2026-01-01T00:00:00.000000+00:00",
    )


class TestDjangoDigest(SimpleTestCase):
    @parameterized.expand([(vector["name"], vector) for vector in PARTS_VECTORS])
    def test_matches_the_shared_vectors(self, _name: str, vector: dict[str, Any]) -> None:
        assert django_digest(_upsert(vector["parts"]), base64.b64decode(vector["salt_b64"])) == vector["digest"]


class _DigestSession:
    """A `requests.Session` look-alike for the digests route. Records each request and its token claims."""

    def __init__(self, public_key: Any, answer: Any) -> None:
        self._public_key = public_key
        self.answer = answer
        self.requests: list[tuple[str, str, dict[str, Any], dict[str, Any]]] = []

    def request(self, method: str, url: str, **kwargs: Any) -> requests.Response:
        token = kwargs["headers"]["Authorization"].removeprefix("Bearer ")
        claims = jwt.decode(token, self._public_key, algorithms=["EdDSA"], options={"verify_aud": False})
        self.requests.append((method, url, claims, kwargs["json"]))
        response = requests.Response()
        response.status_code = 200
        response._content = json.dumps(self.answer).encode()
        return response


RESULT: dict[str, Any] = {
    "legacy_id": 5,
    "team_id": 2,
    "kind": "slack",
    "deleted": False,
    "source_version": 3,
    "created_by_id": None,
    "digest": "ab" * 32,
    "digest_error": None,
}


class TestDigestClient(SimpleTestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        key_path, self.public_key = write_signing_key(directory.name)
        settings_override = override_settings(
            CREDENTIALS_SERVICE_URL=URL, CREDENTIALS_SERVICE_INTEGRATIONS_SIGNING_KEY_PATH=key_path
        )
        settings_override.enable()
        self.addCleanup(settings_override.disable)

    def _client(self, answer: Any) -> tuple[DigestClient, _DigestSession]:
        session = _DigestSession(self.public_key, answer)
        return DigestClient(ServiceTransport(session=session)), session  # type: ignore[arg-type]

    @parameterized.expand(
        [
            ("page", {"after_legacy_id": 4, "limit": 10}, {"after_legacy_id": 4, "limit": 10}),
            ("first_page", {}, {"after_legacy_id": None, "limit": MAX_DIGEST_ROWS}),
            ("legacy_ids", {"legacy_ids": [5, 9]}, {"legacy_ids": [5, 9]}),
        ]
    )
    def test_sends_a_cross_team_reconcile_request(
        self, _name: str, arguments: dict[str, Any], expected_body: dict[str, Any]
    ) -> None:
        client, session = self._client({"results": [RESULT], "next_after_legacy_id": 5})
        salt = bytes(range(32))

        page = client.digests("slack", salt=salt, **arguments)

        [(method, url, claims, body)] = session.requests
        assert (method, url) == ("POST", f"{URL}/v1/integrations/mirror/digests")
        assert (claims["ops"], claims["kinds"], "owner" in claims) == (["reconcile"], ["slack"], False)
        assert body == {"kind": "slack", "salt": base64.b64encode(salt).decode(), **expected_body}
        assert page == DigestPage(results=[DigestResult(**RESULT)], next_after_legacy_id=5)

    @parameterized.expand(
        [
            ("no_results", {"next_after_legacy_id": None}),
            ("not_an_object", ["results"]),
            ("missing_field", {"results": [{**RESULT, "team_id": None}]}),
            ("deleted_not_bool", {"results": [{**RESULT, "deleted": "no"}]}),
            ("digest_not_string", {"results": [{**RESULT, "digest": 7}]}),
        ]
    )
    def test_undocumented_answer_raises(self, _name: str, answer: Any) -> None:
        client, _ = self._client(answer)

        with self.assertRaises(IntegrationServiceError) as raised:
            client.digests("slack", salt=bytes(32))

        assert raised.exception.code == "bad_response"

    @parameterized.expand(
        [
            ("short_salt", {"salt": bytes(31)}),
            ("no_legacy_ids", {"salt": bytes(32), "legacy_ids": []}),
            ("too_many_legacy_ids", {"salt": bytes(32), "legacy_ids": list(range(MAX_DIGEST_ROWS + 1))}),
        ]
    )
    def test_refuses_arguments_the_route_rejects(self, _name: str, arguments: dict[str, Any]) -> None:
        client, session = self._client({"results": []})

        with self.assertRaises(ValueError):
            client.digests("slack", **arguments)

        assert session.requests == []


@contextmanager
def _captured_registry() -> Iterator[tuple[CollectorRegistry, Any]]:
    registry = CollectorRegistry()
    with patch("posthog.integrations.mirror.reconcile.pushed_metrics_registry") as pushed:
        pushed.return_value.__enter__.return_value = registry
        yield registry, pushed


class TestReconcile(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        key_path, public_key = write_signing_key(directory.name)
        settings_override = override_settings(
            CREDENTIALS_SERVICE_URL=URL, CREDENTIALS_SERVICE_INTEGRATIONS_SIGNING_KEY_PATH=key_path
        )
        settings_override.enable()
        self.addCleanup(settings_override.disable)
        self.stub = CredentialsServiceStub(FakeBackend(), public_key)
        session_patch = patch("posthog.integrations.backend.service_transport.internal_requests", self.stub)
        session_patch.start()
        self.addCleanup(session_patch.stop)
        self.service = MirroredDigests(self.stub)
        self.enrolled: dict[int, frozenset[str]] = {self.team.id: frozenset({"slack"})}
        rollout_patch = patch(
            "posthog.integrations.mirror.reconcile.dual_write_kinds_for_teams",
            side_effect=lambda team_ids: {team_id: self.enrolled.get(team_id, frozenset()) for team_id in team_ids},
        )
        rollout_patch.start()
        self.addCleanup(rollout_patch.stop)
        # The mirror task checks the flag again before it sends an upsert.
        task_flag_patch = patch(
            "posthog.integrations.mirror.tasks.dual_write_enabled",
            side_effect=lambda team_id, kind: bool(self.enrolled.get(team_id, frozenset()) & {kind, ALL_KINDS}),
        )
        task_flag_patch.start()
        self.addCleanup(task_flag_patch.stop)
        self.candidates: list[int] = []

    def _row(self, team: Team | None = None, **fields: Any) -> Integration:
        created = Integration.objects.create(
            team=team or self.team,
            **{"kind": "slack", "sensitive_config": {"access_token": SECRET}, "created_by": self.user, **fields},
        )
        # The database trigger sets `row_version`.
        return Integration.objects.get(id=created.id)

    def _mirror(self, row: Integration, **changes: Any) -> dict[str, Any]:
        stored = {**snapshot_of(Integration.objects.get(id=row.id)).to_body(), "owner": row.team_id, **changes}
        self.stub.mirrored[row.id] = stored
        return stored

    def _other_team(self) -> Team:
        organization = Organization.objects.create(name="Other")
        project = Project.objects.create(id=Team.objects.increment_id_sequence(), organization=organization)
        return Team.objects.create(id=project.id, project=project, organization=organization)

    def _reconcile(
        self, *, between: Callable[[], object] | None = None, page_size: int = 200, **options: Any
    ) -> ReconcileReport:
        scan = scan_kind("slack", client=self.service, page_size=page_size)
        self.candidates = scan.candidates
        if between:
            between()
        return confirm_kind("slack", scan.candidates, scan.counts, client=self.service, page_size=page_size, **options)

    @staticmethod
    def _nonzero(report: ReconcileReport) -> dict[Category, int]:
        return {category: count for category, count in report.counts.items() if count}

    def _setup(self, case: str) -> Integration:
        row = self._row(integration_id="T1", config={"team": "Example"})
        if case == "match":
            self._mirror(row)
        elif case == "service_behind":
            self._mirror(row)
            Integration.objects.filter(id=row.id).update(config={"team": "Renamed"})
        elif case == "orphan_in_service":
            self._mirror(row)
            Integration.objects.filter(id=row.id).delete()
        elif case == "deleted_in_both":
            self._mirror(row, deleted=True)
            Integration.objects.filter(id=row.id).delete()
        elif case == "content":
            self._mirror(row, sensitive_config={"access_token": "fake-stale-secret"})
        elif case == "content_external_id":
            self._mirror(row, integration_id="T2")
        elif case == "creator":
            self._mirror(row, created_by_id=None)
        elif case == "team":
            other = self._other_team()
            self.enrolled[other.id] = frozenset({"slack"})
            self._mirror(row, owner=other.id)
        elif case == "deleted_in_service":
            self._mirror(row, deleted=True)
        elif case == "service_ahead":
            self._mirror(row, source_version=row.row_version + 1)
        elif case == "digest_error":
            self._mirror(row)
            self.service.unreadable.add(row.id)
        elif case == "lossy_number":
            stored = self._mirror(row)
            Integration.objects.filter(id=row.id).update(config={"account_id": 2**53 + 1})
            stored["source_version"] = Integration.objects.get(id=row.id).row_version
        elif case == "not_enrolled":
            self.enrolled.pop(self.team.id)
        elif case == "all_kinds_enrolled":
            self.enrolled[self.team.id] = frozenset({ALL_KINDS})
        return row

    @parameterized.expand(
        [
            ("match", Category.MATCH),
            ("missing_in_service", Category.MISSING_IN_SERVICE),
            ("service_behind", Category.SERVICE_BEHIND),
            ("orphan_in_service", Category.ORPHAN_IN_SERVICE),
            ("deleted_in_both", Category.MATCH),
            ("content", Category.CONTENT),
            ("content_external_id", Category.CONTENT),
            ("creator", Category.METADATA),
            ("team", Category.METADATA),
            ("deleted_in_service", Category.METADATA),
            ("service_ahead", Category.SERVICE_AHEAD),
            ("digest_error", Category.DIGEST_ERROR),
            ("lossy_number", Category.DIGEST_ERROR),
            ("not_enrolled", Category.NOT_ENROLLED),
            ("all_kinds_enrolled", Category.MISSING_IN_SERVICE),
        ]
    )
    def test_classifies_each_row(self, case: str, category: Category) -> None:
        row = self._setup(case)

        report = self._reconcile()

        assert self._nonzero(report) == {category: 1}
        if category in (Category.MATCH, Category.NOT_ENROLLED):
            assert (report.findings, self.candidates) == ([], [])
        else:
            assert [(finding.legacy_id, finding.category) for finding in report.findings] == [(row.id, category)]
            assert self.candidates == [row.id]

    def test_confirm_pass_drops_a_mismatch_that_settles(self) -> None:
        settled = self._row()
        lasting = self._row()

        report = self._reconcile(between=lambda: self._mirror(settled))

        assert self._nonzero(report) == {Category.MATCH: 1, Category.MISSING_IN_SERVICE: 1}
        assert [finding.legacy_id for finding in report.findings] == [lasting.id]
        assert self.service.requests[-1] == {"after_legacy_id": None, "legacy_ids": [settled.id, lasting.id]}

    def test_confirm_pass_keeps_the_new_category_of_a_row_that_changed(self) -> None:
        row = self._row()
        self._mirror(row, source_version=row.row_version - 1)

        report = self._reconcile(between=lambda: self._mirror(row, created_by_id=None))

        assert [finding.category for finding in report.findings] == [Category.METADATA]

    def test_confirm_pass_counts_a_row_gone_from_both_stores_as_match(self) -> None:
        row = self._row()

        report = self._reconcile(between=lambda: Integration.objects.filter(id=row.id).delete())

        assert (self._nonzero(report), report.findings) == ({Category.MATCH: 1}, [])

    def test_pages_both_stores_in_bounded_chunks(self) -> None:
        rows = [self._row() for _ in range(8)]
        for row in [*rows[:5], *rows[6:]]:
            self._mirror(row)
        Integration.objects.filter(id=rows[1].id).delete()

        report = self._reconcile(page_size=2)

        # The third service page holds rows 4 and 6. Its Django rows come in two chunks, [4, 5] and [6].
        assert self._nonzero(report) == {
            Category.MATCH: 6,
            Category.ORPHAN_IN_SERVICE: 1,
            Category.MISSING_IN_SERVICE: 1,
        }
        assert sorted((finding.legacy_id, finding.category) for finding in report.findings) == [
            (rows[1].id, Category.ORPHAN_IN_SERVICE),
            (rows[5].id, Category.MISSING_IN_SERVICE),
        ]
        assert [request["after_legacy_id"] for request in self.service.requests[:4]] == [
            None,
            rows[1].id,
            rows[3].id,
            rows[6].id,
        ]

    def test_caps_the_candidates_of_a_run(self) -> None:
        rows = [self._row() for _ in range(3)]

        with patch("posthog.integrations.mirror.reconcile.MAX_CANDIDATES", 2):
            report = self._reconcile()

        assert self.candidates == [rows[0].id, rows[1].id]
        assert self._nonzero(report) == {Category.MISSING_IN_SERVICE: 3}
        assert [finding.legacy_id for finding in report.findings] == self.candidates

    @parameterized.expand(
        [
            ("missing_in_service", {"repair": True}, [{"origin": "repair", "force": False, "deleted": False}]),
            ("service_behind", {"repair": True}, [{"origin": "repair", "force": False, "deleted": False}]),
            ("orphan_in_service", {"repair": True}, [{"origin": "repair", "force": False, "deleted": True}]),
            ("content", {"repair": True}, []),
            ("content", {"repair": True, "force": True}, [{"origin": "repair", "force": True, "deleted": False}]),
            ("missing_in_service", {}, []),
            ("service_ahead", {"repair": True, "force": True}, []),
            ("creator", {"repair": True, "force": True}, []),
            ("digest_error", {"repair": True, "force": True}, []),
            ("not_enrolled", {"repair": True, "force": True}, []),
        ]
    )
    def test_repair_mirrors_only_repairable_rows(
        self, case: str, options: dict[str, Any], expected: list[dict[str, Any]]
    ) -> None:
        row = self._setup(case)

        report = self._reconcile(**options)

        sent = [
            {"origin": body["origin"], "force": body["force"], "deleted": sent_row["deleted"]}
            for body in self.stub.mirror_bodies
            for sent_row in body["rows"]
            if sent_row["legacy_id"] == row.id
        ]
        assert sent == expected
        assert sum(report.repairs.values()) == len(expected)
        if expected:
            self.service.requests.clear()
            assert self._nonzero(self._reconcile()) == {Category.MATCH: 1}

    def test_force_without_repair_raises(self) -> None:
        with self.assertRaises(ValueError):
            self._reconcile(force=True)

    def test_logs_ids_only(self) -> None:
        self._setup("content")

        with structlog.testing.capture_logs() as logs:
            self._reconcile()

        [mismatch] = [log for log in logs if log["event"] == "integrations_reconcile_mismatch"]
        assert set(mismatch) == {"event", "log_level", "kind", "category", "legacy_id", "team_id"}
        assert SECRET not in repr(logs) and "fake-stale-secret" not in repr(logs)

    @parameterized.expand(
        [
            ("repair", None, "repair", False),
            ("retried_repair", None, "repair", True),
            ("write", None, None, False),
            ("retried_write", "retry", None, True),
            ("retried_backfill", None, "backfill", True),
        ]
    )
    def test_mirror_task_keeps_the_origin_of_a_retried_repair(
        self, name: str, sent: str | None, origin: str | None, retried: bool
    ) -> None:
        row = self._row()
        kwargs: dict[str, Any] = {"team_id": self.team.id, "kind": "slack", "legacy_id": row.id, "deleted": False}
        if origin:
            kwargs |= {"origin": origin, "force": True}

        result = mirror_integration_row.apply(kwargs=kwargs, retries=1 if retried else 0, throw=False)

        assert result.successful(), result.traceback
        [body] = self.stub.mirror_bodies
        assert (body["origin"], body["force"]) == (sent or origin or "write", bool(origin))

    @parameterized.expand([("candidates", True, 45), ("no_candidates", False, 0)])
    def test_task_queues_the_confirm_pass_after_the_settle_delay(
        self, _name: str, missing: bool, countdown: int
    ) -> None:
        self._mirror(self._row())
        missing_row = self._row() if missing else None

        with (
            patch("posthog.integrations.mirror.reconcile.DigestClient", return_value=self.service),
            patch.object(confirm_integration_kinds, "apply_async") as confirm,
        ):
            reconcile_integration_kinds.apply(kwargs={"kinds": ["slack"], "repair": True, "settle_seconds": 45})

        assert confirm.call_args.kwargs == {
            "kwargs": {
                "scans": {"slack": {"candidates": [missing_row.id] if missing_row else [], "counts": {"match": 1}}},
                "failed": [],
                "repair": True,
                "force": False,
                "push": False,
            },
            "countdown": countdown,
        }

    def test_kinds_of_a_run_share_one_candidate_budget(self) -> None:
        self.enrolled[self.team.id] = frozenset({ALL_KINDS})
        slack_rows = [self._row() for _ in range(2)]
        self._row(kind="github")

        with (
            patch("posthog.integrations.mirror.reconcile.MAX_CANDIDATES", 2),
            patch("posthog.integrations.mirror.reconcile.DigestClient", return_value=self.service),
            patch.object(confirm_integration_kinds, "apply_async") as confirm,
        ):
            reconcile_integration_kinds.apply(kwargs={"kinds": ["slack", "github"]})

        scans = confirm.call_args.kwargs["kwargs"]["scans"]
        assert scans == {
            "slack": {"candidates": [row.id for row in slack_rows], "counts": {}},
            "github": {"candidates": [], "counts": {"missing_in_service": 1}},
        }

    @parameterized.expand([("hourly_run", True), ("command_run", False)])
    def test_one_run_pushes_a_bounded_set_of_series_into_one_group(self, _name: str, push: bool) -> None:
        self._mirror(self._row())
        self._row()
        self._mirror(self._row(kind="github"))
        self._row(team=self._other_team(), kind="github")

        with (
            _captured_registry() as (registry, pushed),
            patch("posthog.integrations.mirror.reconcile.DigestClient", return_value=self.service),
        ):
            reconcile_integration_kinds.apply(kwargs={"kinds": ["github", "slack"], "push": push})

        if not push:
            assert pushed.call_count == 0
            return
        assert [call.args for call in pushed.call_args_list] == [("integrations_mirror_reconcile",)]
        series = {
            (sample.name, tuple(sorted(sample.labels.items())), sample.value)
            for metric in registry.collect()
            for sample in metric.samples
            if sample.value
        }
        assert series == {
            ("integrations_mirror_reconcile_rows", (("category", "missing_in_service"), ("kind", "slack")), 1),
            ("integrations_mirror_reconcile_category_rows", (("category", "match"),), 2),
            ("integrations_mirror_reconcile_category_rows", (("category", "missing_in_service"),), 1),
            ("integrations_mirror_reconcile_category_rows", (("category", "not_enrolled"),), 1),
            ("integrations_mirror_reconcile_kinds", (("outcome", "reconciled"),), 2),
        }

    def test_a_failed_scan_leaves_out_only_its_kind(self) -> None:
        self._mirror(self._row())
        real_scan = scan_kind

        def scan(kind: str, **options: Any) -> Any:
            if kind == "github":
                raise IntegrationServiceError("unavailable", "down")
            return real_scan(kind, client=self.service, **options)

        with (
            _captured_registry() as (registry, _pushed),
            patch("posthog.integrations.mirror.reconcile.scan_kind", side_effect=scan),
        ):
            reconcile_integration_kinds.apply(kwargs={"kinds": ["github", "slack"], "push": True})

        def kinds(outcome: str) -> float | None:
            return registry.get_sample_value("integrations_mirror_reconcile_kinds", {"outcome": outcome})

        match = registry.get_sample_value("integrations_mirror_reconcile_category_rows", {"category": "match"})
        assert (kinds("reconciled"), kinds("failed"), match) == (1, 1, 1)

    @parameterized.expand(
        [
            ("scan", reconcile_integration_kinds, {"kinds": ["slack"]}),
            ("confirm", confirm_integration_kinds, {"scans": {"slack": {"candidates": [1], "counts": {}}}}),
        ]
    )
    def test_manual_reconcile_fails_when_the_service_fails(self, _name: str, task: Any, kwargs: dict[str, Any]) -> None:
        with (
            _captured_registry() as (_registry, pushed),
            patch("posthog.integrations.mirror.reconcile.DigestClient", return_value=self.service),
            patch.object(self.service, "digests", side_effect=IntegrationServiceError("unavailable", "down")),
        ):
            result = task.apply(kwargs=kwargs, throw=False)

        assert result.failed()
        assert "unavailable: down" in str(result.result)
        pushed.assert_not_called()

    @parameterized.expand(
        [
            ("all_scans_failed", {}, ["slack"]),
            ("all_confirms_failed", {"slack": {"candidates": [1], "counts": {}}}, []),
        ]
    )
    def test_hourly_reconcile_does_not_replace_metrics_when_all_kinds_fail(
        self, _name: str, scans: dict[str, Any], failed: list[str]
    ) -> None:
        with (
            _captured_registry() as (_registry, pushed),
            patch("posthog.integrations.mirror.reconcile.DigestClient", return_value=self.service),
            patch.object(self.service, "digests", side_effect=IntegrationServiceError("unavailable", "down")),
        ):
            result = confirm_integration_kinds.apply(
                kwargs={"scans": scans, "failed": failed, "push": True}, throw=False
            )

        assert result.failed()
        assert isinstance(result.result, RuntimeError)
        pushed.assert_not_called()

    def test_empty_enrollment_still_replaces_metrics(self) -> None:
        with _captured_registry() as (registry, pushed):
            result = reconcile_integration_kinds.apply(kwargs={"kinds": [], "push": True})

        assert result.successful(), result.traceback
        pushed.assert_called_once_with("integrations_mirror_reconcile")
        assert registry.get_sample_value("integrations_mirror_reconcile_kinds", {"outcome": "reconciled"}) == 0
        assert registry.get_sample_value("integrations_mirror_reconcile_kinds", {"outcome": "failed"}) == 0

    @parameterized.expand([("sweep_hour", 1, 1), ("other_hour", 0, None)])
    def test_wildcard_sweep_detects_a_service_only_kind(self, _name: str, hour: int, expected: int | None) -> None:
        self.enrolled[self.team.id] = frozenset({ALL_KINDS})
        self._setup("orphan_in_service")

        with (
            time_machine.travel(datetime(2026, 1, 1, hour, tzinfo=UTC), tick=False),
            patch("posthog.integrations.mirror.reconcile.flag_payload_kinds", return_value=frozenset({ALL_KINDS})),
            patch("posthog.integrations.mirror.reconcile.known_kinds", return_value=["slack", "github"]),
            patch("posthog.integrations.mirror.reconcile.DigestClient", return_value=self.service),
            _captured_registry() as (registry, pushed),
        ):
            result = reconcile_enrolled_integration_kinds.apply()

        assert result.successful(), result.traceback
        pushed.assert_called_once_with("integrations_mirror_reconcile")
        assert (
            registry.get_sample_value(
                "integrations_mirror_reconcile_rows", {"kind": "slack", "category": "orphan_in_service"}
            )
            == expected
        )

    @parameterized.expand(
        [
            ("kinds", reconcile_integration_kinds, {"kinds": ["slack"]}),
            (
                "confirm",
                confirm_integration_kinds,
                {"scans": {"slack": {"candidates": [1], "counts": {}}}, "push": True},
            ),
            ("hourly", reconcile_enrolled_integration_kinds, {}),
        ]
    )
    def test_tasks_do_nothing_without_a_service_url(self, _name: str, task: Any, kwargs: dict[str, Any]) -> None:
        self._row()

        with (
            override_settings(CREDENTIALS_SERVICE_URL=""),
            patch("posthog.integrations.mirror.reconcile.DigestClient") as client,
            patch("posthog.integrations.mirror.reconcile.pushed_metrics_registry") as pushed,
            patch.object(reconcile_integration_kinds, "delay") as queued,
        ):
            task.apply(kwargs=kwargs)

        assert (client.call_count, pushed.call_count, queued.call_count) == (0, 0, 0)

    @parameterized.expand(
        [
            ("scan", reconcile_integrations_kind, {"kind": "slack"}),
            (
                "confirm",
                confirm_integrations_kind,
                {"kind": "slack", "candidates": [1], "counts": {"match": 1}, "repair": False, "force": False},
            ),
        ]
    )
    def test_messages_of_the_per_kind_run_do_nothing(self, _name: str, task: Any, kwargs: dict[str, Any]) -> None:
        self._row()

        with (
            patch("posthog.integrations.mirror.reconcile.DigestClient") as client,
            patch("posthog.integrations.mirror.reconcile.pushed_metrics_registry") as pushed,
        ):
            result = task.apply(kwargs=kwargs)

        assert result.successful(), result.traceback
        assert (client.call_count, pushed.call_count) == (0, 0)

    @parameterized.expand(
        [
            ("definitions_not_loaded", None, ["hubspot", "slack"]),
            ("payload_kinds", [{"true": '{"kinds": ["slack", "salesforce"]}', "b": {"kinds": ["github"]}}], None),
            ("payload_all_kinds", [{"true": {"kinds": ["*"]}}], ["github", "hubspot", "linear", "salesforce", "slack"]),
            ("flag_inactive", [], []),
        ]
    )
    def test_hourly_task_reconciles_each_enrolled_kind(
        self, _name: str, payloads: list[dict[str, Any]] | None, expected: list[str] | None
    ) -> None:
        other = self._other_team()
        third = self._other_team()
        self._row(kind="slack")
        self._row(kind="github")
        self._row(team=other, kind="hubspot")
        self._row(team=third, kind="linear")
        self.enrolled[other.id] = frozenset({ALL_KINDS})
        definitions = None
        if payloads is not None:
            definitions = [
                {"key": "integrations-service-dual-write", "active": bool(payloads), "filters": {"payloads": payload}}
                for payload in payloads or [{}]
            ]
        if expected is None:
            expected = ["github", "salesforce", "slack"]

        with (
            time_machine.travel(datetime(2026, 1, 1, 3, tzinfo=UTC), tick=False),
            patch(
                "posthog.integrations.mirror.reconcile.known_kinds",
                return_value=["github", "hubspot", "linear", "salesforce", "slack"],
            ),
            patch("posthog.integrations.rollout.posthoganalytics.feature_flag_definitions", return_value=definitions),
            patch.object(reconcile_integration_kinds, "delay") as queued,
        ):
            reconcile_enrolled_integration_kinds.apply()

        queued.assert_called_once_with(kinds=expected, push=True)


class TestReconcileCommand(SimpleTestCase):
    @parameterized.expand(
        [
            ("force_without_repair", ["--force"], URL, "--force needs --repair"),
            ("negative_settle", ["--settle-seconds", "-1"], URL, "must not be negative"),
            ("no_service", [], "", "CREDENTIALS_SERVICE_URL is empty"),
        ]
    )
    def test_refuses(self, _name: str, arguments: list[str], url: str, message: str) -> None:
        with (
            override_settings(CREDENTIALS_SERVICE_URL=url),
            patch.object(reconcile_integration_kinds, "delay") as delay,
        ):
            with self.assertRaisesMessage(CommandError, message):
                call_command("reconcile_integrations_with_service", "--kind", "slack", *arguments)

        assert delay.call_count == 0

    @parameterized.expand(
        [
            ("count_only", [], {"repair": False, "force": False, "settle_seconds": 90}),
            ("repair", ["--repair"], {"repair": True, "force": False, "settle_seconds": 90}),
            (
                "forced_repair",
                ["--repair", "--force", "--settle-seconds", "0"],
                {"repair": True, "force": True, "settle_seconds": 0},
            ),
        ]
    )
    def test_enqueues_the_task(self, _name: str, arguments: list[str], expected: dict[str, Any]) -> None:
        with (
            override_settings(CREDENTIALS_SERVICE_URL=URL),
            patch.object(reconcile_integration_kinds, "delay") as delay,
        ):
            call_command("reconcile_integrations_with_service", "--kind", "slack", *arguments)

        assert delay.call_args.kwargs == {"kinds": ["slack"], **expected}

    def test_accepts_a_kind_that_a_product_registers(self) -> None:
        registered = sorted(set(known_kinds()) - {kind.value for kind in IntegrationKind})
        assert registered

        with (
            override_settings(CREDENTIALS_SERVICE_URL=URL),
            patch.object(reconcile_integration_kinds, "delay") as delay,
        ):
            call_command("reconcile_integrations_with_service", "--kind", registered[0])

        assert delay.call_args.kwargs["kinds"] == [registered[0]]
