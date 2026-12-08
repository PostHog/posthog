import datetime as dt
from typing import Any

from unittest.mock import MagicMock, patch

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from parameterized import parameterized

from posthog.constants import AvailableFeature
from posthog.models import OrganizationMembership, PersonalAPIKey, User
from posthog.models.utils import generate_random_token_personal, hash_key_value

from products.access_control.backend.models.access_control import AccessControl
from products.exports.backend.models.exported_asset import ExportedAsset
from products.replay_vision.backend.models.replay_observation import ReplayObservation
from products.replay_vision.backend.models.replay_observation_media import ReplayObservationMedia
from products.replay_vision.backend.models.replay_scanner import (
    ReplayScanner,
    ScannerDisabledReason,
    ScannerType,
    SweepPauseReason,
)
from products.replay_vision.backend.models.replay_scanner_sweep_state import ReplayScannerSweepState
from products.replay_vision.backend.tests.helpers import (
    _VisionAPITestCase,
    create_experiment,
    make_observation,
    mark_edited_and_swept,
    snapshot_for,
    update_experiment,
)
from products.session_replay.backend.models.session_recording import SessionRecording


class _AccessControlTestCase(_VisionAPITestCase):
    def setUp(self) -> None:
        super().setUp()
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
        ]
        self.organization.save()
        self.other_user = User.objects.create_and_join(self.organization, "other@posthog.com", "testtest")

    def _set_resource_default(self, resource: str, access_level: str) -> None:
        AccessControl.objects.update_or_create(
            team=self.team,
            resource=resource,
            resource_id=None,
            organization_member=None,
            role=None,
            defaults={"access_level": access_level},
        )

    def _grant_object_access(self, user: User, resource: str, resource_id: str, access_level: str) -> None:
        membership = OrganizationMembership.objects.get(user=user, organization=self.organization)
        AccessControl.objects.create(
            team=self.team,
            resource=resource,
            resource_id=resource_id,
            access_level=access_level,
            organization_member=membership,
        )

    def _personal_api_key(self, user: User, scopes: list[str]) -> str:
        value = generate_random_token_personal()
        PersonalAPIKey.objects.create(label="ac-test", user=user, secure_value=hash_key_value(value), scopes=scopes)
        return value


class TestReplayScannerAccessControl(_AccessControlTestCase):
    def test_resource_default_none_blocks_list_and_retrieve(self) -> None:
        scanner = self._create_scanner()
        self._set_resource_default("replay_scanner", "none")

        self.client.force_login(self.other_user)
        list_resp = self.client.get(self.scanners_url)
        self.assertEqual(list_resp.status_code, 403, list_resp.json())

        retrieve_resp = self.client.get(f"{self.scanners_url}{scanner.id}/")
        self.assertEqual(retrieve_resp.status_code, 403, retrieve_resp.json())

    def test_viewer_access_cannot_create_or_update_scanner(self) -> None:
        scanner = self._create_scanner()
        self._set_resource_default("replay_scanner", "viewer")

        self.client.force_login(self.other_user)
        create_resp = self.client.post(
            self.scanners_url,
            data={
                "name": "viewer-created",
                "scanner_type": "monitor",
                "scanner_config": {"prompt": "well?"},
                "model": "gemini-3-flash",
            },
            format="json",
        )
        self.assertEqual(create_resp.status_code, 403, create_resp.json())

        update_resp = self.client.patch(f"{self.scanners_url}{scanner.id}/", data={"name": "renamed"}, format="json")
        self.assertEqual(update_resp.status_code, 403, update_resp.json())

    def test_object_level_grant_overrides_resource_default_none(self) -> None:
        allowed_scanner = self._create_scanner(name="allowed")
        blocked_scanner = self._create_scanner(name="blocked")
        self._set_resource_default("replay_scanner", "none")
        self._grant_object_access(self.other_user, "replay_scanner", str(allowed_scanner.id), "viewer")

        self.client.force_login(self.other_user)
        allowed_resp = self.client.get(f"{self.scanners_url}{allowed_scanner.id}/")
        self.assertEqual(allowed_resp.status_code, 200, allowed_resp.json())

        blocked_resp = self.client.get(f"{self.scanners_url}{blocked_scanner.id}/")
        self.assertEqual(blocked_resp.status_code, 403, blocked_resp.json())

        make_observation(allowed_scanner, session_id="granted-sess")
        observations_url = self.observations_url(str(allowed_scanner.id))
        observations_resp = self.client.get(observations_url)
        self.assertEqual(observations_resp.status_code, 200, observations_resp.json())
        self.assertEqual([o["session_id"] for o in observations_resp.json()["results"]], ["granted-sess"])

        stats_resp = self.client.get(f"{observations_url}stats/")
        self.assertEqual(stats_resp.status_code, 200, stats_resp.json())
        self.assertEqual(stats_resp.json()["status_counts"]["total"], 1)

    def test_user_access_level_exposed_on_scanner(self) -> None:
        scanner = self._create_scanner()
        self._set_resource_default("replay_scanner", "viewer")

        self.client.force_login(self.other_user)
        resp = self.client.get(f"{self.scanners_url}{scanner.id}/")
        self.assertEqual(resp.status_code, 200, resp.json())
        self.assertEqual(resp.json()["user_access_level"], "viewer")

    def test_access_controls_endpoint_requires_access_control_scope(self) -> None:
        # Regression guard: ReplayScannerViewSet overrides dangerously_get_required_scopes for its
        # own config actions — it must still fall through to AccessControlViewSetMixin's scope
        # requirements for access_controls/resource_access_controls, or personal-API-key callers
        # would bypass the access_control:read/write scope check entirely.
        scanner = self._create_scanner()
        read_key = self._personal_api_key(self.user, ["replay_scanner:read", "session_recording:read"])
        ac_key = self._personal_api_key(
            self.user, ["replay_scanner:read", "session_recording:read", "access_control:read"]
        )

        denied = self.client.get(
            f"{self.scanners_url}{scanner.id}/access_controls/", HTTP_AUTHORIZATION=f"Bearer {read_key}"
        )
        self.assertEqual(denied.status_code, 403, denied.json())

        allowed = self.client.get(
            f"{self.scanners_url}{scanner.id}/access_controls/", HTTP_AUTHORIZATION=f"Bearer {ac_key}"
        )
        self.assertEqual(allowed.status_code, 200, allowed.json())

    @patch("products.replay_vision.backend.scan_trigger.sync_connect")
    @patch("products.replay_vision.backend.scan_trigger.async_to_sync")
    def test_bulk_observe_requires_replay_scanner_editor_level(
        self, mock_async_to_sync: MagicMock, mock_sync_connect: MagicMock
    ) -> None:
        # bulk_observe is a newer write action alongside observe/create/update/destroy — this guards
        # against it silently losing RBAC coverage (e.g. an incomplete scope_object_write_actions entry)
        # the way observe's object-level check protects that action.
        mock_sync_connect.return_value = MagicMock()
        mock_async_to_sync.return_value = MagicMock()
        scanner = self._create_scanner()
        self._set_resource_default("replay_scanner", "viewer")
        bulk_url = f"{self.scanners_url}{scanner.id}/bulk_observe/"

        self.client.force_login(self.other_user)
        denied = self.client.post(bulk_url, data={"session_ids": ["s1"]}, format="json")
        self.assertEqual(denied.status_code, 403, denied.json())

        self._grant_object_access(self.other_user, "replay_scanner", str(scanner.id), "editor")
        allowed = self.client.post(bulk_url, data={"session_ids": ["s1"]}, format="json")
        self.assertEqual(allowed.status_code, 202, allowed.json())

    @patch("products.replay_vision.backend.scan_trigger.sync_connect")
    @patch("products.replay_vision.backend.scan_trigger.async_to_sync")
    def test_inline_scan_requires_resource_level_editor(
        self, mock_async_to_sync: MagicMock, mock_sync_connect: MagicMock
    ) -> None:
        # inline_scan takes no scanner id, so an object-level grant can't narrow it the way it does for
        # bulk_observe above. Without a resource-level check, editor on any one scanner would let a
        # user run arbitrary configs and spend the org's credits.
        mock_sync_connect.return_value = MagicMock()
        mock_async_to_sync.return_value = MagicMock()
        scanner = self._create_scanner()
        self._set_resource_default("replay_scanner", "viewer")
        inline_url = f"{self.scanners_url}inline_scan/"
        body = {"session_ids": ["s1"], "prompt": "did the user rage click?"}

        self.client.force_login(self.other_user)
        self.assertEqual(self.client.post(inline_url, data=body, format="json").status_code, 403)

        # Editor on one specific scanner is what gets bulk_observe through; it must not be enough here.
        self._grant_object_access(self.other_user, "replay_scanner", str(scanner.id), "editor")
        self.assertEqual(self.client.post(inline_url, data=body, format="json").status_code, 403)

        self._set_resource_default("replay_scanner", "editor")
        self.assertEqual(self.client.post(inline_url, data=body, format="json").status_code, 202)

    @parameterized.expand(
        [
            ("create", "session_recording", "post", "", "Configuring a Replay Vision scanner"),
            ("observe", "session_recording", "post", "{id}/observe/", "Triggering an on-demand observation"),
            ("impact", "session_recording", "get", "{id}/impact/", "Reading scanner impact"),
            ("estimate", "session_recording", "post", "estimate/", "Estimating scanner volume"),
            ("highlight_feed", "session_recording", "get", "highlight_feed/", "Reading replay observations"),
            ("self_driving_stats", "task", "get", "{id}/self_driving_stats/", "Reading self-driving stats"),
            ("affected_cohort", "cohort", "post", "{id}/affected_cohort/", "Saving an affected cohort requires cohort"),
            (
                "create_dashboard",
                "dashboard",
                "post",
                "{id}/create_dashboard/",
                "Creating a scanner dashboard requires dashboard",
            ),
        ]
    )
    def test_actions_deny_a_member_without_the_resource_they_expose(
        self, _name: str, resource: str, method: str, path: str, detail: str
    ) -> None:
        scanner = self._create_scanner()
        self._set_resource_default(resource, "none")
        self.client.force_login(self.other_user)

        resp = getattr(self.client, method)(f"{self.scanners_url}{path.format(id=scanner.id)}", {}, format="json")

        self.assertEqual(resp.status_code, 403, resp.json())
        self.assertIn(detail, resp.json()["detail"])

    @parameterized.expand([("session",), ("personal_api_key",)])
    def test_every_principal_of_the_viewset_gets_its_own_access(self, principal: str) -> None:
        self._create_scanner(name="visible")
        hidden = self._create_scanner(name="hidden")
        self._grant_object_access(self.other_user, "replay_scanner", str(hidden.id), "none")
        if principal == "session":
            self.client.force_login(self.other_user)
        else:
            key = self._personal_api_key(self.other_user, ["replay_scanner:read", "session_recording:read"])
            self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {key}")

        stats = self.client.get(f"{self.scanners_url}stats/")
        self.assertEqual(stats.status_code, 200, stats.json())
        self.assertEqual(stats.json()["total"], 1)
        allowed = self.client.get(f"{self.scanners_url}highlight_feed/")
        self.assertEqual(allowed.status_code, 200, allowed.json())

        self._set_resource_default("session_recording", "none")
        denied = self.client.get(f"{self.scanners_url}highlight_feed/")
        self.assertEqual(denied.status_code, 403, denied.json())

    def test_estimate_treats_denied_scanner_as_not_found(self) -> None:
        # A scanner_id the caller can't view must be rejected the same way as one that doesn't exist —
        # otherwise comparing responses (with/without the id) leaks whether it exists and its credit usage.
        # A resource-wide "none" default would block the whole `estimate` action at the permission layer
        # before this object-level check ever runs, so deny only this one scanner instead.
        blocked_scanner = self._create_scanner(name="blocked")
        self._grant_object_access(self.other_user, "replay_scanner", str(blocked_scanner.id), "none")

        self.client.force_login(self.other_user)
        resp = self.client.post(
            f"{self.scanners_url}estimate/", data={"scanner_id": str(blocked_scanner.id)}, format="json"
        )
        self.assertEqual(resp.status_code, 400, resp.json())
        self.assertEqual(resp.json()["attr"], "scanner_id")

    def test_backfills_inherit_scanner_object_rbac(self) -> None:
        scanner = self._create_scanner()
        self._set_resource_default("replay_scanner", "none")
        self.client.force_login(self.other_user)
        url = f"{self.scanners_url}{scanner.id}/backfills/"
        self.assertEqual(self.client.get(url).status_code, 403)
        window = {"window_start": "2026-01-01T00:00:00Z", "window_end": "2026-02-01T00:00:00Z"}
        self.assertEqual(self.client.post(f"{url}estimate/", window, format="json").status_code, 403)
        self.assertEqual(self.client.post(url, window, format="json").status_code, 403)

    def _create_experiment_scoped_scanner(self, name: str, experiment_id: int, location: str) -> ReplayScanner:
        # The two places a scanner's experiment scope can live: the legacy column on the four
        # original types, and scanner_config on the experiment type.
        if location == "column":
            return self._create_scanner(name=name, experiment_targeting={"experiment_id": experiment_id})
        return self._create_scanner(
            name=name,
            scanner_type=ScannerType.EXPERIMENT,
            scanner_config={"prompt": "p", "experiment_id": experiment_id},
        )

    def test_experiment_targeting_rejects_an_experiment_the_caller_cannot_view(self) -> None:
        # A scanner-editor without experiment access must not be able to confirm an experiment's
        # existence via the targeting validation response; a denied experiment reads as not-found.
        experiment = create_experiment(self.team, "denied-flag")
        self._set_resource_default("experiment", "none")
        self._grant_object_access(self.other_user, "experiment", str(experiment.id), "none")

        self.client.force_login(self.other_user)
        resp = self.client.post(
            self.scanners_url,
            data={
                "name": "targeting-denied",
                "scanner_type": "monitor",
                "scanner_config": {"prompt": "p"},
                "model": "gemini-3.8-flash",
                "experiment_targeting": {
                    "experiment_id": experiment.id,
                },
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 400, resp.json())
        self.assertEqual(resp.json()["attr"], "experiment_targeting")

    @parameterized.expand(
        [
            ("paused", {"enabled": True}, SweepPauseReason.EXPERIMENT_NOT_RUNNING),
            ("paused", {"enabled": True}, SweepPauseReason.CREDIT_LIMIT),
            ("off", {"enabled": False, "disabled_reason": ScannerDisabledReason.EXPERIMENT_DELETED}, ""),
            ("running", {"enabled": True}, ""),
        ]
    )
    def test_experiment_targeting_hidden_from_a_viewer_without_experiment_access(
        self, status: str, state: dict[str, Any], pause_reason: str
    ) -> None:
        # A scanner is viewable at a coarser grain than its targeted experiment; a viewer who can't
        # access the experiment must not learn its id or variants from the scanner payload.
        experiment = create_experiment(self.team, "hidden-flag", created_by=self.user)
        targeting = {"experiment_id": experiment.id, "variant": "test"}
        scanner = self._create_scanner(name="targeted", experiment_targeting=targeting)
        # Swept since an edit a day ago and matched after it, so only a viewer shown no observations would read `no_matches`.
        ReplayObservation.objects.create(scanner=scanner, session_id="matched", scanner_snapshot=snapshot_for(scanner))
        mark_edited_and_swept(scanner)
        ReplayScanner.objects.filter(id=scanner.id).update(**state)
        ReplayScannerSweepState.objects.unscoped().filter(pk=scanner.pk).update(
            sweep_paused_until=timezone.now() + dt.timedelta(hours=1) if pause_reason else None,
            sweep_pause_reason=pause_reason,
        )
        self._set_resource_default("replay_scanner", "viewer")
        self._set_resource_default("experiment", "none")
        self._grant_object_access(self.other_user, "experiment", str(experiment.id), "none")
        self.team.session_recording_opt_in = True
        self.team.save()

        with patch(
            "products.replay_vision.backend.api.scanners.scanner_serializer.has_recent_recordings", return_value=True
        ):
            self.client.force_login(self.other_user)
            resp = self.client.get(f"{self.scanners_url}{scanner.id}/")
            self.assertEqual(resp.status_code, 200, resp.json())
            self.assertIsNone(resp.json()["experiment_targeting"])
            self.assertEqual(
                (resp.json()["status"], resp.json()["status_reason"], resp.json()["disabled_reason"]),
                (status, None, None),
            )

            # The creator, who can view the experiment, still sees it.
            self.client.force_login(self.user)
            resp = self.client.get(f"{self.scanners_url}{scanner.id}/")
            self.assertEqual(resp.json()["experiment_targeting"], targeting)
            self.assertEqual(
                (resp.json()["status"], resp.json()["status_reason"], resp.json()["disabled_reason"]),
                (status, pause_reason or state.get("disabled_reason"), state.get("disabled_reason")),
            )

    @parameterized.expand([("column",), ("config",)])
    def test_list_hides_only_the_experiments_the_viewer_cannot_access(self, location: str) -> None:
        allowed = create_experiment(self.team, "allowed-flag", created_by=self.user)
        denied = create_experiment(self.team, "denied-flag", created_by=self.user)
        self._create_experiment_scoped_scanner("allowed", allowed.id, location)
        self._create_experiment_scoped_scanner("denied", denied.id, location)
        self._set_resource_default("replay_scanner", "viewer")
        self._grant_object_access(self.other_user, "experiment", str(denied.id), "none")

        self.client.force_login(self.other_user)
        resp = self.client.get(self.scanners_url)
        self.assertEqual(resp.status_code, 200, resp.json())
        rows = {row["name"]: row for row in resp.json()["results"]}

        def shown_experiment_id(row: dict) -> int | None:
            if location == "column":
                return (row["experiment_targeting"] or {}).get("experiment_id")
            return row["scanner_config"].get("experiment_id")

        self.assertEqual(shown_experiment_id(rows["allowed"]), allowed.id)
        self.assertIsNone(shown_experiment_id(rows["denied"]))

    def test_save_by_a_viewer_denied_the_experiment_keeps_the_targeting(self) -> None:
        # The API redacts experiment_targeting to null for such an editor, and the editor form
        # writes the whole object back on save. Without the write-side guard, renaming the scanner
        # would silently clear targeting the caller can't even see.
        experiment = create_experiment(self.team, "hidden-flag", created_by=self.user)
        targeting = {"experiment_id": experiment.id, "variant": "test"}
        scanner = self._create_scanner(name="targeted", experiment_targeting=targeting)
        self._set_resource_default("replay_scanner", "editor")
        self._set_resource_default("experiment", "none")
        self._grant_object_access(self.other_user, "experiment", str(experiment.id), "none")

        self.client.force_login(self.other_user)
        resp = self.client.patch(
            f"{self.scanners_url}{scanner.id}/",
            data={"name": "renamed", "experiment_targeting": None},
            format="json",
        )
        self.assertEqual(resp.status_code, 200, resp.json())
        scanner.refresh_from_db()
        self.assertEqual(scanner.experiment_targeting, targeting)

        # The creator, who can view the experiment, can still clear it explicitly.
        self.client.force_login(self.user)
        resp = self.client.patch(
            f"{self.scanners_url}{scanner.id}/", data={"experiment_targeting": None}, format="json"
        )
        self.assertEqual(resp.status_code, 200, resp.json())
        scanner.refresh_from_db()
        self.assertIsNone(scanner.experiment_targeting)

    def test_experiment_scanner_create_rejects_a_denied_experiment(self) -> None:
        # The experiment type keeps its scope in scanner_config, a write path the
        # experiment_targeting field's access check never sees; the config path must gate the same way.
        experiment = create_experiment(self.team, "denied-flag", launched=True, variants=["control", "test"])
        self._set_resource_default("experiment", "none")
        self._grant_object_access(self.other_user, "experiment", str(experiment.id), "none")

        self.client.force_login(self.other_user)
        resp = self.client.post(
            self.scanners_url,
            data={
                "name": "config-denied",
                "scanner_type": "experiment",
                "scanner_config": {"prompt": "p", "experiment_id": experiment.id},
                "model": "gemini-3.8-flash",
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 400, resp.json())
        self.assertEqual(resp.json()["attr"], "scanner_config")

    def test_experiment_scanner_config_is_partially_hidden_from_a_denied_viewer(self) -> None:
        # Only the experiment keys are hidden, so the rest of the config (prompt, length) stays
        # readable; hiding the whole config would break the editor for a scanner-level viewer.
        experiment = create_experiment(self.team, "hidden-flag", created_by=self.user)
        config = {"prompt": "p", "experiment_id": experiment.id, "variants": ["test"]}
        scanner = self._create_scanner(name="config-scoped", scanner_type=ScannerType.EXPERIMENT, scanner_config=config)
        self._set_resource_default("replay_scanner", "viewer")
        self._set_resource_default("experiment", "none")
        self._grant_object_access(self.other_user, "experiment", str(experiment.id), "none")

        self.client.force_login(self.other_user)
        resp = self.client.get(f"{self.scanners_url}{scanner.id}/")
        self.assertEqual(resp.status_code, 200, resp.json())
        self.assertEqual(resp.json()["scanner_config"], {"prompt": "p"})

        # The creator, who can view the experiment, still sees the whole config.
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(f"{self.scanners_url}{scanner.id}/").json()["scanner_config"], config)

    def test_config_writes_by_an_editor_denied_the_experiment_read_as_not_found(self) -> None:
        # The scan injects the experiment's own description into the prompt, so a prompt written by
        # a caller who can't view the experiment could instruct the model to copy that private text
        # into output on the team-visible $recording_observed event. A viewing editor stays the
        # control: the redacted round-trip (scope keys omitted) still restores the stored scope.
        experiment = create_experiment(self.team, "hidden-flag", created_by=self.user)
        config = {"prompt": "p", "experiment_id": experiment.id, "variants": ["test"]}
        scanner = self._create_scanner(name="config-scoped", scanner_type=ScannerType.EXPERIMENT, scanner_config=config)
        self._set_resource_default("replay_scanner", "editor")
        self._set_resource_default("experiment", "none")
        self._grant_object_access(self.other_user, "experiment", str(experiment.id), "none")

        self.client.force_login(self.other_user)
        resp = self.client.patch(
            f"{self.scanners_url}{scanner.id}/",
            data={"scanner_config": {"prompt": "sharper prompt"}},
            format="json",
        )
        self.assertEqual(resp.status_code, 400, resp.json())
        self.assertIn("Experiment not found", str(resp.json()))
        scanner.refresh_from_db()
        self.assertEqual(scanner.scanner_config, config)

        # The creator can view the experiment, so their redacted-shape save restores the scope.
        self.client.force_login(self.user)
        resp = self.client.patch(
            f"{self.scanners_url}{scanner.id}/",
            data={"scanner_config": {"prompt": "sharper prompt", "variants": ["test"]}},
            format="json",
        )
        self.assertEqual(resp.status_code, 200, resp.json())
        scanner.refresh_from_db()
        self.assertEqual(
            scanner.scanner_config,
            {"prompt": "sharper prompt", "experiment_id": experiment.id, "variants": ["test"]},
        )

    def test_explicit_scope_from_a_denied_editor_never_confirms_the_hidden_values(self) -> None:
        # The mismatch error ("fixed after creation") differing from the match path would let a
        # denied editor enumerate the redacted experiment id (or variants) by probing PATCHes, so
        # every explicit scope key must get the identical not-found answer.
        experiment = create_experiment(self.team, "hidden-flag", created_by=self.user)
        config = {"prompt": "p", "experiment_id": experiment.id, "variants": ["test"]}
        scanner = self._create_scanner(name="probe-target", scanner_type=ScannerType.EXPERIMENT, scanner_config=config)
        self._set_resource_default("replay_scanner", "editor")
        self._set_resource_default("experiment", "none")
        self._grant_object_access(self.other_user, "experiment", str(experiment.id), "none")

        self.client.force_login(self.other_user)
        probes = [
            {"prompt": "p", "experiment_id": experiment.id},
            {"prompt": "p", "experiment_id": experiment.id + 1},
            {"prompt": "p", "variants": ["test"]},
        ]
        bodies = []
        for probe in probes:
            resp = self.client.patch(f"{self.scanners_url}{scanner.id}/", data={"scanner_config": probe}, format="json")
            self.assertEqual(resp.status_code, 400, resp.json())
            bodies.append(resp.json())
        self.assertEqual(len({str(b) for b in bodies}), 1)
        scanner.refresh_from_db()
        self.assertEqual(scanner.scanner_config, config)

    def test_estimate_treats_a_denied_experiment_targeting_as_not_found(self) -> None:
        # The query runner's own access check answers a denied experiment with a 403, which would
        # confirm the hidden id exists; the endpoint must answer 400 not-found, like the scanner
        # write path does.
        experiment = create_experiment(self.team, "hidden-flag")
        self._set_resource_default("experiment", "none")
        self._grant_object_access(self.other_user, "experiment", str(experiment.id), "none")

        self.client.force_login(self.other_user)
        resp = self.client.post(
            f"{self.scanners_url}estimate/",
            data={"experiment_targeting": {"experiment_id": experiment.id}},
            format="json",
        )
        self.assertEqual(resp.status_code, 400, resp.json())
        self.assertEqual(resp.json()["attr"], "experiment_targeting")

    @parameterized.expand([("column",), ("config",)])
    def test_experiment_id_filter_returns_no_matches_for_an_inaccessible_experiment(self, location: str) -> None:
        # Guards the ?experiment_id= disclosure: a scanner-viewer who can't access the experiment must
        # not confirm a scanner targets it via the filter's match count. Distinct code path from the
        # serializer redaction above — the scanner is hidden from the list entirely, not just nulled.
        experiment = create_experiment(self.team, "hidden-flag", created_by=self.user)
        self._create_experiment_scoped_scanner("targeted", experiment.id, location)
        self._set_resource_default("replay_scanner", "viewer")
        self._set_resource_default("experiment", "none")
        self._grant_object_access(self.other_user, "experiment", str(experiment.id), "none")

        self.client.force_login(self.other_user)
        resp = self.client.get(f"{self.scanners_url}?experiment_id={experiment.id}")
        self.assertEqual(resp.status_code, 200, resp.json())
        self.assertEqual(resp.json()["results"], [])

        # The creator, who can view the experiment, gets the match.
        self.client.force_login(self.user)
        resp = self.client.get(f"{self.scanners_url}?experiment_id={experiment.id}")
        self.assertEqual([s["name"] for s in resp.json()["results"]], ["targeted"])

    def test_experiment_id_filter_resolves_the_current_project_alias(self) -> None:
        # The filter must resolve @current the way the viewset does, not pass the literal string to
        # the DB lookup (which 500s). The user's current team is set by the test harness.
        experiment = create_experiment(self.team, "aliased-flag")
        targeting = {"experiment_id": experiment.id}
        self._create_scanner(name="targeted", experiment_targeting=targeting)

        resp = self.client.get(f"/api/environments/@current/vision/scanners/?experiment_id={experiment.id}")
        self.assertEqual(resp.status_code, 200, resp.json())
        self.assertEqual([s["name"] for s in resp.json()["results"]], ["targeted"])

    @parameterized.expand([("column",), ("config",)])
    def test_observations_of_a_denied_experiment_scanner_read_as_not_found(self, location: str) -> None:
        # An experiment scanner's observations are the experiment's exposed sessions, so scanner +
        # session_recording access is not enough to read them: a caller denied the experiment must
        # not learn which sessions and people were exposed. Reads as not-found, not 403, matching
        # the targeting redaction. A non-targeted scanner the same caller can read is the control.
        experiment = create_experiment(self.team, "hidden-flag")
        self._set_resource_default("replay_scanner", "editor")
        self._set_resource_default("session_recording", "editor")
        self._set_resource_default("experiment", "none")
        self._grant_object_access(self.other_user, "experiment", str(experiment.id), "none")
        targeted = self._create_experiment_scoped_scanner("targeted", experiment.id, location)
        plain = self._create_scanner(name="plain")
        # Observations carry the scanner's snapshot, so their experiment targeting is recorded on the row.
        ReplayObservation.objects.create(
            scanner=targeted, session_id="exposed-sess", scanner_snapshot=snapshot_for(targeted)
        )
        ReplayObservation.objects.create(scanner=plain, session_id="plain-sess", scanner_snapshot=snapshot_for(plain))

        self.client.force_login(self.other_user)
        targeted_url = self.observations_url(str(targeted.id))
        self.assertEqual(self.client.get(targeted_url).status_code, 404)
        self.assertEqual(self.client.get(f"{targeted_url}stats/").status_code, 404)

        # Same access, non-targeted scanner: the experiment gate must not have widened to a blanket block.
        plain_resp = self.client.get(self.observations_url(str(plain.id)))
        self.assertEqual(plain_resp.status_code, 200, plain_resp.json())
        self.assertEqual([o["session_id"] for o in plain_resp.json()["results"]], ["plain-sess"])

        # The session-wide dock endpoint drops the exposed session but keeps the readable one.
        dock_url = f"/api/environments/{self.team.id}/vision/observations/"
        dock_resp = self.client.get(f"{dock_url}?session_id=exposed-sess")
        self.assertEqual(dock_resp.status_code, 200, dock_resp.json())
        self.assertEqual(dock_resp.json()["results"], [])

    def test_backfills_of_a_denied_experiment_scanner_read_as_not_found(self) -> None:
        # The backfill window clamp reads the experiment's end date, so a denied caller who got past the
        # scanner lookup could binary-search that date from the error a window start before or after it
        # returns. Both sides of the end must answer the same not-found.
        experiment = create_experiment(self.team, "hidden-flag", launched=True)
        ended_at = timezone.now() - dt.timedelta(days=3)
        update_experiment(experiment, end_date=ended_at)
        self._set_resource_default("replay_scanner", "editor")
        self._set_resource_default("session_recording", "editor")
        self._set_resource_default("experiment", "none")
        self._grant_object_access(self.other_user, "experiment", str(experiment.id), "none")
        targeted = self._create_experiment_scoped_scanner("targeted", experiment.id, "config")
        plain = self._create_scanner(name="plain")

        self.client.force_login(self.other_user)
        targeted_url = f"{self.scanners_url}{targeted.id}/backfills/"
        self.assertEqual(self.client.get(targeted_url).status_code, 404)
        for window_start in (ended_at - dt.timedelta(days=1), ended_at + dt.timedelta(days=1)):
            body = {"window_start": window_start.isoformat(), "window_end": timezone.now().isoformat()}
            resp = self.client.post(f"{targeted_url}estimate/", body, format="json")
            self.assertEqual(resp.status_code, 404, resp.json())

        # Same access, non-targeted scanner: the experiment gate must not have widened to a blanket block.
        plain_resp = self.client.get(f"{self.scanners_url}{plain.id}/backfills/")
        self.assertEqual(plain_resp.status_code, 200, plain_resp.json())

    def test_variants_of_a_denied_experiment_scanner_read_as_not_found(self) -> None:
        # The variants readout counts the experiment's exposed people per variant and quotes their
        # summaries, so a caller denied the experiment must not reach it through the scanner alone.
        experiment = create_experiment(
            self.team, "hidden-flag", created_by=self.user, launched=True, variants=["control", "test"]
        )
        self._set_resource_default("replay_scanner", "editor")
        self._set_resource_default("session_recording", "editor")
        self._set_resource_default("experiment", "none")
        self._grant_object_access(self.other_user, "experiment", str(experiment.id), "none")
        targeted = self._create_experiment_scoped_scanner("targeted", experiment.id, "config")

        self.client.force_login(self.other_user)
        self.assertEqual(self.client.get(f"{self.scanners_url}{targeted.id}/variants/").status_code, 404)

        # The experiment's creator reads it.
        self.client.force_login(self.user)
        resp = self.client.get(f"{self.scanners_url}{targeted.id}/variants/")
        self.assertEqual(resp.status_code, 200, resp.json())

    def test_retargeting_a_scanner_does_not_expose_historical_observations(self) -> None:
        # An observation's population is fixed at creation, so the read gate follows the experiment in
        # each row's snapshot, not the scanner's current targeting. Removing or changing targeting must
        # not turn historical rows from a restricted experiment readable.
        restricted = create_experiment(self.team, "restricted-flag")
        self._set_resource_default("replay_scanner", "editor")
        self._set_resource_default("session_recording", "editor")
        self._set_resource_default("experiment", "none")
        self._grant_object_access(self.other_user, "experiment", str(restricted.id), "none")

        scanner = self._create_scanner(name="retargeted", experiment_targeting={"experiment_id": restricted.id})
        # A row produced while the scanner targeted the restricted experiment.
        ReplayObservation.objects.create(
            scanner=scanner, session_id="restricted-sess", scanner_snapshot=snapshot_for(scanner)
        )
        # The editor clears targeting; the scanner's current targeting is now null.
        scanner.experiment_targeting = None
        scanner.save()
        ReplayObservation.objects.create(
            scanner=scanner, session_id="untargeted-sess", scanner_snapshot=snapshot_for(scanner)
        )

        self.client.force_login(self.other_user)
        # The scanner itself now reads (no current targeting), but the historical restricted row is withheld.
        resp = self.client.get(self.observations_url(str(scanner.id)))
        self.assertEqual(resp.status_code, 200, resp.json())
        self.assertEqual([o["session_id"] for o in resp.json()["results"]], ["untargeted-sess"])

        # Same through the session-wide dock: the restricted session stays hidden.
        dock_url = f"/api/environments/{self.team.id}/vision/observations/"
        dock_resp = self.client.get(f"{dock_url}?session_id=restricted-sess")
        self.assertEqual(dock_resp.status_code, 200, dock_resp.json())
        self.assertEqual(dock_resp.json()["results"], [])

    @parameterized.expand(
        [
            ("visible row is the newest", ["visible", "hidden"], "no_matches_since_change"),
            ("visible row is past the lookback", ["hidden", "visible"], "never_matched"),
        ]
    )
    def test_ever_matched_looks_only_at_the_newest_observations(
        self, _name: str, newest_first: list[str], reason: str
    ) -> None:
        restricted = create_experiment(self.team, "restricted-flag")
        self._set_resource_default("replay_scanner", "viewer")
        self._set_resource_default("experiment", "none")
        self._grant_object_access(self.other_user, "experiment", str(restricted.id), "none")
        self.team.session_recording_opt_in = True
        self.team.save()

        scanner = self._create_scanner(name="quiet", experiment_targeting={"experiment_id": restricted.id})
        hidden_snapshot = snapshot_for(scanner)
        scanner.experiment_targeting = None
        scanner.save()
        edited = mark_edited_and_swept(scanner)
        for hours_before_edit, session_id in enumerate(newest_first, start=1):
            observation = make_observation(
                scanner,
                session_id=session_id,
                scanner_snapshot=snapshot_for(scanner) if session_id == "visible" else hidden_snapshot,
            )
            ReplayObservation.objects.filter(pk=observation.pk).update(
                created_at=edited - dt.timedelta(hours=hours_before_edit)
            )

        self.client.force_login(self.other_user)
        with (
            patch("products.replay_vision.backend.api.scanners.scanner_serializer._EVER_OBSERVED_LOOKBACK_ROWS", 1),
            patch(
                "products.replay_vision.backend.api.scanners.scanner_serializer.has_recent_recordings",
                return_value=True,
            ),
        ):
            resp = self.client.get(f"{self.scanners_url}{scanner.id}/")
        self.assertEqual(resp.status_code, 200, resp.json())
        self.assertEqual((resp.json()["status"], resp.json()["status_reason"]), ("no_matches", reason))

    def test_a_snapshot_whose_stores_name_two_experiments_needs_both_readable(self) -> None:
        # The three stores can disagree on a row the mirror has not caught up with.
        readable = create_experiment(self.team, "readable-flag")
        restricted = create_experiment(self.team, "restricted-flag")
        self._set_resource_default("replay_scanner", "editor")
        self._set_resource_default("session_recording", "editor")
        self._set_resource_default("experiment", "none")
        self._grant_object_access(self.other_user, "experiment", str(readable.id), "editor")
        self._grant_object_access(self.other_user, "experiment", str(restricted.id), "none")

        # The scanner itself watches the readable experiment, so the scanner-level gate admits it.
        # Only its frozen snapshot disagrees, which is what the row-level gate has to catch.
        scanner = self._create_scanner(name="disagreeing", experiment_targeting={"experiment_id": readable.id})
        snapshot = {
            **snapshot_for(scanner),
            "scope": {"kind": "experiment", "experiment_id": readable.id},
            "experiment_targeting": {"experiment_id": restricted.id},
        }
        ReplayObservation.objects.create(scanner=scanner, session_id="disagreeing-sess", scanner_snapshot=snapshot)

        self.client.force_login(self.other_user)
        resp = self.client.get(self.observations_url(str(scanner.id)))
        self.assertEqual(resp.status_code, 200, resp.json())
        self.assertEqual(resp.json()["results"], [])

    def test_dock_experiment_access_check_does_not_scale_per_scanner(self) -> None:
        # The dock's readable-scanner filter must batch the experiment-access lookup, not run one
        # query per targeted scanner — otherwise a team member can amplify one request into a query
        # per scanner. The query count stays flat as targeted scanners grow.
        experiment = create_experiment(self.team, "shared-flag")
        self._set_resource_default("replay_scanner", "editor")
        self._set_resource_default("session_recording", "editor")
        dock_url = f"/api/environments/{self.team.id}/vision/observations/?session_id=s1"
        self.client.force_login(self.other_user)

        self._create_scanner(name="t0", experiment_targeting={"experiment_id": experiment.id})
        self.client.get(dock_url)  # warm request-scoped caches so the two captures compare cleanly.
        with CaptureQueriesContext(connection) as one:
            self.assertEqual(self.client.get(dock_url).status_code, 200)
        for i in range(1, 6):
            self._create_scanner(name=f"t{i}", experiment_targeting={"experiment_id": experiment.id})
        with CaptureQueriesContext(connection) as six:
            self.assertEqual(self.client.get(dock_url).status_code, 200)
        self.assertEqual(len(one.captured_queries), len(six.captured_queries))

    def test_dock_read_scopes_every_observation_query_to_the_session(self) -> None:
        # The experiment-access lookup runs before the row read, so it must carry the session_id
        # predicate too. If it doesn't, it scans the team's whole observation history.
        # Assert every observation-table read is session-scoped.
        self._set_resource_default("replay_scanner", "editor")
        self._set_resource_default("session_recording", "editor")
        scanner = self._create_scanner(name="dock")
        ReplayObservation.objects.create(scanner=scanner, session_id="sess-1", scanner_snapshot=snapshot_for(scanner))
        dock_url = f"/api/environments/{self.team.id}/vision/observations/?session_id=sess-1"

        self.client.force_login(self.other_user)
        self.client.get(dock_url)  # warm request-scoped caches so the capture is the read itself.
        with CaptureQueriesContext(connection) as queries:
            self.assertEqual(self.client.get(dock_url).status_code, 200)

        observation_reads = [
            q["sql"] for q in queries.captured_queries if 'FROM "replay_vision_replayobservation"' in q["sql"]
        ]
        self.assertTrue(observation_reads, "expected the dock read to query the observation table")
        for sql in observation_reads:
            self.assertIn("session_id", sql, sql)

    def test_detail_read_never_scans_the_observation_table(self) -> None:
        # The snapshot path has no index, so any observation read not bound to the row or to a keyset
        # scans the team's whole observation history.
        self._set_resource_default("replay_scanner", "editor")
        self._set_resource_default("session_recording", "editor")
        scanner = self._create_scanner(name="detail")
        observation = ReplayObservation.objects.create(
            scanner=scanner, session_id="sess-1", scanner_snapshot=snapshot_for(scanner)
        )
        ReplayObservation.objects.create(scanner=scanner, session_id="sess-2", scanner_snapshot=snapshot_for(scanner))
        urls = {
            "flat": f"/api/environments/{self.team.id}/vision/observations/{observation.id}/",
            "nested": f"{self.observations_url(str(scanner.id))}{observation.id}/",
        }

        self.client.force_login(self.other_user)
        for label, url in urls.items():
            with self.subTest(label):
                self.client.get(url)  # warm request-scoped caches so the capture is the read itself.
                with CaptureQueriesContext(connection) as queries:
                    self.assertEqual(self.client.get(url).status_code, 200)

                observation_reads = [
                    q["sql"] for q in queries.captured_queries if 'FROM "replay_vision_replayobservation"' in q["sql"]
                ]
                self.assertTrue(observation_reads, "expected the detail read to query the observation table")
                for sql in observation_reads:
                    self.assertNotIn("SELECT DISTINCT", sql, sql)
                    self.assertTrue(observation.id.hex in sql or sql.endswith("LIMIT 1"), sql)


class TestObservationThumbnailAccessControl(_AccessControlTestCase):
    """The frame is recording content, so denying the recording has to hide it."""

    def setUp(self) -> None:
        super().setUp()
        self._set_resource_default("session_recording", "editor")
        self._set_resource_default("replay_scanner", "editor")
        self.scanner = self._create_scanner()
        self.observation = ReplayObservation.objects.create(
            scanner=self.scanner,
            team=self.team,
            session_id="sess-thumbnail",
            status="succeeded",
            completed_at=timezone.now(),
            triggered_by="schedule",
            scanner_snapshot=snapshot_for(self.scanner),
        )
        asset = ExportedAsset.objects.create(
            team=self.team,
            export_format=ExportedAsset.ExportFormat.PNG,
            export_context={"observation_id": str(self.observation.id)},
            content_location=f"replay-vision/media/team-{self.team.id}/{self.observation.id}/x.png",
            is_system=True,
        )
        ReplayObservationMedia.objects.for_team(self.team.id).create(
            observation=self.observation,
            asset=asset,
            kind=ReplayObservationMedia.Kind.THUMBNAIL,
            position=0,
            video_start_ms=1000,
        )
        self.recording = SessionRecording.objects.create(team=self.team, session_id=self.observation.session_id)
        self.url = f"{self.observations_url(str(self.scanner.id))}{self.observation.id}/thumbnail/"

    def test_a_reader_of_the_recording_gets_the_frame(self) -> None:
        self.client.force_login(self.other_user)

        # A presigned URL on localhost makes the export read the object, which this test never writes.
        with patch(
            "products.exports.backend.models.exported_asset.object_storage.get_presigned_url",
            return_value="https://storage.example.com/presigned",
        ):
            response = self.client.get(self.url)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "https://storage.example.com/presigned")

    def test_a_reader_denied_the_recording_does_not(self) -> None:
        # Object-level access keys on the row id, which is what `check_access_level_for_object` reads.
        self._grant_object_access(self.other_user, "session_recording", str(self.recording.id), "none")
        self.client.force_login(self.other_user)

        self.assertEqual(self.client.get(self.url).status_code, 404)
