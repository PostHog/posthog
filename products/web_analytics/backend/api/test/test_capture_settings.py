from datetime import UTC, datetime, timedelta

import time_machine
from posthog.test.base import APIBaseTest, ClickhouseTestMixin
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from parameterized import parameterized

from posthog.kafka_client.client import ClickhouseProducer
from posthog.kafka_client.topics import KAFKA_CLICKHOUSE_SESSION_REPLAY_EVENTS
from posthog.models import OrganizationMembership
from posthog.models.event.util import format_clickhouse_timestamp
from posthog.models.remote_config import RemoteConfig
from posthog.models.team.team_heatmap_config import TeamHeatmapConfig

from products.web_analytics.backend.capture_settings import oldest_saved_heatmap_urls
from products.web_analytics.backend.models.heatmap_capture_config_version import HeatmapCaptureConfigVersion
from products.web_analytics.backend.models.heatmap_saved import SavedHeatmap
from products.web_analytics.backend.presentation.views.capture_settings import HeatmapCaptureSettingsRequestSerializer

INSERT_HEATMAP_EVENT = """
INSERT INTO sharded_heatmaps (session_id, team_id, distinct_id, timestamp, x, y, scale_factor,
    viewport_width, viewport_height, pointer_target_fixed, current_url, type)
SELECT %(session_id)s, %(team_id)s, 'u', %(timestamp)s, 10, 20, 16, 100, 100, 1, %(current_url)s, 'click'
"""


class TestCaptureUrlValidation(SimpleTestCase):
    @parameterized.expand(
        [
            ("example.com/pricing",),
            ("www.example.com",),
            ("/pricing",),
            ("ftp://example.com",),
            ("",),
        ]
    )
    def test_rejects_non_http_urls(self, url: str) -> None:
        serializer = HeatmapCaptureSettingsRequestSerializer(data={"url_allowlist": [url]})
        assert not serializer.is_valid()

    def test_normalizes_and_deduplicates(self) -> None:
        serializer = HeatmapCaptureSettingsRequestSerializer(
            data={"url_allowlist": [" https://example.com/b ", "https://example.com/b", "https://example.com/a/*"]}
        )
        assert serializer.is_valid(), serializer.errors
        assert serializer.validated_data["url_allowlist"] == ["https://example.com/a/*", "https://example.com/b"]


class TestCaptureSettings(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()

    def _url(self, team_id: int | None = None) -> str:
        return f"/api/projects/{team_id or self.team.id}/heatmap_capture/settings/"

    def test_non_admin_cannot_write(self) -> None:
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save()
        response = self.client.patch(self._url(), {"capture_mode": "all", "url_allowlist": []}, format="json")
        assert response.status_code == 403

    @parameterized.expand([("no_config_row", False), ("screenshot_setup_row", True)])
    def test_get_returns_paid_defaults(self, _name: str, screenshot_setup: bool) -> None:
        self.organization.has_active_subscription = True
        self.organization.save()
        if screenshot_setup:
            self.team.rotate_heatmaps_screenshot_secret_and_save(user=self.user, is_impersonated_session=False)
        response = self.client.get(self._url())
        assert response.status_code == 200
        assert response.json() == {
            "capture_mode": "all",
            "url_allowlist": [],
            "enforcement_enabled": False,
            "can_capture_all_urls": True,
            "capture_url_limit": None,
        }

    def test_get_returns_free_defaults(self) -> None:
        self.organization.has_active_subscription = False
        self.organization.save()
        response = self.client.get(self._url())
        assert response.status_code == 200
        assert response.json() == {
            "capture_mode": "url_allowlist",
            "url_allowlist": [],
            "enforcement_enabled": False,
            "can_capture_all_urls": False,
            "capture_url_limit": 3,
        }

    def test_free_org_cannot_capture_all_or_exceed_limit(self) -> None:
        self.organization.has_active_subscription = False
        self.organization.save()
        assert self.client.patch(self._url(), {"capture_mode": "all"}, format="json").status_code == 400
        four = [f"https://example.com/{i}" for i in range(4)]
        assert (
            self.client.patch(
                self._url(), {"capture_mode": "url_allowlist", "url_allowlist": four}, format="json"
            ).status_code
            == 400
        )
        assert (
            self.client.patch(
                self._url(), {"capture_mode": "url_allowlist", "url_allowlist": four[:3]}, format="json"
            ).status_code
            == 200
        )

    def test_paid_org_can_capture_all(self) -> None:
        self.organization.has_active_subscription = True
        self.organization.save()
        response = self.client.patch(self._url(), {"capture_mode": "all", "url_allowlist": []}, format="json")
        assert response.status_code == 200
        assert response.json()["capture_mode"] == "all"

    @parameterized.expand([("no_config_row", False), ("screenshot_setup_row", True)])
    def test_free_org_get_suggests_oldest_saved_heatmaps(self, _name: str, screenshot_setup: bool) -> None:
        self.organization.has_active_subscription = False
        self.organization.save()
        if screenshot_setup:
            self.team.rotate_heatmaps_screenshot_secret_and_save(user=self.user, is_impersonated_session=False)
        with time_machine.travel("2024-12-31", tick=False):
            SavedHeatmap.objects.create(team=self.team, url="https://ex.com/prewarm", is_prewarm=True)
        for i, url in enumerate(["https://ex.com/a", "https://ex.com/b", "https://ex.com/c", "https://ex.com/d"]):
            with time_machine.travel(f"2025-01-0{i + 1}", tick=False):
                SavedHeatmap.objects.create(team=self.team, url=url)
        with time_machine.travel("2025-01-05", tick=False):
            for _ in range(101):
                SavedHeatmap.objects.create(team=self.team, url="https://ex.com/a")

        body = self.client.get(self._url()).json()
        assert body["capture_mode"] == "url_allowlist"
        assert body["url_allowlist"] == ["https://ex.com/a", "https://ex.com/b", "https://ex.com/c"]
        assert HeatmapCaptureConfigVersion.objects.for_team(self.team.pk).count() == 0
        assert TeamHeatmapConfig.objects.filter(team=self.team).exists() is screenshot_setup

    @parameterized.expand(
        [
            (
                "data_url_wins",
                [("https://ex.com/products?id=42", "https://ex.com/products*")],
                ["https://ex.com/products*"],
            ),
            ("empty_data_url_falls_back", [("https://ex.com/a", "")], ["https://ex.com/a"]),
            ("site_root_gets_a_slash", [("https://ex.com", None)], ["https://ex.com/"]),
            ("root_with_query_gets_a_slash", [("https://ex.com?ref=x", None)], ["https://ex.com/?ref=x"]),
            (
                "regex_data_url_becomes_a_pattern",
                [("https://ex.com/docs", "^https://ex.com/docs/.*$")],
                ["https://ex.com/docs/*"],
            ),
            (
                "escaped_data_url_becomes_literal",
                [("https://ex.com/p", "https://ex.com/p\\?id=.*")],
                ["https://ex.com/p?id=*"],
            ),
            (
                "reads_past_the_first_page",
                [(f"https://ex.com/source-{i}", "https://ex.com/a") for i in range(60)] + [("https://ex.com/b", None)],
                ["https://ex.com/a", "https://ex.com/b"],
            ),
            (
                "same_page_counts_once",
                [
                    ("https://ex.com", None),
                    ("https://ex.com/", None),
                    ("https://ex.com/b", None),
                    ("https://ex.com/c", None),
                ],
                ["https://ex.com/", "https://ex.com/b", "https://ex.com/c"],
            ),
        ]
    )
    def test_free_default_list_uses_the_url_the_heatmap_reads(
        self, _name: str, heatmaps: list[tuple[str, str | None]], expected: list[str]
    ) -> None:
        self.organization.has_active_subscription = False
        self.organization.save()
        for i, (url, data_url) in enumerate(heatmaps):
            with time_machine.travel(datetime(2025, 1, 1, tzinfo=UTC) + timedelta(minutes=i), tick=False):
                SavedHeatmap.objects.create(team=self.team, url=url, data_url=data_url)

        assert self.client.get(self._url()).json()["url_allowlist"] == expected

    def test_saved_heatmap_changes_rebuild_the_free_default_in_the_sdk_config(self) -> None:
        self.organization.has_active_subscription = False
        self.organization.save()
        self.team.heatmaps_opt_in = True
        self.team.save()
        with self.captureOnCommitCallbacks(execute=True):
            heatmap = SavedHeatmap.objects.create(team=self.team, url="https://ex.com/a")
        assert RemoteConfig.objects.get(team=self.team).config["heatmaps"]["urlAllowlist"] == ["https://ex.com/a"]

        with self.captureOnCommitCallbacks(execute=True):
            heatmap.url = "https://ex.com/b"
            heatmap.save()
        assert RemoteConfig.objects.get(team=self.team).config["heatmaps"]["urlAllowlist"] == ["https://ex.com/b"]

        with self.captureOnCommitCallbacks(execute=True):
            heatmap.data_url = "https://ex.com/b*"
            heatmap.save()
        assert RemoteConfig.objects.get(team=self.team).config["heatmaps"]["urlAllowlist"] == ["https://ex.com/b*"]

        with self.captureOnCommitCallbacks(execute=True):
            heatmap.deleted = True
            heatmap.save()
        assert RemoteConfig.objects.get(team=self.team).config["heatmaps"]["urlAllowlist"] == []

    def test_free_default_list_reads_heatmaps_sharing_a_data_url_as_one_row(self) -> None:
        self.organization.has_active_subscription = False
        self.organization.save()
        for i in range(60):
            SavedHeatmap.objects.create(team=self.team, url=f"https://ex.com/source-{i}", data_url="https://ex.com/a")

        with self.assertNumQueries(1):
            assert oldest_saved_heatmap_urls(self.team) == ["https://ex.com/a"]

    def test_free_default_list_reads_past_the_first_page(self) -> None:
        self.organization.has_active_subscription = False
        self.organization.save()
        for i, url in enumerate(["https://ex.com", "https://ex.com/", "https://ex.com/b", "https://ex.com/c"]):
            with time_machine.travel(datetime(2025, 1, 1, tzinfo=UTC) + timedelta(minutes=i), tick=False):
                SavedHeatmap.objects.create(team=self.team, url=url)

        with patch("products.web_analytics.backend.capture_settings.SAVED_HEATMAP_PAGE_SIZE", 2):
            assert oldest_saved_heatmap_urls(self.team) == ["https://ex.com/", "https://ex.com/b", "https://ex.com/c"]

    @parameterized.expand([("free_default", False, 1), ("paid_captures_all", True, 0)])
    def test_saved_heatmap_changes_rebuild_the_sdk_config_only_when_the_default_list_is_used(
        self, _name: str, paid: bool, rebuilds: int
    ) -> None:
        self.organization.has_active_subscription = paid
        self.organization.save()
        with (
            patch("posthog.tasks.remote_config.update_team_remote_config.delay") as delay,
            self.captureOnCommitCallbacks(execute=True),
        ):
            SavedHeatmap.objects.create(team=self.team, url="https://ex.com/a")
        assert delay.call_count == rebuilds

    def test_downgraded_org_reads_clamped_settings(self) -> None:
        self.organization.has_active_subscription = True
        self.organization.save()
        four = [f"https://example.com/{i}" for i in range(4)]
        assert (
            self.client.patch(self._url(), {"capture_mode": "all", "url_allowlist": four}, format="json").status_code
            == 200
        )
        SavedHeatmap.objects.create(team=self.team, url="https://ex.com/a")

        self.organization.has_active_subscription = False
        self.organization.save()
        body = self.client.get(self._url()).json()
        assert body["capture_mode"] == "url_allowlist"
        assert body["url_allowlist"] == ["https://ex.com/a"]
        assert body["can_capture_all_urls"] is False

        response = self.client.patch(self._url(), {"url_allowlist": ["https://ex.com/b"]}, format="json")
        assert response.status_code == 200
        assert response.json() == {
            "capture_mode": "url_allowlist",
            "url_allowlist": ["https://ex.com/b"],
            "enforcement_enabled": False,
            "can_capture_all_urls": False,
            "capture_url_limit": 3,
        }
        config = TeamHeatmapConfig.objects.get(team=self.team)
        assert config.capture_mode == "url_allowlist"
        assert config.capture_url_allowlist == ["https://ex.com/b"]

    def test_paid_org_gets_no_suggestion(self) -> None:
        self.organization.has_active_subscription = True
        self.organization.save()
        SavedHeatmap.objects.create(team=self.team, url="https://ex.com/a")
        assert self.client.get(self._url()).json()["url_allowlist"] == []
        assert HeatmapCaptureConfigVersion.objects.for_team(self.team.pk).count() == 0

    @override_settings(HEATMAP_URL_ALLOWLIST_ENFORCEMENT_ENABLED=True)
    def test_get_reflects_enforcement_setting(self) -> None:
        assert self.client.get(self._url()).json()["enforcement_enabled"] is True

    def test_patch_saves_and_records_a_version(self) -> None:
        response = self.client.patch(
            self._url(),
            {"capture_mode": "url_allowlist", "url_allowlist": ["https://example.com/pricing"]},
            format="json",
        )
        assert response.status_code == 200
        assert response.json()["url_allowlist"] == ["https://example.com/pricing"]

        config = TeamHeatmapConfig.objects.get(team=self.team)
        assert config.capture_mode == "url_allowlist"
        assert config.capture_url_allowlist == ["https://example.com/pricing"]

        versions = HeatmapCaptureConfigVersion.objects.for_team(self.team.pk)
        assert versions.count() == 1
        version = versions.get()
        assert version.effective_to is None
        assert version.patterns == ["https://example.com/pricing"]

    def test_second_patch_soft_closes_prior_version(self) -> None:
        self.client.patch(
            self._url(), {"capture_mode": "url_allowlist", "url_allowlist": ["https://example.com/a"]}, format="json"
        )
        self.client.patch(self._url(), {"capture_mode": "all", "url_allowlist": []}, format="json")

        versions = HeatmapCaptureConfigVersion.objects.for_team(self.team.pk).order_by("effective_from")
        assert versions.count() == 2
        first, second = versions
        assert first.effective_to is not None
        assert first.patterns == ["https://example.com/a"]
        assert second.effective_to is None
        assert second.mode == "all"
        assert second.patterns == []

    def test_free_org_can_clear_the_suggested_list(self) -> None:
        self.organization.has_active_subscription = False
        self.organization.save()
        SavedHeatmap.objects.create(team=self.team, url="https://ex.com/a")
        self.team.rotate_heatmaps_screenshot_secret_and_save(user=self.user, is_impersonated_session=False)

        response = self.client.patch(self._url(), {"capture_mode": "url_allowlist", "url_allowlist": []}, format="json")
        assert response.status_code == 200
        assert response.json()["url_allowlist"] == []
        assert self.client.get(self._url()).json()["url_allowlist"] == []

    def test_unchanged_patch_records_no_new_version(self) -> None:
        body = {"capture_mode": "url_allowlist", "url_allowlist": ["https://example.com/a"]}
        self.client.patch(self._url(), body, format="json")
        self.client.patch(self._url(), body, format="json")
        assert HeatmapCaptureConfigVersion.objects.for_team(self.team.pk).count() == 1


class TestCapturePages(APIBaseTest, ClickhouseTestMixin):
    def _create_heatmap_event(self, session_id: str, current_url: str, timestamp: str) -> None:
        ClickhouseProducer().produce(
            topic=KAFKA_CLICKHOUSE_SESSION_REPLAY_EVENTS,
            sql=INSERT_HEATMAP_EVENT,
            data={
                "session_id": session_id,
                "team_id": self.team.pk,
                "timestamp": format_clickhouse_timestamp(timestamp),
                "current_url": current_url,
            },
        )

    @time_machine.travel("2025-03-31", tick=False)
    def test_pages_lists_top_urls_by_recent_volume(self) -> None:
        self._create_heatmap_event("s1", "https://example.com/pricing", "2025-03-30T09:00:00")
        self._create_heatmap_event("s2", "https://example.com/pricing", "2025-03-30T10:00:00")
        self._create_heatmap_event("s3", "https://example.com/blog", "2025-03-30T11:00:00")
        self._create_heatmap_event("s4", "https://example.com/old", "2025-01-01T09:00:00")

        pages = self.client.get(f"/api/projects/{self.team.id}/heatmap_capture/pages/").json()["pages"]
        urls = [p["url"] for p in pages]
        assert urls == ["https://example.com/pricing", "https://example.com/blog"]
        assert pages[0]["count"] == 2
