from posthog.test.base import BaseTest
from unittest.mock import patch

from django.core.cache import cache
from django.test import SimpleTestCase, override_settings

from parameterized import parameterized

import posthog.storage.object_storage as object_storage_module
from posthog.storage.object_storage import UnavailableStorage

from products.context_layer.backend import store
from products.context_layer.backend.facade import api as facade
from products.context_layer.backend.models import ContextLayerConfig
from products.context_layer.backend.pages import (
    SEARCH_MAX_TERMS,
    SEARCH_TITLE_CHARS,
    _page_cache_key,
    _tree_cache_key,
    rank_pages,
)


@override_settings(OBJECT_STORAGE_ENABLED=True)
class TestContextLayerFacade(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        object_storage_module._client = UnavailableStorage()
        self.addCleanup(setattr, object_storage_module, "_client", UnavailableStorage())

    def test_sandbox_env_vars_with_wiki(self) -> None:
        store.initialize_repo(self.organization.id)
        env = facade.sandbox_environment_variables(self.organization.id, self.team.id)
        assert env[facade.MOUNT_PATH_ENV_VAR] == facade.SANDBOX_MOUNT_PATH
        # The project-nested route, because the sandbox run token carries
        # scoped_teams and the org-nested route refuses it.
        assert env[facade.COMMITS_PATH_ENV_VAR] == f"/api/projects/{self.team.id}/context_layer/agent/commits"

    def test_sandbox_env_vars_empty_without_wiki(self) -> None:
        assert facade.sandbox_environment_variables(self.organization.id, self.team.id) == {}

    @patch("products.context_layer.backend.facade.api.posthog_feature_flag_enabled", side_effect=RuntimeError("boom"))
    def test_flag_check_fails_closed(self, _flag) -> None:
        assert facade.is_context_layer_enabled(organization_id=str(self.organization.id), distinct_id="u") is False

    def test_get_sandbox_mount_reads_the_bundle_at_current_head(self) -> None:
        config = store.initialize_repo(self.organization.id)
        mount = facade.get_sandbox_mount(self.organization.id)
        assert mount is not None
        assert mount.head_sha == config.head_sha
        assert mount.bundle.startswith(b"# v2 git bundle")

    def test_get_sandbox_mount_is_none_when_storage_fails(self) -> None:
        store.initialize_repo(self.organization.id)
        with patch.object(
            store.object_storage, "read_bytes", side_effect=object_storage_module.ObjectStorageError("boom")
        ):
            assert facade.get_sandbox_mount(self.organization.id) is None

    def test_get_sandbox_mount_is_none_past_the_size_limit(self) -> None:
        store.initialize_repo(self.organization.id)
        with patch.object(store, "BUNDLE_MAX_MOUNT_BYTES", 1):
            assert facade.get_sandbox_mount(self.organization.id) is None

    def test_get_sandbox_mount_is_none_without_wiki(self) -> None:
        assert facade.get_sandbox_mount(self.organization.id) is None

    def test_search_ranks_the_cached_shared_pages_when_others_were_evicted(self) -> None:
        head_sha = ContextLayerConfig.objects.create(organization=self.organization, head_sha="a" * 40).head_sha
        project_page = f"projects/{self.team.id}/spaces/replay.md"
        cache.set(
            _tree_cache_key(self.organization.id, head_sha), ["areas/replay.md", "areas/billing.md", project_page]
        )
        for path in ("areas/replay.md", project_page):
            cache.set(
                _page_cache_key(self.organization.id, head_sha, path),
                {"content": "# Session replay\nReplay owns recordings."},
            )

        hits = facade.search_pages(self.organization.id, "replay recordings", limit=5)

        assert [hit.path for hit in hits] == ["areas/replay.md"]

    @parameterized.expand([("tree", "get"), ("pages", "get_many")])
    def test_a_failing_cache_finds_nothing_rather_than_checking_out_the_wiki(self, _name: str, failing: str) -> None:
        head_sha = ContextLayerConfig.objects.create(organization=self.organization, head_sha="a" * 40).head_sha
        cache.set(_tree_cache_key(self.organization.id, head_sha), ["areas/replay.md"])

        with (
            patch.object(cache, failing, side_effect=ConnectionError("cache down")),
            patch("products.context_layer.backend.pages._warm_cache") as warm,
        ):
            assert facade.search_pages(self.organization.id, "replay", limit=5) == []
        warm.assert_not_called()


class TestSlackChannelPagePath(SimpleTestCase):
    def test_path_is_named_by_channel_id_under_its_project(self) -> None:
        assert facade.slack_channel_page_path(7, "C0456EFGH") == "projects/7/slack-channels/C0456EFGH.md"

    @parameterized.expand(
        [
            ("traversal", 7, "../../areas/x"),
            ("lowercase", 7, "c0456efgh"),
            ("empty", 7, ""),
            ("reserved_word", 7, "AGENTS"),
            ("instruction_file", 7, "CLAUDE"),
            ("workspace_id", 7, "T0123ABCD"),
            ("team_id_with_a_path", "1/spaces", "C0456EFGH"),
            ("team_id_zero", 0, "C0456EFGH"),
        ]
    )
    def test_rejects_ids_that_are_not_project_and_slack_channel_ids(
        self, _name: str, team_id: object, slack_channel_id: str
    ) -> None:
        with self.assertRaises(facade.InvalidPagePathError):
            facade.slack_channel_page_path(team_id, slack_channel_id)  # type: ignore[arg-type]


class TestRankPages(SimpleTestCase):
    PAGES = {
        "areas/replay.md": "---\nsummary: Replay hub\nstatus: active\n---\n# Session replay\nReplay owns recordings.",
        "decisions/2026-11-01-recordings.md": "# Retention\nWe keep recordings for 90 days. Replay storage moved.",
        "org/teams.md": "# Teams\nThe billing team owns invoices.",
        "decisions/2026-01-01-replay.md": "---\nstatus: superseded\n---\n# Old replay owner\nGrowth owned replay recordings.",
    }

    def test_ranks_pages_by_matched_words_and_title(self) -> None:
        hits = rank_pages(self.PAGES, "Who owns replay recordings?", limit=5)

        assert hits[0].path == "areas/replay.md"
        assert hits[-1].path == "org/teams.md"
        assert hits[0].title == "Session replay"
        assert "summary:" not in hits[0].excerpt
        assert {hit.path: hit.status for hit in hits}["decisions/2026-01-01-replay.md"] == "superseded"
        assert hits[0].status == "active"

    def test_a_page_title_is_cut_to_its_limit(self) -> None:
        hits = rank_pages({"areas/long.md": "# " + "Replay " * 1_000 + "\nReplay owns recordings."}, "replay", limit=1)

        assert len(hits[0].title) == SEARCH_TITLE_CHARS

    @parameterized.expand(
        [
            ("only_common_words", "what is the use of this"),
            ("empty", ""),
            ("past_the_word_limit", " ".join(f"filler{n}" for n in range(SEARCH_MAX_TERMS)) + " replay"),
        ]
    )
    def test_a_query_without_searchable_words_finds_nothing(self, _name: str, query: str) -> None:
        assert rank_pages(self.PAGES, query, limit=5) == []
