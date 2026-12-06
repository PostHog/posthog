import json
import uuid
import datetime as dt
import contextlib
from types import SimpleNamespace
from typing import Any

import pytest
import time_machine
from posthog.test.base import APIBaseTest
from unittest.mock import MagicMock, patch

from django.core.cache import cache, caches
from django.core.management import call_command
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

import requests
from parameterized import parameterized
from redis.exceptions import RedisError
from rest_framework import status

from posthog.models.personal_api_key import PersonalAPIKey, hash_key_value
from posthog.models.scoping import team_scope
from posthog.models.team import Team
from posthog.models.utils import generate_random_token_personal
from posthog.rate_limit import (
    AEOBrandDetailBurstRateThrottle,
    AEOHeadToHeadPromptsBurstRateThrottle,
    AEOKeywordReportBurstRateThrottle,
    AEOLastRunBurstRateThrottle,
    AEOMoversBurstRateThrottle,
    AEORankingsBurstRateThrottle,
    AEOSearchDetailBurstRateThrottle,
    AEOTopicBrandPromptsBurstRateThrottle,
    AEOTopicRelabelBurstRateThrottle,
    BurstRateThrottle,
)
from posthog.redis import TEST_clear_clients
from posthog.token_bucket import BucketUnavailable, Budget, TEST_reset_scripts

from products.aeo.backend import (
    brand,
    catalog,
    coverage_budget,
    prompt_coverage,
    rankings as aeo_rankings,
    run_stats,
)
from products.aeo.backend.check_brands import enrich_check_brands
from products.aeo.backend.engine_settings import engine_schedule
from products.aeo.backend.engines import top_domains
from products.aeo.backend.facade import api as facade_api
from products.aeo.backend.facade.api import (
    RECOMPUTE_DEBOUNCE_SECONDS,
    _window,
    _window_key,
    admit_coverage_read,
    create_keywords,
    get_prompt_set_overview,
    refresh_stored_results,
)
from products.aeo.backend.facade.contracts import BrandedSegment, CoverageReadRefused
from products.aeo.backend.models import (
    AEOBrand,
    AEOCheckBrand,
    AEOCitationCheck,
    AEOKeyword,
    AEOPrompt,
    AEOPromptVersion,
    AEORun,
)
from products.aeo.backend.stored_results import bump_data_version, bump_data_version_on_commit, stored_result
from products.aeo.backend.suggestions import SUGGESTION_CACHE_ALIAS
from products.aeo.backend.test.factories import create_citation_check, create_own_brand, store_what_the_runner_stores


class TestAEOPromptAPI(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        flag_patcher = patch(
            "posthog.permissions.posthog_feature_flag_enabled",
            return_value=True,
        )
        self.feature_enabled = flag_patcher.start()
        self.addCleanup(flag_patcher.stop)
        self.url = f"/api/projects/{self.team.id}/aeo_prompts/"

    def _catalog_cited_domains(self) -> None:
        # What the task after a run does: catalog the cited domains, then resolve the brands that are new.
        catalog.sync_brands_from_citations(self.team.pk)
        enrich_check_brands(self.team.pk)

    def _record_check(
        self,
        prompt_id: str,
        engine: str,
        *,
        minutes_ago: int,
        cited: bool = False,
        position: int | None = None,
        check_failed: bool = False,
        answer_text: str | None = None,
        cited_urls: list[str] | None = None,
        search_queries: list[str] | None = None,
        mode: str = "web_search",
        names_brand: bool | None = None,
        team: Team | None = None,
    ) -> str:
        team = team or self.team
        if names_brand is None and not check_failed:
            names_brand = brand.names_brand(answer_text, catalog.own_domains(team.pk))
        with team_scope(team.pk):
            prompt = AEOPrompt.objects.get(id=prompt_id)
            check = AEOCitationCheck.objects.create(
                team=team,
                prompt=prompt,
                run_id=uuid.uuid4(),
                prompt_text=prompt.prompt,
                prompt_source=prompt.prompt_source,
                prompt_hash=prompt.prompt_hash,
                prompt_topic=prompt.topic,
                prompt_version=prompt.current_version,
                engine=engine,
                model=engine,
                mode=mode,
                cited=cited,
                target_best_position=position,
                check_failed=check_failed,
                answer_text=answer_text,
                names_brand=names_brand,
                cited_urls=cited_urls or [],
                top_cited_domains=top_domains(cited_urls or []),
                search_queries=search_queries or [],
            )
            AEOCitationCheck.objects.filter(id=check.id).update(
                created_at=timezone.now() - dt.timedelta(minutes=minutes_ago)
            )
        store_what_the_runner_stores(check.id)
        return str(check.id)

    def _import_one_prompt(self) -> str:
        self.client.post(f"{self.url}bulk_import/", {"prompts": [{"prompt": "tracked?"}]}, format="json")
        return self.client.get(self.url).json()["results"][0]["id"]

    def _import_prompts(self, prompts: list[dict]) -> dict[str, str]:
        self.client.post(f"{self.url}bulk_import/", {"prompts": prompts}, format="json")
        listed = self.client.get(f"{self.url}?limit=100").json()["results"]
        return {row["prompt"]: row["id"] for row in listed}

    def test_requires_the_early_access_flag(self) -> None:
        self.feature_enabled.side_effect = lambda flag, *args, **kwargs: flag == "aeo-citation-tracking"

        response = self.client.get(self.url)
        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert response.json()["code"] == "feature_flag_required"
        response = self.client.post(f"{self.url}bulk_import/", {"prompts": [{"prompt": "q?"}]}, format="json")
        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert not AEOPrompt.objects.for_team(self.team.id).exists()
        assert self.client.get(f"/api/projects/{self.team.id}/aeo_brands/").status_code == status.HTTP_403_FORBIDDEN
        assert (
            self.client.get(f"/api/projects/{self.team.id}/aeo_setup/context/").status_code == status.HTTP_403_FORBIDDEN
        )

        self.feature_enabled.side_effect = lambda flag, *args, **kwargs: flag == "web-analytics-content-autopilot"
        assert self.client.get(self.url).status_code == status.HTTP_200_OK

    def test_bulk_import_then_deactivate_survives_a_reimport(self) -> None:
        payload = {
            "prompts": [
                {"prompt": "Best session replay tool?", "topic": "Session replay", "external_visibility": 42.5},
                {"prompt": "Best feature flag tool?", "topic": "Feature flags"},
                {"prompt": "   "},
            ]
        }
        response = self.client.post(f"{self.url}bulk_import/", payload, format="json")
        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json() == {"created": 2, "updated": 0, "skipped": 1}

        listed = {row["prompt"]: row for row in self.client.get(self.url).json()["results"]}
        assert listed["Best session replay tool?"]["topic"] == "Session replay"
        assert listed["Best session replay tool?"]["external_visibility"] == 42.5
        assert listed["Best feature flag tool?"]["external_visibility"] is None

        replay_id = listed["Best session replay tool?"]["id"]
        response = self.client.patch(f"{self.url}{replay_id}/", {"active": False}, format="json")
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["active"] is False

        response = self.client.post(f"{self.url}bulk_import/", payload, format="json")
        assert response.json() == {"created": 0, "updated": 2, "skipped": 1}
        assert AEOPrompt.objects.for_team(self.team.id).get(id=replay_id).active is False

        self.client.post(
            f"{self.url}bulk_import/",
            {"prompts": [{"prompt": "Best session replay tool?", "topic": "Session replay"}]},
            format="json",
        )
        assert self.client.get(f"{self.url}{replay_id}/").json()["external_visibility"] == 42.5

        flags_id = listed["Best feature flag tool?"]["id"]
        self.client.delete(f"{self.url}{flags_id}/")
        response = self.client.post(f"{self.url}bulk_import/", payload, format="json")
        assert response.json() == {"created": 0, "updated": 1, "skipped": 2}
        flags = AEOPrompt.objects.for_team(self.team.id).get(id=flags_id)
        assert (flags.archived_at is not None, flags.active) == (True, False)
        assert AEOPrompt.objects.for_team(self.team.id).count() == 2

    def test_text_edit_adds_a_version_and_current_version_rolls_it_back(self) -> None:
        prompt_id = self._import_one_prompt()
        self._record_check(prompt_id, "exa-answer", minutes_ago=30)

        response = self.client.patch(
            f"{self.url}{prompt_id}/",
            {"prompt": "  Still   tracked? ", "version_description": "Clearer wording", "topic": "New topic"},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        edited = response.json()
        assert (edited["id"], edited["prompt"], edited["topic"]) == (prompt_id, "Still tracked?", "New topic")
        assert (edited["current_version"], edited["version_count"], len(edited["latest_checks"])) == (2, 2, 1)
        self._record_check(prompt_id, "exa-answer", minutes_ago=5)
        versions = self.client.get(f"{self.url}{prompt_id}/versions/").json()
        assert [(v["version"], v["text"], v["version_description"], v["is_current"]) for v in versions] == [
            (2, "Still tracked?", "Clearer wording", True),
            (1, "tracked?", "", False),
        ]
        assert versions[0]["created_by"]["email"] == self.user.email
        with team_scope(self.team.pk):
            AEOCitationCheck.objects.filter(prompt_id=prompt_id, prompt_version=1).update(prompt_version=None)
        checks = self.client.get(f"{self.url}{prompt_id}/checks/?version=1").json()["results"]
        assert [check["prompt_version"] for check in checks] == [None]

        response = self.client.patch(f"{self.url}{prompt_id}/", {"current_version": 1}, format="json")

        assert response.status_code == status.HTTP_200_OK, response.json()
        rolled_back = response.json()
        assert (rolled_back["prompt"], rolled_back["current_version"], rolled_back["version_count"]) == (
            "tracked?",
            1,
            2,
        )
        assert AEOPromptVersion.objects.for_team(self.team.id).count() == 2

    def test_import_matches_prompts_on_their_current_text(self) -> None:
        prompt_id = self._import_one_prompt()
        self.client.patch(f"{self.url}{prompt_id}/", {"prompt": "Still tracked?"}, format="json")

        response = self.client.post(
            f"{self.url}bulk_import/",
            {"prompts": [{"prompt": "still TRACKED?", "topic": "Kept"}, {"prompt": "tracked?"}]},
            format="json",
        )

        assert response.json() == {"created": 1, "updated": 1, "skipped": 0}
        edited = self.client.get(f"{self.url}{prompt_id}/").json()
        assert (edited["prompt"], edited["topic"], edited["current_version"]) == ("Still tracked?", "Kept", 2)
        assert {row["prompt"]: row["version_count"] for row in self.client.get(self.url).json()["results"]} == {
            "Still tracked?": 2,
            "tracked?": 1,
        }

    @parameterized.expand(
        [
            ("topic_only", {"topic": "Replay"}, "Replay"),
            ("clear_topic", {"topic": ""}, ""),
            ("case_and_whitespace_only", {"prompt": "  TRACKED?  ", "topic": "Replay"}, "Replay"),
            ("current_version_already_current", {"current_version": 1}, "Before"),
        ]
    )
    def test_edits_that_keep_the_text_add_no_version(self, _name: str, body: dict, expected_topic: str) -> None:
        prompt_id = self._import_one_prompt()
        self.client.patch(f"{self.url}{prompt_id}/", {"topic": "Before"}, format="json")

        response = self.client.patch(f"{self.url}{prompt_id}/", body, format="json")

        assert response.status_code == status.HTTP_200_OK, response.json()
        row = response.json()
        assert (row["prompt"], row["topic"], row["current_version"], row["version_count"]) == (
            "tracked?",
            expected_topic,
            1,
            1,
        )

    @parameterized.expand(
        [
            ("text_of_an_active_prompt", False, False),
            ("text_of_an_archived_prompt", True, False),
            ("rollback_onto_an_active_prompt", False, True),
        ]
    )
    def test_taking_another_prompts_text_conflicts(self, _name: str, archive_other: bool, rollback: bool) -> None:
        self.client.post(
            f"{self.url}bulk_import/", {"prompts": [{"prompt": "first?"}, {"prompt": "second?"}]}, format="json"
        )
        ids = {row["prompt"]: row["id"] for row in self.client.get(self.url).json()["results"]}
        if rollback:
            self.client.patch(f"{self.url}{ids['first?']}/", {"prompt": "third?"}, format="json")
            self.client.patch(f"{self.url}{ids['second?']}/", {"prompt": "first?"}, format="json")
            body: dict = {"current_version": 1}
        else:
            body = {"prompt": "SECOND?"}
        if archive_other:
            self.client.delete(f"{self.url}{ids['second?']}/")
        before = AEOPrompt.objects.for_team(self.team.id).get(id=ids["first?"])

        response = self.client.patch(f"{self.url}{ids['first?']}/", body, format="json")

        assert response.status_code == status.HTTP_409_CONFLICT, response.json()
        after = AEOPrompt.objects.for_team(self.team.id).get(id=ids["first?"])
        assert (after.prompt, after.current_version) == (before.prompt, before.current_version)
        assert AEOPromptVersion.objects.for_team(self.team.id).filter(prompt_id=after.id).count() == (
            2 if rollback else 1
        )

    @parameterized.expand(
        [
            ("patch", "patch", {"archived": True}, status.HTTP_200_OK),
            ("delete", "delete", None, status.HTTP_204_NO_CONTENT),
        ]
    )
    def test_archive_hides_the_prompt_from_the_default_list(
        self, _name: str, method: str, body: dict | None, expected_status: int
    ) -> None:
        prompt_id = self._import_one_prompt()
        self._record_check(prompt_id, "exa-answer", minutes_ago=5)

        response = getattr(self.client, method)(f"{self.url}{prompt_id}/", body, format="json")

        assert response.status_code == expected_status
        assert self.client.get(self.url).json()["count"] == 0
        assert self.client.get(f"{self.url}topics/").json() == []
        listed = self.client.get(f"{self.url}?include_archived=true").json()["results"]
        assert [row["id"] for row in listed] == [prompt_id]
        retrieved = self.client.get(f"{self.url}{prompt_id}/").json()
        assert (retrieved["active"], retrieved["archived_at"] is not None) == (False, True)
        assert AEOCitationCheck.objects.for_team(self.team.id).filter(prompt_id=prompt_id).count() == 1

    @parameterized.expand([("stays_off", {}, False), ("turned_on", {"active": True}, True)])
    def test_restore_leaves_the_prompt_off_unless_asked(self, _name: str, extra: dict, expected_active: bool) -> None:
        prompt_id = self._import_one_prompt()
        self.client.delete(f"{self.url}{prompt_id}/")

        response = self.client.patch(f"{self.url}{prompt_id}/", {"archived": False, **extra}, format="json")

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert (response.json()["archived_at"], response.json()["active"]) == (None, expected_active)

    @parameterized.expand(
        [
            ("empty_body", False, {}),
            ("empty_text", False, {"prompt": "   "}),
            ("unknown_version", False, {"current_version": 5}),
            ("text_and_version", False, {"prompt": "new text?", "current_version": 1}),
            ("note_without_text", False, {"version_description": "why"}),
            ("archive_with_other_changes", False, {"archived": True, "topic": "x"}),
            ("toggle_archived", True, {"active": True}),
            ("retopic_archived", True, {"topic": "x"}),
            ("reword_archived", True, {"prompt": "new text?"}),
            ("restore_and_reword", True, {"archived": False, "prompt": "new text?"}),
            ("restore_and_roll_back", True, {"archived": False, "current_version": 1}),
        ]
    )
    def test_rejected_edits_change_nothing(self, _name: str, archive_first: bool, body: dict) -> None:
        prompt_id = self._import_one_prompt()
        if archive_first:
            self.client.delete(f"{self.url}{prompt_id}/")
        before = AEOPrompt.objects.for_team(self.team.id).get(id=prompt_id)

        response = self.client.patch(f"{self.url}{prompt_id}/", body, format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        after = AEOPrompt.objects.for_team(self.team.id).get()
        assert (after.id, after.prompt, after.topic, after.active, after.archived_at, after.current_version) == (
            before.id,
            before.prompt,
            before.topic,
            before.active,
            before.archived_at,
            before.current_version,
        )
        assert AEOPromptVersion.objects.for_team(self.team.id).count() == 1

    @parameterized.expand(
        [
            ("no_filter", "", 6, None),
            ("one_topic", "&topic=same topic", 5, ("topic", "same topic")),
            ("one_topic_in_other_case", "&topic=Same Topic", 5, ("topic", "same topic")),
            ("no_topic", "&topic=", 1, ("topic", "")),
            ("active", "&active=true", 5, ("active", True)),
            ("inactive", "&active=false", 1, ("active", False)),
        ]
    )
    def test_list_pages_without_overlap(
        self, _name: str, filters: str, expected: int, field_value: tuple[str, object] | None
    ) -> None:
        prompts = [{"prompt": f"q{i}?", "topic": "same topic"} for i in range(5)] + [{"prompt": "untopiced?"}]
        self.client.post(f"{self.url}bulk_import/", {"prompts": prompts}, format="json")
        untopiced = next(row for row in self.client.get(self.url).json()["results"] if row["topic"] == "")
        self.client.patch(f"{self.url}{untopiced['id']}/", {"active": False}, format="json")

        first = self.client.get(f"{self.url}?limit=3{filters}").json()
        second = self.client.get(f"{self.url}?limit=3&offset=3{filters}").json()

        assert first["count"] == expected
        ids = [row["id"] for row in first["results"] + second["results"]]
        assert len(ids) == len(set(ids)) == expected
        if field_value is not None:
            field, value = field_value
            assert {row[field] for row in first["results"] + second["results"]} == {value}

    def test_topics_lists_each_topic_with_its_prompt_count(self) -> None:
        prompts = [{"prompt": "a?", "topic": "Replay"}, {"prompt": "b?", "topic": "replay"}, {"prompt": "c?"}]
        self.client.post(f"{self.url}bulk_import/", {"prompts": prompts}, format="json")

        response = self.client.get(f"{self.url}topics/")

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json() == [{"topic": "", "prompts": 1}, {"topic": "Replay", "prompts": 2}]

    def _topic_fixture(self) -> dict[str, str]:
        ids = self._import_prompts(
            [
                {"prompt": "a?", "topic": "Pricing"},
                {"prompt": "b?", "topic": "pricing"},
                {"prompt": "c?", "topic": "Plans"},
                {"prompt": "d?"},
            ]
        )
        self._record_check(ids["a?"], "exa-answer", minutes_ago=10)
        self._record_check(ids["c?"], "exa-answer", minutes_ago=10)
        self.client.delete(f"{self.url}{ids['b?']}/")
        return ids

    def _topics_now(self) -> tuple[dict[str, str], list[str]]:
        prompts = dict(AEOPrompt.objects.for_team(self.team.id).values_list("prompt", "topic"))
        checks = sorted(AEOCitationCheck.objects.for_team(self.team.id).values_list("prompt_topic", flat=True))
        return prompts, checks

    @parameterized.expand(
        [
            ("rename", "topics/rename/", {"topic": "PRICING", "new_topic": " Cost "}, "Cost"),
            ("rename_letter_case", "topics/rename/", {"topic": "pricing", "new_topic": "PRICING"}, "PRICING"),
            ("merge_keeps_the_target_spelling", "topics/merge/", {"topic": "pricing", "into_topic": "plans"}, "Plans"),
            ("remove", "topics/remove/", {"topic": "Pricing"}, ""),
        ]
    )
    def test_topic_edits_relabel_every_prompt_and_past_check_of_the_topic(
        self, _name: str, path: str, body: dict, expected: str
    ) -> None:
        create_own_brand(self.team, "example.com")
        self._topic_fixture()
        assert {row["topic"] for row in self.client.get(f"{self.url}overview/").json()["topics"]} == {
            "",
            "Plans",
            "Pricing",
        }

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(f"{self.url}{path}", body, format="json")

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json() == {"prompts": 2, "checks": 1}
        prompts, checks = self._topics_now()
        assert prompts == {"a?": expected, "b?": expected, "c?": "Plans", "d?": ""}
        assert checks == sorted([expected, "Plans"])
        # The topic is not part of a version, so the edit leaves every prompt on its first and only version.
        assert set(AEOPrompt.objects.for_team(self.team.id).values_list("current_version", flat=True)) == {1}
        assert AEOPromptVersion.objects.for_team(self.team.id).count() == 4
        # The overview reads a stored result, so a missing bump would still show the old topic here.
        assert {row["topic"] for row in self.client.get(f"{self.url}overview/").json()["topics"]} == {
            "",
            "Plans",
            expected,
        }

    @parameterized.expand(
        [
            ("rename_onto_another_topic", "topics/rename/", {"topic": "Pricing", "new_topic": "plans"}, 409),
            ("rename_a_missing_topic", "topics/rename/", {"topic": "Support", "new_topic": "Help"}, 404),
            ("rename_to_blank", "topics/rename/", {"topic": "Pricing", "new_topic": "   "}, 400),
            ("merge_into_itself", "topics/merge/", {"topic": "Pricing", "into_topic": "PRICING"}, 400),
            ("merge_into_a_missing_topic", "topics/merge/", {"topic": "Pricing", "into_topic": "Support"}, 404),
            ("remove_a_missing_topic", "topics/remove/", {"topic": "Support"}, 404),
            ("remove_no_topic", "topics/remove/", {"topic": ""}, 400),
            # Renaming a topic to its own name would rewrite every past check and change nothing.
            ("rename_to_the_same_name", "topics/rename/", {"topic": "Plans", "new_topic": "Plans"}, 400),
            # A rename relabels archived prompts too, so a name only archived prompts hold is taken.
            ("rename_onto_an_archived_topic", "topics/rename/", {"topic": "Plans", "new_topic": "BILLING"}, 409),
        ]
    )
    def test_refused_topic_edits_change_nothing(self, _name: str, path: str, body: dict, expected: int) -> None:
        self._topic_fixture()
        archived = self._import_prompts([{"prompt": "e?", "topic": "Billing"}])["e?"]
        self.client.delete(f"{self.url}{archived}/")
        before = self._topics_now()

        response = self.client.post(f"{self.url}{path}", body, format="json")

        assert response.status_code == expected, response.json()
        assert self._topics_now() == before

    @patch("posthog.rate_limit.is_rate_limit_enabled", return_value=True)
    def test_topic_relabels_are_throttled_for_the_whole_project(self, _rate_limit_enabled: MagicMock) -> None:
        self._topic_fixture()
        cache.clear()
        self.addCleanup(cache.clear)

        # Each relabel rewrites the topic's past checks, so even a session in the browser has a budget.
        with patch.object(AEOTopicRelabelBurstRateThrottle, "rate", "2/minute"):
            statuses = [
                self.client.post(
                    f"{self.url}topics/rename/", {"topic": old, "new_topic": new}, format="json"
                ).status_code
                for old, new in [("Plans", "Cost"), ("Cost", "Plans"), ("Plans", "Cost")]
            ]

        assert statuses == [status.HTTP_200_OK, status.HTTP_200_OK, status.HTTP_429_TOO_MANY_REQUESTS]

    def test_bulk_set_topic_changes_only_the_chosen_prompts(self) -> None:
        ids = self._topic_fixture()

        response = self.client.post(
            f"{self.url}bulk_set_topic/", {"prompt_ids": [ids["a?"], ids["d?"]], "topic": " PLANS "}, format="json"
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json() == {"prompts": 2, "checks": 0}
        prompts, checks = self._topics_now()
        # A new spelling of an existing topic joins it, and the past checks keep the topic they ran with.
        assert prompts == {"a?": "Plans", "b?": "pricing", "c?": "Plans", "d?": "Plans"}
        assert checks == ["Plans", "Pricing"]
        assert AEOPromptVersion.objects.for_team(self.team.id).count() == 4

        self.client.post(f"{self.url}bulk_set_topic/", {"prompt_ids": [ids["a?"]], "topic": ""}, format="json")
        assert self._topics_now()[0]["a?"] == ""

    @parameterized.expand([("archived_prompt", "b?", 400), ("prompt_of_another_project", None, 404)])
    def test_bulk_set_topic_refuses_the_whole_request(self, _name: str, other: str | None, expected: int) -> None:
        ids = self._topic_fixture()
        before = self._topics_now()
        other_id = ids[other] if other else str(uuid.uuid4())

        response = self.client.post(
            f"{self.url}bulk_set_topic/", {"prompt_ids": [ids["a?"], other_id], "topic": "Support"}, format="json"
        )

        assert response.status_code == expected, response.json()
        assert self._topics_now() == before

    def test_list_returns_the_latest_check_per_engine(self) -> None:
        create_own_brand(self.team, "example.com")
        prompts = [{"prompt": "checked?", "topic": "a"}, {"prompt": "never checked?", "topic": "b"}]
        self.client.post(f"{self.url}bulk_import/", {"prompts": prompts}, format="json")
        ids = {row["prompt"]: row["id"] for row in self.client.get(self.url).json()["results"]}
        checked_id = ids["checked?"]
        self._record_check(checked_id, "exa-answer", minutes_ago=60, cited=True, search_queries=["older search"])
        self._record_check(
            checked_id, "exa-answer", minutes_ago=5, cited=False, search_queries=["checked 2026", "checked review"]
        )
        self._record_check(checked_id, "claude-web-search", minutes_ago=90, check_failed=True)
        self._record_check(checked_id, "claude-web-search", minutes_ago=30, cited=True, position=2)
        self._record_check(
            checked_id, "openai-no-search", minutes_ago=1, mode="no_search", answer_text="Example, from memory."
        )

        listed = {row["prompt"]: row for row in self.client.get(self.url).json()["results"]}
        retrieved = self.client.get(f"{self.url}{checked_id}/").json()

        for row in (listed["checked?"], retrieved):
            latest = {check["engine"]: check for check in row["latest_checks"]}
            assert len(row["latest_checks"]) == 3
            # A no-search engine never cites, so its column reads the mention instead.
            no_search = latest["openai-no-search"]
            assert (no_search["mode"], no_search["cited"], no_search["mentioned"]) == ("no_search", False, True)
            assert (latest["exa-answer"]["cited"], latest["exa-answer"]["check_failed"]) == (False, False)
            assert (latest["claude-web-search"]["cited"], latest["claude-web-search"]["check_failed"]) == (True, False)
            assert (
                latest["exa-answer"]["target_best_position"],
                latest["claude-web-search"]["target_best_position"],
            ) == (None, 2)
            assert latest["exa-answer"]["search_queries"] == ["checked 2026", "checked review"]
            # An answer with no text reads as not mentioned, never null.
            assert latest["exa-answer"]["mentioned"] is False
            assert latest["claude-web-search"]["search_queries"] == []
        assert listed["never checked?"]["latest_checks"] == []

    @parameterized.expand(
        [
            ("defaults", {}, ["cited long ago?", "edited again?", "never cited?"]),
            # claude-web-search cites "cited?", but exa-answer never does.
            ("one_engine", {"engine": "exa-answer"}, ["cited long ago?", "cited?", "edited again?", "never cited?"]),
            # The window reaches the citation of 40 days ago.
            ("longer_window", {"date_from": "-60d"}, ["edited again?", "never cited?"]),
        ]
    )
    def test_list_needs_improvement_keeps_answered_prompts_without_a_recent_citation(
        self, _name: str, query: dict[str, str], expected: list[str]
    ) -> None:
        texts = ["cited?", "never cited?", "only failed?", "cited long ago?", "never checked?"]
        self.client.post(f"{self.url}bulk_import/", {"prompts": [{"prompt": t} for t in texts]}, format="json")
        ids = {row["prompt"]: row["id"] for row in self.client.get(self.url).json()["results"]}
        self._record_check(ids["cited?"], "exa-answer", minutes_ago=10, cited=False)
        self._record_check(ids["cited?"], "claude-web-search", minutes_ago=10, cited=True)
        self._record_check(ids["never cited?"], "exa-answer", minutes_ago=10, cited=False)
        self._record_check(ids["only failed?"], "exa-answer", minutes_ago=10, check_failed=True)
        self._record_check(ids["cited long ago?"], "exa-answer", minutes_ago=60 * 24 * 40, cited=True)
        self._record_check(ids["cited long ago?"], "exa-answer", minutes_ago=10, cited=False)
        self._record_check(ids["never checked?"], "openai-no-search", minutes_ago=10, mode="no_search")
        # A citation on the old wording must not hide a current wording that no engine cites.
        self.client.post(f"{self.url}bulk_import/", {"prompts": [{"prompt": "edited?"}]}, format="json")
        edited_id = next(row["id"] for row in self.client.get(self.url).json()["results"] if row["prompt"] == "edited?")
        self._record_check(edited_id, "exa-answer", minutes_ago=20, cited=True)
        self.client.patch(f"{self.url}{edited_id}/", {"prompt": "edited again?"}, format="json")
        self._record_check(edited_id, "exa-answer", minutes_ago=10, cited=False)

        response = self.client.get(self.url, {"needs_improvement": "true", **query}).json()

        assert sorted(row["prompt"] for row in response["results"]) == expected
        assert response["count"] == len(expected)

    def _record_coverage_set(self) -> dict[str, str]:
        create_own_brand(self.team, "example.com")
        with team_scope(self.team.pk):
            for name, domain, status_ in [("Acme", "acme.co.uk", "confirmed"), ("Rival", "rival.io", "suggested")]:
                AEOBrand.objects.create(
                    team=self.team, name=name, domain=domain, kind="competitor", status=status_, source="manual"
                )
        # Another project tracks the same competitor and confirms Rival. Neither may change this project's list.
        other_team = Team.objects.create(organization=self.organization, name="Other")
        with team_scope(other_team.pk):
            for domain in ["acme.co.uk", "rival.io"]:
                AEOBrand.objects.create(
                    team=other_team, name=domain, domain=domain, kind="competitor", status="confirmed", source="manual"
                )
        texts = [
            "competitors only?",
            "shared?",
            "own?",
            "neither?",
            "rival only?",
            "competitors only long ago?",
            "never checked?",
        ]
        ids = self._import_prompts([{"prompt": text} for text in texts])
        self._record_check(ids["competitors only?"], "exa-answer", minutes_ago=10, answer_text="Acme is popular.")
        self._record_check(
            ids["competitors only?"], "claude-web-search", minutes_ago=10, answer_text="Nobody stands out."
        )
        self._record_check(ids["shared?"], "exa-answer", minutes_ago=10, answer_text="Example beats Acme.")
        self._record_check(ids["shared?"], "claude-web-search", minutes_ago=10, answer_text="Nobody stands out.")
        self._record_check(ids["own?"], "exa-answer", minutes_ago=10, answer_text="Try example.")
        self._record_check(ids["own?"], "claude-web-search", minutes_ago=10, answer_text="Nobody stands out.")
        self._record_check(ids["own?"], "claude-web-search", minutes_ago=20, check_failed=True)
        self._record_check(ids["neither?"], "exa-answer", minutes_ago=10, answer_text="Nobody stands out.")
        # Rival is only suggested while Acme is confirmed, so it isn't a tracked competitor.
        self._record_check(ids["rival only?"], "exa-answer", minutes_ago=10, answer_text="Rival is fine.")
        self._record_check(
            ids["competitors only long ago?"], "exa-answer", minutes_ago=60 * 24 * 40, answer_text="Acme wins."
        )
        return ids

    @parameterized.expand(
        [
            ("competitors_only", {"coverage": "competitors_only"}, ["competitors only?"]),
            ("shared", {"coverage": "shared"}, ["shared?"]),
            ("own_only", {"coverage": "own_only"}, ["own?"]),
            ("own_named", {"coverage": "own_named"}, ["own?", "shared?"]),
            ("neither", {"coverage": "neither"}, ["neither?", "rival only?"]),
            (
                "competitors_only_longer_window",
                {"coverage": "competitors_only", "date_from": "-60d"},
                ["competitors only long ago?", "competitors only?"],
            ),
            ("competitors_only_one_engine", {"coverage": "competitors_only", "engine": "claude-web-search"}, []),
            ("competitor_brand", {"brand": "acme.co.uk"}, ["competitors only?", "shared?"]),
            ("own_brand", {"brand": "example.com"}, ["own?", "shared?"]),
            ("untracked_brand", {"brand": "rival.io"}, ["rival only?"]),
            ("brand_outside_the_catalog", {"brand": "unknown.org"}, []),
            ("brand_and_coverage", {"brand": "acme.co.uk", "coverage": "shared"}, ["shared?"]),
        ]
    )
    def test_list_filters_on_who_the_answers_named(
        self, _name: str, query: dict[str, str], expected: list[str]
    ) -> None:
        self._record_coverage_set()

        response = self.client.get(self.url, query).json()

        assert sorted(row["prompt"] for row in response["results"]) == expected
        assert response["count"] == len(expected)
        # Only a caller that shows the brands asks for them, so the others skip the reads.
        assert [row["brand_coverage"] for row in response["results"]] == [None] * len(expected)

    def test_competitors_only_counts_the_competitors_the_rankings_derive_until_the_catalog_has_some(self) -> None:
        create_own_brand(self.team, "example.com")
        with team_scope(self.team.pk):
            AEOBrand.objects.create(
                team=self.team, name="Acme", domain="acme.co.uk", kind="unknown", status="suggested", source="citations"
            )
        ids = self._import_prompts([{"prompt": "competitors only?"}, {"prompt": "own?"}])
        self._record_check(
            ids["competitors only?"],
            "exa-answer",
            minutes_ago=10,
            answer_text="Acme is popular.",
            cited_urls=["https://acme.co.uk/"],
        )
        self._record_check(ids["own?"], "exa-answer", minutes_ago=10, answer_text="Try example.")

        competitors_only = self.client.get(
            self.url, {"coverage": "competitors_only", "include_brand_coverage": "true"}
        ).json()["results"]

        assert [
            (row["prompt"], [mention["domain"] for mention in row["brand_coverage"]["brands"]])
            for row in competitors_only
        ] == [("competitors only?", ["acme.co.uk"])]
        rankings = self.client.get(f"/api/projects/{self.team.id}/aeo_prompts/rankings/", {"branded": "all"}).json()
        assert [brand["domain"] for brand in rankings["brands"] if not brand["is_target"]] == ["acme.co.uk"]

    def test_brand_filter_finds_a_catalog_brand_on_a_publisher_subdomain(self) -> None:
        create_own_brand(self.team, "example.com")
        with team_scope(self.team.pk):
            AEOBrand.objects.create(
                team=self.team,
                name="Hacker News",
                domain="news.ycombinator.com",
                kind="competitor",
                status="confirmed",
                source="manual",
            )
        ids = self._import_prompts([{"prompt": "forum?"}, {"prompt": "other?"}])
        self._record_check(ids["forum?"], "exa-answer", minutes_ago=10, answer_text="Hacker News is popular.")
        self._record_check(ids["other?"], "exa-answer", minutes_ago=10, answer_text="Nobody stands out.")

        response = self.client.get(self.url, {"brand": "news.ycombinator.com"}).json()

        assert [row["prompt"] for row in response["results"]] == ["forum?"]

    @parameterized.expand(
        [
            ("competitors_only_with_brands", "competitors_only", True, 0, ["competitors only?"], 1),
            ("own_named", "own_named", False, 0, ["own?", "shared?"], 0),
            ("own_named_with_brands", "own_named", True, 0, ["own?", "shared?"], 1),
            ("own_named_with_brands_past_the_last_page", "own_named", True, 50, [], 0),
        ]
    )
    def test_a_coverage_page_resolves_the_tracked_competitors_at_most_once(
        self, _name: str, coverage: str, with_brands: bool, offset: int, expected: list[str], resolves: int
    ) -> None:
        self._record_coverage_set()

        with patch.object(
            prompt_coverage, "ranked_competitors", wraps=prompt_coverage.ranked_competitors
        ) as ranked_competitors:
            response = self.client.get(
                self.url,
                {
                    "coverage": coverage,
                    "offset": str(offset),
                    **({"include_brand_coverage": "true"} if with_brands else {}),
                },
            )

        assert sorted(row["prompt"] for row in response.json()["results"]) == expected
        # The own brand alone needs no competitors, so only a page that shows the brands resolves them.
        assert ranked_competitors.call_count == resolves

    def _fresh_coverage_buckets(self) -> None:
        TEST_clear_clients()
        TEST_reset_scripts()
        self.addCleanup(TEST_clear_clients)
        self.addCleanup(TEST_reset_scripts)

    # The general API throttles stay off in these tests, so they show the coverage budget applies without them.
    @parameterized.expand(
        [
            ("coverage", {"coverage": "competitors_only"}, True),
            ("brand", {"brand": "acme.co.uk"}, True),
            ("brand_coverage", {"include_brand_coverage": "true"}, True),
            ("plain_page", {}, False),
        ]
    )
    def test_coverage_reads_spend_the_project_budget(self, _name: str, query: dict[str, str], throttled: bool) -> None:
        self._fresh_coverage_buckets()

        with patch.object(coverage_budget, "PROJECT_BUDGET", Budget(burst=2, per_hour=1)):
            statuses = [self.client.get(self.url, query).status_code for _ in range(3)]

        assert statuses[-1] == (status.HTTP_429_TOO_MANY_REQUESTS if throttled else status.HTTP_200_OK)
        assert statuses[:2] == [status.HTTP_200_OK, status.HTTP_200_OK]

    def test_one_reader_over_their_coverage_limit_leaves_the_project_budget_to_others(self) -> None:
        self._fresh_coverage_buckets()
        query = {"include_brand_coverage": "true"}
        colleague = self._create_user("colleague@example.com")

        with (
            patch.object(coverage_budget, "READER_BUDGET", Budget(burst=2, per_hour=1)),
            patch.object(coverage_budget, "PROJECT_BUDGET", Budget(burst=3, per_hour=1)),
        ):
            own = [self.client.get(self.url, query).status_code for _ in range(4)]
            self.client.force_login(colleague)
            theirs = self.client.get(self.url, query).status_code

        assert own == [
            status.HTTP_200_OK,
            status.HTTP_200_OK,
            status.HTTP_429_TOO_MANY_REQUESTS,
            status.HTTP_429_TOO_MANY_REQUESTS,
        ]
        assert theirs == status.HTTP_200_OK

    def test_a_coverage_read_with_a_refused_range_spends_no_budget(self) -> None:
        self._fresh_coverage_buckets()
        query = {"include_brand_coverage": "true"}

        with patch.object(coverage_budget, "PROJECT_BUDGET", Budget(burst=1, per_hour=1)):
            refused = [self.client.get(self.url, {**query, "date_from": "-200d"}).status_code for _ in range(2)]
            allowed = self.client.get(self.url, query).status_code

        assert refused == [status.HTTP_400_BAD_REQUEST, status.HTTP_400_BAD_REQUEST]
        assert allowed == status.HTTP_200_OK

    def test_coverage_reads_share_one_budget_across_a_project_and_its_child_environment(self) -> None:
        self._fresh_coverage_buckets()
        child = Team.objects.create(organization=self.organization, name="child env", parent_team=self.team)
        query = {"include_brand_coverage": "true"}

        with patch.object(coverage_budget, "PROJECT_BUDGET", Budget(burst=2, per_hour=1)):
            statuses = [self.client.get(self.url, query).status_code for _ in range(2)]
            statuses.append(self.client.get(f"/api/projects/{child.id}/aeo_prompts/", query).status_code)

        assert statuses == [status.HTTP_200_OK, status.HTTP_200_OK, status.HTTP_429_TOO_MANY_REQUESTS]

    def test_concurrent_coverage_reads_cannot_both_take_the_last_token(self) -> None:
        self._fresh_coverage_buckets()
        with (
            patch.object(coverage_budget, "PROJECT_BUDGET", Budget(burst=1, per_hour=1)),
            admit_coverage_read(self.team.pk, self.user.pk),
            pytest.raises(CoverageReadRefused) as refused,
        ):
            with admit_coverage_read(self.team.pk, self._create_user("other@example.com").pk):
                pass

        assert refused.value.retry_after > 0 and not refused.value.unavailable

    def test_coverage_reads_past_the_in_flight_limit_wait_without_spending_the_budget(self) -> None:
        self._fresh_coverage_buckets()
        query = {"include_brand_coverage": "true"}

        with (
            patch.object(coverage_budget, "MAX_IN_FLIGHT", 1),
            patch.object(coverage_budget, "PROJECT_BUDGET", Budget(burst=3, per_hour=1)),
        ):
            with admit_coverage_read(self.team.pk, self._create_user("other@example.com").pk):
                refused = self.client.get(self.url, query)
            after = [self.client.get(self.url, query).status_code for _ in range(2)]

        assert (refused.status_code, refused.headers["Retry-After"]) == (status.HTTP_429_TOO_MANY_REQUESTS, "2")
        # The held read spent one token and the refused read gave its token back, so two are left for these.
        assert after == [status.HTTP_200_OK, status.HTTP_200_OK]

    @parameterized.expand(
        [
            ("reader_bucket", "consume", 0),
            ("project_bucket", "consume", 1),
            ("in_flight_slots", "eval", None),
        ]
    )
    def test_coverage_reads_are_refused_with_a_retry_when_redis_cannot_answer(
        self, _name: str, target: str, failing_call: int | None
    ) -> None:
        self._fresh_coverage_buckets()
        query = {"include_brand_coverage": "true"}
        if target == "consume":
            calls = iter(range(2))
            real_consume = coverage_budget.consume
            failure = patch.object(
                coverage_budget,
                "consume",
                side_effect=lambda key, budget, **kwargs: (
                    BucketUnavailable(error="down")
                    if next(calls) == failing_call
                    else real_consume(key, budget, **kwargs)
                ),
            )
        else:
            client = coverage_budget.get_client(
                socket_timeout=coverage_budget.ADMISSION_REDIS_TIMEOUT_SECONDS,
                socket_connect_timeout=coverage_budget.ADMISSION_REDIS_TIMEOUT_SECONDS,
            )
            failure = patch.object(client, "eval", side_effect=RedisError)

        with failure, patch.object(coverage_budget, "refund", wraps=coverage_budget.refund) as refund:
            refused = self.client.get(self.url, query)
            plain = self.client.get(self.url).status_code

        assert (refused.status_code, refused.headers["Retry-After"]) == (status.HTTP_503_SERVICE_UNAVAILABLE, "5")
        assert plain == status.HTTP_200_OK
        assert refund.call_count == 0

    def test_one_reader_cannot_hold_every_coverage_slot(self) -> None:
        self._fresh_coverage_buckets()
        query = {"include_brand_coverage": "true"}
        colleague = self._create_user("colleague@example.com")

        with contextlib.ExitStack() as held:
            for _ in range(coverage_budget.READER_MAX_IN_FLIGHT):
                held.enter_context(admit_coverage_read(self.team.pk, self.user.pk))
            own = self.client.get(self.url, query).status_code
            self.client.force_login(colleague)
            theirs = self.client.get(self.url, query).status_code

        assert (own, theirs) == (status.HTTP_429_TOO_MANY_REQUESTS, status.HTTP_200_OK)

    def test_every_statement_of_a_coverage_read_runs_capped(self) -> None:
        self._fresh_coverage_buckets()
        self._record_coverage_set()
        query = {"coverage": "competitors_only", "include_brand_coverage": "true"}

        with CaptureQueriesContext(connection) as captured:
            response = self.client.get(self.url, query)

        assert response.status_code == status.HTTP_200_OK
        statements = [query["sql"] for query in captured.captured_queries]
        cap = next(i for i, sql in enumerate(statements) if sql.startswith("SET LOCAL statement_timeout"))
        assert not [sql for sql in statements[:cap] if "posthog_aeo" in sql]

    def test_a_coverage_read_past_its_deadline_stops_before_its_slot_can_expire(self) -> None:
        self._fresh_coverage_buckets()
        self._record_coverage_set()
        query = {"coverage": "competitors_only", "include_brand_coverage": "true"}

        with patch.object(coverage_budget, "READ_DEADLINE_SECONDS", 0):
            late = self.client.get(self.url, query)
            plain = self.client.get(self.url).status_code

        assert (late.status_code, late.headers["Retry-After"]) == (status.HTTP_503_SERVICE_UNAVAILABLE, "5")
        assert plain == status.HTTP_200_OK
        statement_seconds = prompt_coverage.COVERAGE_STATEMENT_TIMEOUT_MS / 1000
        assert coverage_budget.READ_DEADLINE_SECONDS + statement_seconds < coverage_budget.IN_FLIGHT_TTL_SECONDS

    @parameterized.expand([("matching", "_MATCHING_PROMPTS_SQL"), ("totals", "_PROMPT_TOTALS_SQL")])
    def test_coverage_reads_each_brand_row_once(self, _name: str, statement: str) -> None:
        sql = getattr(prompt_coverage, statement).format(having="bool_or(competitor_named)")
        params: dict[str, Any] = {
            "team_id": self.team.pk,
            "since": timezone.now() - dt.timedelta(days=30),
            "until": timezone.now(),
            "engine": None,
            "brand_ids": [uuid.uuid4()],
            "prompt_ids": None,
        }
        with connection.cursor() as cursor:
            cursor.execute(f"EXPLAIN {sql}", params)
            plan = "\n".join(row[0] for row in cursor.fetchall())

        # A correlated subquery over the brand rows runs once per answered check, so the read grows with the
        # answered checks times the brand rows in the window.
        assert "SubPlan" not in plan

    @parameterized.expand(
        [
            (
                "with_own_brand",
                {},
                {
                    "competitors only?": (0.5, [("acme.co.uk", 0.5)]),
                    "shared?": (0.5, [("example.com", 0.5), ("acme.co.uk", 0.5)]),
                    "own?": (0.5, [("example.com", 0.5)]),
                    "neither?": (0.0, []),
                },
            ),
            (
                "exclude_own_brand",
                {"exclude_own_brand": "true"},
                {
                    "competitors only?": (0.5, [("acme.co.uk", 0.5)]),
                    "shared?": (0.5, [("acme.co.uk", 0.5)]),
                    "own?": (0.0, []),
                    "neither?": (0.0, []),
                },
            ),
        ]
    )
    def test_list_carries_the_tracked_brands_each_prompt_named(
        self, _name: str, query: dict[str, str], expected: dict[str, tuple[float, list[tuple[str, float]]]]
    ) -> None:
        self._record_coverage_set()

        listed = {
            row["prompt"]: row
            for row in self.client.get(self.url, {"limit": "100", "include_brand_coverage": "true", **query}).json()[
                "results"
            ]
        }

        assert {
            prompt: (
                listed[prompt]["brand_coverage"]["relevancy"],
                [(mention["domain"], mention["share"]) for mention in listed[prompt]["brand_coverage"]["brands"]],
            )
            for prompt in expected
        } == expected
        assert listed["shared?"]["brand_coverage"]["own_mentioned"] is True
        assert listed["shared?"]["brand_coverage"]["competitor_mentioned"] is True
        assert listed["own?"]["brand_coverage"]["answers"] == 2
        assert listed["competitors only long ago?"]["brand_coverage"] is None
        assert listed["never checked?"]["brand_coverage"] is None

    def test_the_own_brand_mention_names_one_brand_however_many_own_domains(self) -> None:
        self._record_coverage_set()
        for index in range(3):
            create_own_brand(self.team, f"sister{index}.dev")

        shared = next(
            row
            for row in self.client.get(self.url, {"limit": "100", "include_brand_coverage": "true"}).json()["results"]
            if row["prompt"] == "shared?"
        )

        own = [mention for mention in shared["brand_coverage"]["brands"] if mention["is_own"]]
        assert len(own) == 1
        assert own[0]["name"] in {"example", "sister0", "sister1", "sister2"}

    @parameterized.expand(
        [
            (
                "brand_from_a_subdomain_target",
                ["docs.example.com"],
                ["Is EXAMPLE's replay fast?", "how does example.com price replay?", "is example good for funnels?"],
            ),
            ("no_brand", [], []),
        ]
    )
    def test_list_flags_branded_prompts_and_filters_on_them(
        self, _name: str, target_domains: list[str], expected_branded: list[str]
    ) -> None:
        texts = [
            "is example good for funnels?",
            "how does example.com price replay?",
            "Is EXAMPLE's replay fast?",
            "are examples of funnels useful?",
            "counterexample to funnels?",
            "best funnel tools?",
        ]
        self.client.post(f"{self.url}bulk_import/", {"prompts": [{"prompt": t} for t in texts]}, format="json")

        for domain in target_domains:
            create_own_brand(self.team, domain)
        listed = self.client.get(self.url).json()["results"]
        branded = self.client.get(self.url, {"branded": "true"}).json()
        non_branded = self.client.get(self.url, {"branded": "false"}).json()

        assert sorted(row["prompt"] for row in listed if row["branded"]) == expected_branded
        assert sorted(row["prompt"] for row in branded["results"]) == expected_branded
        assert branded["count"] == len(expected_branded)
        assert sorted(row["prompt"] for row in non_branded["results"]) == sorted(set(texts) - set(expected_branded))

    def test_list_query_count_does_not_grow_with_page_size(self) -> None:
        prompts = [{"prompt": f"q{i}?"} for i in range(4)]
        self.client.post(f"{self.url}bulk_import/", {"prompts": prompts}, format="json")
        for row in self.client.get(self.url).json()["results"]:
            self._record_check(row["id"], "exa-answer", minutes_ago=1)
            self._record_check(row["id"], "claude-web-search", minutes_ago=1)

        with CaptureQueriesContext(connection) as one_prompt:
            self.client.get(f"{self.url}?limit=1")
        with CaptureQueriesContext(connection) as four_prompts:
            self.client.get(f"{self.url}?limit=4")

        assert len(four_prompts.captured_queries) == len(one_prompt.captured_queries)

    @parameterized.expand(
        [
            ("overview", "overview/", "", 2),
            ("rankings", "rankings/", "", 2),
            ("movers", "movers/", "", 2),
            ("overview_date_range", "overview/", "?date_from=-3d", 1),
            ("rankings_date_range", "rankings/", "?date_from=-3d", 1),
            ("movers_date_range", "movers/", "?date_from=-3d", 1),
        ]
    )
    def test_a_repeated_set_level_read_runs_no_check_queries_until_the_data_changes(
        self, _name: str, path: str, query: str, expected: int
    ) -> None:
        def answers(body: dict) -> int:
            return body["current"]["checks"] if path == "overview/" else body["answers"]

        create_own_brand(self.team, "example.com")
        prompt_id = self._import_one_prompt()
        self._record_check(prompt_id, "exa-answer", minutes_ago=10 * 24 * 60, cited_urls=["https://rival.io/old"])
        self._record_check(prompt_id, "exa-answer", minutes_ago=30, cited_urls=["https://rival.io/a"])
        default = self.client.get(f"{self.url}{path}").json()
        first = self.client.get(f"{self.url}{path}{query}").json()

        with CaptureQueriesContext(connection) as repeated:
            again = self.client.get(f"{self.url}{path}{query}").json()
        with self.captureOnCommitCallbacks(execute=True):
            self._record_check(prompt_id, "exa-answer", minutes_ago=10, cited_urls=["https://rival.io/b"])
        after_write = self.client.get(f"{self.url}{path}{query}").json()

        assert answers(default) == 2
        assert answers(first) == expected
        assert again == first
        assert [q["sql"] for q in repeated.captured_queries if "posthog_aeo_citation_check" in q["sql"]] == []
        assert answers(after_write) == expected + 1

    @parameterized.expand(
        [
            ("overview", "overview/", False),
            ("rankings", "rankings/", False),
            ("overview_from_run_stats", "overview/", True),
            ("rankings_from_run_stats", "rankings/", True),
        ]
    )
    def test_current_prompts_leaves_out_the_answers_to_archived_prompts(
        self, _name: str, path: str, run_stats_written: bool
    ) -> None:
        def answers(body: dict) -> int:
            return body["current"]["checks"] if path == "overview/" else body["answers"]

        create_own_brand(self.team, "example.com")
        self.client.post(
            f"{self.url}bulk_import/", {"prompts": [{"prompt": "archived?"}, {"prompt": "current?"}]}, format="json"
        )
        ids = {row["prompt"]: row["id"] for row in self.client.get(self.url).json()["results"]}
        for prompt_id in ids.values():
            self._record_check(prompt_id, "exa-answer", minutes_ago=30, cited_urls=["https://rival.io/a"])
        AEOPrompt.objects.for_team(self.team.id).filter(id=ids["archived?"]).update(archived_at=timezone.now())
        if run_stats_written:
            with self.captureOnCommitCallbacks(execute=True):
                run_stats.write_pending_run_stats(self.team.pk)
            assert run_stats.ready(self.team.pk, timezone_name=self.team.timezone)

        assert answers(self.client.get(f"{self.url}{path}").json()) == 2
        assert answers(self.client.get(f"{self.url}{path}?current_prompts=true").json()) == 1

    def test_refresh_stores_the_views_the_page_opens_on(self) -> None:
        create_own_brand(self.team, "example.com")
        self._record_check(self._import_one_prompt(), "exa-answer", minutes_ago=30)

        refresh_stored_results(self.team.id, timezone_name=self.team.timezone)

        with CaptureQueriesContext(connection) as queries:
            overview = self.client.get(f"{self.url}overview/").json()
            self.client.get(f"{self.url}rankings/")
            self.client.get(f"{self.url}movers/")
        assert overview["current"]["checks"] == 1
        assert [q["sql"] for q in queries.captured_queries if "posthog_aeo_citation_check" in q["sql"]] == []

    @parameterized.expand(
        [
            ("prompt_list", "", ["answer_text"]),
            (
                "overview",
                "overview/",
                ["answer_text", "prompt_text", "search_queries", "cited_urls", "top_cited_domains"],
            ),
            (
                "movers",
                "movers/",
                ["answer_text", "prompt_text", "search_queries", "cited_urls", "top_cited_domains"],
            ),
        ]
    )
    def test_set_level_reads_never_load_the_wide_columns(self, _name: str, path: str, wide_columns: list[str]) -> None:
        create_own_brand(self.team, "example.com")
        self._record_check(
            self._import_one_prompt(),
            "exa-answer",
            minutes_ago=1,
            answer_text="Try Example.",
            cited_urls=["https://rival.io/a"],
            search_queries=["best tool"],
        )

        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(f"{self.url}{path}")

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert [
            query["sql"] for query in queries.captured_queries if any(column in query["sql"] for column in wide_columns)
        ] == []

    @parameterized.expand([("all_engines", "", ["c", "b", "a"]), ("one_engine", "&engine=exa-answer", ["c", "a"])])
    def test_checks_list_history_newest_first_in_pages(self, _name: str, filters: str, expected: list[str]) -> None:
        prompt_id = self._import_one_prompt()
        self._record_check(prompt_id, "exa-answer", minutes_ago=30, answer_text="a")
        self._record_check(prompt_id, "claude-web-search", minutes_ago=20, answer_text="b")
        self._record_check(prompt_id, "exa-answer", minutes_ago=10, answer_text="c\nwith a line break")

        first = self.client.get(f"{self.url}{prompt_id}/checks/?limit=2{filters}").json()
        second = self.client.get(f"{self.url}{prompt_id}/checks/?limit=2&offset=2{filters}").json()

        assert first["count"] == len(expected)
        answers = [row["answer_snippet"] for row in first["results"] + second["results"]]
        assert [answer.split("\n")[0] for answer in answers] == expected
        assert answers[0] == "c\nwith a line break"

    @parameterized.expand(
        [
            (
                "since_drops_older_checks",
                "since={since}",
                status.HTTP_200_OK,
                [("exa-answer", "c"), ("claude-web-search", "b")],
            ),
            ("invalid_since", "since=yesterday", status.HTTP_400_BAD_REQUEST, None),
        ]
    )
    def test_checks_list_filters_by_date(
        self, _name: str, query: str, expected_status: int, expected: list[tuple[str, str | None]] | None
    ) -> None:
        prompt_id = self._import_one_prompt()
        self._record_check(prompt_id, "exa-answer", minutes_ago=30, answer_text="a")
        self._record_check(prompt_id, "claude-web-search", minutes_ago=20, answer_text="b")
        self._record_check(prompt_id, "exa-answer", minutes_ago=10, answer_text="c")
        since = (timezone.now() - dt.timedelta(minutes=25)).strftime("%Y-%m-%dT%H:%M:%SZ")

        response = self.client.get(f"{self.url}{prompt_id}/checks/?{query.format(since=since)}")

        assert response.status_code == expected_status, response.json()
        if expected is not None:
            assert response.json()["count"] == len(expected)
            assert [(row["engine"], row["answer_snippet"]) for row in response.json()["results"]] == expected

    def test_checks_list_returns_snippets_and_one_check_its_whole_answer(self) -> None:
        ids = self._import_prompts([{"prompt": "best replay tool?"}, {"prompt": "best analytics tool?"}])
        prompt_id = ids["best replay tool?"]
        long_answer = "Example records every session. " * 2_000
        long_id = self._record_check(prompt_id, "exa-answer", minutes_ago=10, answer_text=long_answer)
        self._record_check(prompt_id, "exa-answer", minutes_ago=20, answer_text="Rival does replay.")
        stored_id = self._record_check(prompt_id, "exa-answer", minutes_ago=30, answer_text="Rival is fine.")
        AEOCitationCheck.objects.for_team(self.team.id).filter(id=stored_id).update(
            answer_snippet="Stored when the check ran.", answer_truncated=True
        )

        listed = self.client.get(f"{self.url}{prompt_id}/checks/").json()["results"]
        one = self.client.get(f"{self.url}{prompt_id}/checks/{long_id}/")
        under_another_prompt = self.client.get(f"{self.url}{ids['best analytics tool?']}/checks/{long_id}/")

        assert [(row["answer_text"], row["answer_snippet"], row["answer_truncated"]) for row in listed] == [
            (None, long_answer[:300], True),
            (None, "Rival does replay.", False),
            (None, "Stored when the check ran.", True),
        ]
        assert one.status_code == status.HTTP_200_OK, one.json()
        assert (one.json()["answer_text"], one.json()["answer_truncated"]) == (long_answer, True)
        assert under_another_prompt.status_code == status.HTTP_404_NOT_FOUND

    @parameterized.expand([("default", "", 20), ("capped", "?limit=1000", 100)])
    def test_checks_page_size_is_bounded(self, _name: str, query: str, expected: int) -> None:
        prompt_id = self._import_one_prompt()
        with team_scope(self.team.pk):
            prompt = AEOPrompt.objects.get(id=prompt_id)
            AEOCitationCheck.objects.bulk_create(
                AEOCitationCheck(
                    team=self.team,
                    prompt=prompt,
                    run_id=uuid.uuid4(),
                    prompt_text=prompt.prompt,
                    prompt_source=prompt.prompt_source,
                    prompt_hash=prompt.prompt_hash,
                    prompt_version=prompt.current_version,
                    engine="exa-answer",
                    model="exa-answer",
                )
                for _ in range(101)
            )

        response = self.client.get(f"{self.url}{prompt_id}/checks/{query}").json()

        assert response["count"] == 101
        assert len(response["results"]) == expected

    @parameterized.expand(
        [
            ("checks", "get", "checks/", None),
            ("stats", "get", "stats/", None),
            ("versions", "get", "versions/", None),
            ("update", "patch", "", {"prompt": "taken over?"}),
            ("archive", "delete", "", None),
        ]
    )
    def test_another_teams_prompt_is_not_found(self, _name: str, method: str, suffix: str, body: dict | None) -> None:
        other_team = Team.objects.create(organization=self.organization, name="Other")
        other_check_id = create_citation_check(other_team, "other")
        with team_scope(other_team.pk):
            other_prompt_id = AEOCitationCheck.objects.get(id=other_check_id).prompt_id

        response = getattr(self.client, method)(f"{self.url}{other_prompt_id}/{suffix}", body, format="json")

        assert response.status_code == status.HTTP_404_NOT_FOUND
        with team_scope(other_team.pk):
            other_prompt = AEOPrompt.objects.get(id=other_prompt_id)
            assert (other_prompt.prompt, other_prompt.archived_at) == ("is other cited?", None)
            assert AEOPrompt.objects.count() == 1

    @time_machine.travel("2026-10-20T12:00:00Z", tick=False)
    def test_stats_count_checks_per_engine_and_per_day(self) -> None:
        create_own_brand(self.team, "example.com")
        prompt_id = self._import_one_prompt()
        day = 24 * 60
        self._record_check(prompt_id, "exa-answer", minutes_ago=10, cited=True, position=1)
        self._record_check(prompt_id, "exa-answer", minutes_ago=20, answer_text="Example Analytics is one option.")
        self._record_check(prompt_id, "exa-answer", minutes_ago=day, check_failed=True)
        self._record_check(prompt_id, "claude-web-search", minutes_ago=2 * day, cited=True, position=3)
        self._record_check(prompt_id, "claude-web-search", minutes_ago=40 * day)
        self._record_check(
            prompt_id, "openai-no-search", minutes_ago=30, mode="no_search", answer_text="Example is a good pick."
        )

        response = self.client.get(f"{self.url}{prompt_id}/stats/")

        assert response.status_code == status.HTTP_200_OK, response.json()
        stats = response.json()
        assert stats["total_checks"] == 6
        assert (stats["daily_from"], stats["daily_to"]) == ("2026-09-21", "2026-10-20")
        engines = {
            row["engine"]: (
                row["checks"],
                row["cited"],
                row["mentioned"],
                row["failed"],
                row["citation_rate"],
                row["mention_rate"],
            )
            for row in stats["engines"]
        }
        assert engines == {
            "openai-no-search": (1, 0, 1, 0, 0.0, 1.0),
            "claude-web-search": (2, 1, 1, 0, 0.5, 0.5),
            "exa-answer": (3, 1, 2, 1, 0.5, 1.0),
        }
        assert [
            (row["date"], row["engine"], row["checks"], row["cited"], row["mentioned"], row["failed"])
            for row in stats["daily"]
        ] == [
            ("2026-10-18", "claude-web-search", 1, 1, 1, 0),
            ("2026-10-19", "exa-answer", 1, 0, 0, 1),
            ("2026-10-20", "exa-answer", 2, 1, 2, 0),
            ("2026-10-20", "openai-no-search", 1, 0, 1, 0),
        ]
        assert {row["engine"]: row["avg_position"] for row in stats["engines"]} == {
            "openai-no-search": None,
            "claude-web-search": 3.0,
            "exa-answer": 1.0,
        }
        assert [row["avg_position"] for row in stats["daily"]] == [3.0, None, 1.0, None]
        assert stats["brand_names"] == ["example"]
        # Consensus and search words read web-search answers only, so the no-search answer adds nothing.
        assert (stats["consensus"], stats["top_words"]) == ([], [])
        assert [(row["engine"], row["unscored"]) for row in stats["sentiment"]] == [
            ("claude-web-search", 1),
            ("exa-answer", 2),
            ("openai-no-search", 1),
        ]

    @parameterized.expand(
        [
            ("brand_named_in_the_answer", {"answer_text": "Try Example Analytics for funnels."}, 1),
            ("brand_case_ignored", {"answer_text": "EXAMPLE ships session replay."}, 1),
            ("brand_inside_another_word", {"answer_text": "Counterexample: nothing fits."}, 0),
            ("cited_without_the_name_in_the_text", {"cited": True, "answer_text": "See [1]."}, 1),
            ("stored_flag_set", {"names_brand": True, "answer_text": "Nothing about the brand."}, 1),
            ("stored_flag_decides_over_the_text", {"names_brand": False, "answer_text": "Try Example."}, 0),
            ("failed_check", {"check_failed": True}, 0),
        ]
    )
    def test_stats_count_a_mention_when_the_answer_names_the_brand(
        self, _name: str, check: dict, expected_mentioned: int
    ) -> None:
        create_own_brand(self.team, "example.com")
        prompt_id = self._import_one_prompt()
        self._record_check(prompt_id, "exa-answer", minutes_ago=10, **check)

        stats = self.client.get(f"{self.url}{prompt_id}/stats/").json()

        assert [row["mentioned"] for row in stats["engines"]] == [expected_mentioned]
        assert [row["mentioned"] for row in stats["daily"]] == [expected_mentioned]

    def test_stats_count_brand_sentiment_per_engine_and_checks_expose_it(self) -> None:
        create_own_brand(self.team, "example.com")
        prompt_id = self._import_one_prompt()
        scored = self._record_check(prompt_id, "exa-answer", minutes_ago=10, answer_text="Example is great.")
        self._record_check(prompt_id, "exa-answer", minutes_ago=20, answer_text="Example is slow.")
        self._record_check(prompt_id, "exa-answer", minutes_ago=30, answer_text="Example exists.")
        self._record_check(prompt_id, "claude-web-search", minutes_ago=40, answer_text="Nothing about the brand.")
        with team_scope(self.team.pk):
            for text, label, score in (("great", "positive", 0.9), ("slow", "negative", 0.7)):
                AEOCitationCheck.objects.filter(answer_text__contains=text).update(
                    brand_sentiment=label, brand_sentiment_score=score
                )
            AEOCitationCheck.objects.filter(id=scored).update(
                brand_sentiment_sentences=[{"start": 0, "end": 17, "label": "positive", "score": 0.9}]
            )

        stats = self.client.get(f"{self.url}{prompt_id}/stats/").json()
        checks = self.client.get(f"{self.url}{prompt_id}/checks/?engine=exa-answer").json()["results"]

        assert [
            (row["engine"], row["positive"], row["neutral"], row["negative"], row["unscored"])
            for row in stats["sentiment"]
        ] == [("claude-web-search", 0, 0, 0, 0), ("exa-answer", 1, 0, 1, 1)]
        assert {check["id"]: (check["brand_sentiment"], check["brand_sentiment_score"]) for check in checks} == {
            scored: ("positive", 0.9),
            **{check["id"]: (check["brand_sentiment"], check["brand_sentiment_score"]) for check in checks[1:]},
        }
        assert [check["brand_sentiment"] for check in checks] == ["positive", "negative", None]
        assert [check["brand_sentiment_sentences"] for check in checks] == [
            [{"start": 0, "end": 17, "label": "positive", "score": 0.9}],
            [],
            [],
        ]

    @time_machine.travel("2026-10-20T12:00:00Z", tick=False)
    def test_stats_rank_engine_consensus_and_search_words_over_the_window(self) -> None:
        prompt_id = self._import_one_prompt()
        day = 24 * 60
        ours = "https://docs.example.com/product-analytics"
        rival = "https://rival.example.org/best-tools"
        self._record_check(
            prompt_id,
            "claude-web-search",
            minutes_ago=10,
            cited=True,
            cited_urls=[rival, ours, "https://rival.example.org/pricing", rival],
            search_queries=["Best product analytics tools", "product analytics for startups"],
        )
        self._record_check(
            prompt_id,
            "claude-web-search",
            minutes_ago=day,
            cited_urls=[rival],
            search_queries=["best product analytics tools"],
        )
        self._record_check(
            prompt_id,
            "openai-web-search",
            minutes_ago=2 * day,
            cited=True,
            cited_urls=["https://community.example.net/thread", ours],
            search_queries=["open source analytics"],
        )
        self._record_check(prompt_id, "exa-answer", minutes_ago=3 * day, cited_urls=[])
        self._record_check(prompt_id, "openai-web-search", minutes_ago=4 * day, check_failed=True)
        self._record_check(prompt_id, "openai-web-search", minutes_ago=40 * day, cited_urls=[rival, rival, rival])

        create_own_brand(self.team, "example.com")

        stats = self.client.get(f"{self.url}{prompt_id}/stats/").json()

        assert [(row["engine"], row["domain"], row["checks_citing"], row["checks"]) for row in stats["consensus"]] == [
            ("claude-web-search", "docs.example.com", 1, 2),
            ("claude-web-search", "rival.example.org", 2, 2),
            ("claude-web-search", "community.example.net", 0, 2),
            ("exa-answer", "docs.example.com", 0, 1),
            ("exa-answer", "rival.example.org", 0, 1),
            ("exa-answer", "community.example.net", 0, 1),
            ("openai-web-search", "docs.example.com", 1, 1),
            ("openai-web-search", "rival.example.org", 0, 1),
            ("openai-web-search", "community.example.net", 1, 1),
        ]
        assert [(row["word"], row["count"]) for row in stats["top_words"]] == [
            ("analytics", 4),
            ("product", 3),
            ("tools", 2),
            ("open", 1),
            ("source", 1),
            ("startups", 1),
        ]

    def test_engine_settings_start_from_defaults_and_drive_the_run_schedule(self) -> None:
        engines_url = f"/api/projects/{self.team.id}/aeo_engines/"
        with patch(
            "products.aeo.backend.engines.resolve_ai_gateway_config",
            return_value=SimpleNamespace(url="https://gw.test/v1", api_key="k"),
        ):
            listed = self.client.get(engines_url).json()
            updated = self.client.patch(
                f"{engines_url}openai-no-search/", {"enabled": True, "frequency": "weekly"}, format="json"
            )
            unknown = self.client.patch(f"{engines_url}not-an-engine/", {"enabled": True}, format="json")
            schedule = engine_schedule(self.team.id)

        defaults = {row["engine"]: (row["mode"], row["enabled"], row["frequency"]) for row in listed}
        assert defaults["claude-web-search"] == ("web_search", True, "daily")
        assert defaults["openai-no-search"] == ("no_search", False, "daily")
        assert updated.status_code == status.HTTP_200_OK, updated.json()
        assert (updated.json()["enabled"], updated.json()["frequency"]) == (True, "weekly")
        assert unknown.status_code == status.HTTP_404_NOT_FOUND
        assert [engine.name for engine in schedule.weekly] == ["openai-no-search"]
        assert "openai-no-search" not in [engine.name for engine in schedule.daily]

    def test_last_run_is_the_latest_run_of_the_team_that_ended(self) -> None:
        url = f"/api/projects/{self.team.id}/aeo_engines/last_run/"
        before_any_run = self.client.get(url)
        ended = dt.datetime(2026, 10, 20, 9, 0, tzinfo=dt.UTC)
        other_team = Team.objects.create(organization=self.organization)
        for team_id, ended_at in [
            (self.team.id, ended - dt.timedelta(days=1)),
            (self.team.id, ended),
            (self.team.id, None),
            (other_team.id, ended + dt.timedelta(hours=1)),
        ]:
            AEORun.objects.for_team(team_id, canonical=True).create(
                run_id=uuid.uuid4(), team_id=team_id, ended_at=ended_at, stats_requested_at=ended
            )

        response = self.client.get(url)

        assert before_any_run.json() == {"ended_at": None}
        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json() == {"ended_at": "2026-10-20T09:00:00Z"}

    @patch("posthog.rate_limit.is_rate_limit_enabled", return_value=True)
    def test_last_run_is_throttled_for_the_session_authenticated_ui(self, _rate_limit_enabled: MagicMock) -> None:
        cache.clear()
        self.addCleanup(cache.clear)

        with patch.object(AEOLastRunBurstRateThrottle, "rate", "2/minute"):
            statuses = [
                self.client.get(f"/api/projects/{self.team.id}/aeo_engines/last_run/").status_code for _ in range(3)
            ]

        assert statuses == [status.HTTP_200_OK, status.HTTP_200_OK, status.HTTP_429_TOO_MANY_REQUESTS]

    @time_machine.travel("2026-10-20T12:00:00Z", tick=False)
    def test_overview_counts_the_set_per_window_engine_and_topic(self) -> None:
        create_own_brand(self.team, "example.com")
        ids = self._import_prompts(
            [
                {"prompt": "funnels?", "topic": "Analytics"},
                {"prompt": "retention?", "topic": "analytics"},
                {"prompt": "replay?", "topic": ""},
                {"prompt": "flags?", "topic": "Flags"},
                {"prompt": "surveys?", "topic": "Surveys"},
            ]
        )
        self.client.patch(f"{self.url}{ids['retention?']}/", {"active": False}, format="json")
        self.client.delete(f"{self.url}{ids['flags?']}/")
        day = 24 * 60
        ours = "https://docs.example.com/funnels"
        rival = "https://rival.example.org/funnels"
        self._record_check(
            ids["funnels?"],
            "claude-web-search",
            minutes_ago=10,
            cited=True,
            position=1,
            cited_urls=[ours, rival],
            search_queries=["Funnel  tools", "example funnels"],
        )
        self._record_check(
            ids["funnels?"], "openai-web-search", minutes_ago=10, check_failed=True, search_queries=["funnel tools"]
        )
        self._record_check(
            ids["retention?"],
            "exa-answer",
            minutes_ago=day,
            answer_text="Example has retention.",
            search_queries=["funnel tools", "FUNNEL TOOLS"],
        )
        self._record_check(
            ids["replay?"],
            "claude-web-search",
            minutes_ago=2 * day,
            cited_urls=[rival, rival],
            search_queries=["session replay", " "],
        )
        self._record_check(
            ids["flags?"],
            "exa-answer",
            minutes_ago=3 * day,
            cited=True,
            position=1,
            cited_urls=[ours],
            search_queries=["funnel tools"],
        )
        self._record_check(ids["funnels?"], "claude-web-search", minutes_ago=35 * day, search_queries=["funnel tools"])
        self._record_check(ids["replay?"], "exa-answer", minutes_ago=40 * day, cited=True, position=4)
        self._record_check(ids["funnels?"], "claude-web-search", minutes_ago=70 * day, cited=True)
        # No-search answers never count toward the overview: every number below reads web-search checks only.
        no_search: list[tuple[str, str, int, str | None, bool]] = [
            ("funnels?", "openai-no-search", 20, "Example has funnels.", False),
            ("retention?", "openai-no-search", day, "Example tracks retention.", False),
            ("surveys?", "openai-no-search", day, "Try a survey tool.", False),
            ("surveys?", "openai-no-search", 2 * day, None, True),
            ("funnels?", "openai-no-search", 30, "Example, among others.", False),
            ("replay?", "openai-no-search", 40 * day, "Example records sessions.", False),
        ]
        for prompt, engine, minutes_ago, answer_text, failed in no_search:
            self._record_check(
                ids[prompt],
                engine,
                minutes_ago=minutes_ago,
                answer_text=answer_text,
                check_failed=failed,
                mode="no_search",
            )

        response = self.client.get(f"{self.url}overview/")

        assert response.status_code == status.HTTP_200_OK, response.json()
        overview = response.json()
        assert (overview["days"], overview["window_from"], overview["window_to"]) == (31, "2026-09-20", "2026-10-20")
        assert overview["prompts_tracked"] == 3
        assert (overview["target_domains"], overview["brand_names"]) == (["example.com"], ["example"])
        assert overview["current"] == {
            "checks": 5,
            "failed": 1,
            "cited": 2,
            "mentioned": 3,
            "prompts": 4,
            "prompts_cited": 2,
            "avg_position": 1.0,
            "citation_rate": 0.5,
            "mention_rate": 0.75,
        }
        assert [
            (row["date"], row["engine"], row["checks"], row["cited"], row["mentioned"], row["failed"])
            for row in overview["daily"]
        ] == [
            ("2026-10-17", "exa-answer", 1, 1, 1, 0),
            ("2026-10-18", "claude-web-search", 1, 0, 0, 0),
            ("2026-10-19", "exa-answer", 1, 0, 1, 0),
            ("2026-10-20", "claude-web-search", 1, 1, 1, 0),
            ("2026-10-20", "openai-web-search", 1, 0, 0, 1),
        ]
        assert overview["previous"] == {
            "checks": 2,
            "failed": 0,
            "cited": 1,
            "mentioned": 1,
            "prompts": 2,
            "prompts_cited": 1,
            "avg_position": 4.0,
            "citation_rate": 0.5,
            "mention_rate": 0.5,
        }
        assert [
            (row["engine"], row["checks"], row["failed"], row["cited"], row["mentioned"], row["prompts"])
            for row in overview["engines"]
        ] == [("claude-web-search", 2, 0, 1, 1, 2), ("exa-answer", 2, 0, 1, 2, 2), ("openai-web-search", 1, 1, 0, 0, 1)]
        assert [
            (
                row["topic"],
                row["active_prompts"],
                row["checks"],
                row["failed"],
                row["cited"],
                row["mentioned"],
                row["mention_rate"],
            )
            for row in overview["topics"]
        ] == [
            ("", 1, 1, 0, 0, 0, 0.0),
            ("Analytics", 1, 3, 1, 1, 2, 1.0),
            ("Flags", 0, 1, 0, 1, 1, 1.0),
            ("Surveys", 1, 0, 0, 0, 0, None),
        ]
        assert [
            (row["engine"], row["topic"], row["answers"], row["mentioned"], row["mention_rate"])
            for row in overview["engine_topics"]
        ] == [
            ("claude-web-search", "", 1, 0, 0.0),
            ("claude-web-search", "Analytics", 1, 1, 1.0),
            ("exa-answer", "Analytics", 1, 1, 1.0),
            ("exa-answer", "Flags", 1, 1, 1.0),
        ]
        assert [
            (row["domain"], row["answers"], row["share_of_answers"], row["is_target"])
            for row in overview["top_domains"]
        ] == [
            ("docs.example.com", 2, 0.5, True),
            ("rival.example.org", 2, 0.5, False),
        ]
        assert [
            (
                row["query"],
                row["prompts"],
                row["answers"],
                row["cited"],
                row["engines"],
                sorted(prompt["text"] for prompt in row["top_prompts"]),
            )
            for row in overview["top_searches"]
        ] == [
            ("funnel tools", 3, 3, 2, ["claude-web-search", "exa-answer"], ["flags?", "funnels?", "retention?"]),
            ("example funnels", 1, 1, 1, ["claude-web-search"], ["funnels?"]),
            ("session replay", 1, 1, 0, ["claude-web-search"], ["replay?"]),
        ]
        child = Team.objects.create(organization=self.organization, name="child env", parent_team=self.team)
        via_child = get_prompt_set_overview(child.id, timezone_name="UTC", date_from="-7d")
        assert [domain.domain for domain in via_child.top_domains] == ["docs.example.com", "rival.example.org"]
        assert [search.query for search in via_child.top_searches] == [
            "funnel tools",
            "example funnels",
            "session replay",
        ]

    @time_machine.travel("2026-10-20T12:00:00Z", tick=False)
    def test_search_detail_ranks_the_sites_and_searches_of_the_answers_that_ran_it(self) -> None:
        create_own_brand(self.team, "example.com")
        create_keywords(self.team.pk, ["pricing", "session replay"])
        ids = self._import_prompts([{"prompt": "pricing?"}, {"prompt": "cheapest?"}])
        rivals = [f"https://rival{index}.dev/" for index in range(11)]
        # Every rival is cited twice and the own site once, so it ranks below the top ten and still gets a row.
        self._record_check(
            ids["pricing?"],
            "openai-web-search",
            minutes_ago=60,
            cited_urls=rivals,
            search_queries=["acme pricing", "acme free tier"],
        )
        self._record_check(
            ids["cheapest?"],
            "openai-web-search",
            minutes_ago=120,
            cited=True,
            position=12,
            cited_urls=[*rivals, "https://docs.example.com/pricing"],
            search_queries=["Acme  Pricing", "acme free tier", "acme vs rival"],
        )
        # Left out: another engine when the request names one, a failed answer, and an answer that ran other searches.
        self._record_check(
            ids["pricing?"], "claude-web-search", minutes_ago=60, cited_urls=rivals, search_queries=["acme pricing"]
        )
        self._record_check(
            ids["pricing?"], "openai-web-search", minutes_ago=30, check_failed=True, search_queries=["acme pricing"]
        )
        self._record_check(
            ids["cheapest?"], "openai-web-search", minutes_ago=30, cited_urls=rivals, search_queries=["acme free tier"]
        )

        response = self.client.get(
            f"{self.url}search_detail/",
            {"search": "  ACME pricing ", "engine": "openai-web-search", "date_from": "-7d"},
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        detail = response.json()
        assert (detail["query"], detail["answers"], detail["prompts"], detail["cited"], detail["engines"]) == (
            "acme pricing",
            2,
            2,
            1,
            ["openai-web-search"],
        )
        assert (detail["domains_cited"], detail["target_rank"]) == (12, 12)
        assert [(row["domain"], row["share_of_answers"], row["is_target"]) for row in detail["domains"]] == [
            *[(f"rival{index}.dev", 1.0, False) for index in sorted(range(11), key=str)[:10]],
            ("example.com", 0.5, True),
        ]
        assert [(row["query"], row["answers"], row["share_of_answers"]) for row in detail["related_searches"]] == [
            ("acme free tier", 2, 1.0),
            ("acme vs rival", 1, 0.5),
        ]
        assert detail["keywords"] == ["pricing"]
        assert sorted(prompt["text"] for prompt in detail["top_prompts"]) == ["cheapest?", "pricing?"]

        # The generated client sends an unset filter as the text 'null', which counts every engine and topic.
        unfiltered = self.client.get(
            f"{self.url}search_detail/",
            {"search": "acme pricing", "engine": "null", "topic": "null", "date_from": "-7d"},
        ).json()
        assert (unfiltered["answers"], unfiltered["engines"]) == (3, ["claude-web-search", "openai-web-search"])

    @parameterized.expand(
        [
            ("read_scope", ["web_analytics:read"], status.HTTP_200_OK),
            ("other_scope", ["insight:read"], status.HTTP_403_FORBIDDEN),
        ]
    )
    def test_search_detail_reads_with_a_personal_api_key(self, _name: str, scopes: list[str], expected: int) -> None:
        # Session auth skips scope checks, so only a scoped key catches an action left out of the read actions.
        value = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            user=self.user, label="aeo read", secure_value=hash_key_value(value), scopes=scopes
        )
        self.client.logout()

        response = self.client.get(
            f"{self.url}search_detail/", {"search": "acme pricing"}, headers={"authorization": f"Bearer {value}"}
        )

        assert response.status_code == expected, response.json()

    @patch("posthog.rate_limit.is_rate_limit_enabled", return_value=True)
    def test_search_detail_is_throttled_for_the_session_authenticated_ui(self, _rate_limit_enabled: MagicMock) -> None:
        cache.clear()
        self.addCleanup(cache.clear)

        with patch.object(AEOSearchDetailBurstRateThrottle, "rate", "2/minute"):
            statuses = [
                self.client.get(f"{self.url}search_detail/", {"search": f"nonce {index}"}).status_code
                for index in range(3)
            ]

        assert statuses == [status.HTTP_200_OK, status.HTTP_200_OK, status.HTTP_429_TOO_MANY_REQUESTS]

    @parameterized.expand([("from_checks", False), ("from_run_stats", True)])
    @time_machine.travel("2026-10-20T12:00:00Z", tick=False)
    def test_overview_averages_the_own_brand_place_by_first_mention(self, _name: str, from_run_stats: bool) -> None:
        ids = self._import_prompts([{"prompt": "funnels?"}])
        create_own_brand(self.team, "example.com")
        with team_scope(self.team.pk):
            for name, kind, status in [
                ("Acme", "competitor", "confirmed"),
                ("Rival", "competitor", "suggested"),
                ("Skipped", "competitor", "ignored"),
                ("Daily", "publisher", "confirmed"),
            ]:
                AEOBrand.objects.create(
                    team=self.team, name=name, domain=f"{name.lower()}.io", kind=kind, status=status, source="manual"
                )
        for answer in [
            "Acme and Rival lead, then Example.",
            "Skipped and Daily say Example is first, then Acme.",
            "Example, then Acme, then Example again.",
            "Only Acme.",
        ]:
            self._record_check(ids["funnels?"], "claude-web-search", minutes_ago=10, answer_text=answer)
        self._record_check(ids["funnels?"], "claude-web-search", minutes_ago=10, check_failed=True)
        if from_run_stats:
            run_stats.write_pending_run_stats(self.team.pk)
            assert run_stats.ready(self.team.pk, timezone_name=self.team.timezone)

        overview = self.client.get(f"{self.url}overview/").json()

        assert overview["avg_mention_place"] == pytest.approx(5 / 3)
        assert overview["tracked_competitors"] == 2

    @time_machine.travel("2026-10-20T12:00:00Z", tick=False)
    def test_rankings_use_the_competitors_confirmed_in_the_catalog(self) -> None:
        ids = self._import_prompts([{"prompt": "funnels?"}])
        with team_scope(self.team.pk):
            AEOBrand.objects.create(
                team=self.team,
                name="Acme",
                domain="acme.co.uk",
                kind="competitor",
                status="confirmed",
                source="manual",
                aliases=["Acme Ltd!"],
            )
            AEOBrand.objects.create(
                team=self.team,
                name="Rival",
                domain="rival.io",
                kind="competitor",
                status="suggested",
                source="citations",
            )
        self._record_check(
            ids["funnels?"],
            "claude-web-search",
            minutes_ago=10,
            answer_text="Acme Ltd! is popular.",
            cited_urls=["https://rival.io/x"],
        )
        # The engine cited the brand past the hosts the check keeps: only its cited flag knows.
        self._record_check(ids["funnels?"], "exa-answer", minutes_ago=20, answer_text="Nothing here.", cited=True)

        create_own_brand(self.team, "example.com")
        rankings = self.client.get(f"{self.url}rankings/").json()

        assert rankings["competitors_confirmed"] is True
        assert [(row["domain"], row["name"], row["answers_mentioning"]) for row in rankings["brands"]] == [
            ("acme.co.uk", "Acme", 1),
            ("example.com", "example", 1),
        ]
        with team_scope(self.team.pk):
            catalog_ids = dict(AEOBrand.objects.values_list("domain", "id"))
        assert [row["brand_id"] for row in rankings["brands"]] == [
            str(catalog_ids["acme.co.uk"]),
            str(catalog_ids["example.com"]),
        ]
        sentiment_fields = ("sentiment_scored", "positive_share", "neutral_share", "negative_share")
        assert {row["domain"]: tuple(row[field] for field in sentiment_fields) for row in rankings["brands"]} == {
            "acme.co.uk": (0, None, None, None),
            "example.com": (0, None, None, None),
        }

        with team_scope(self.team.pk), self.captureOnCommitCallbacks(execute=True), transaction.atomic():
            AEOCheckBrand.objects.filter(team=self.team, brand__domain="acme.co.uk").update(sentiment="positive")
            checks = AEOCitationCheck.objects.filter(team=self.team)
            checks.filter(engine="claude-web-search").update(brand_sentiment="negative")
            checks.filter(engine="exa-answer").update(brand_sentiment="neutral")
            bump_data_version_on_commit(self.team.id)
        rankings = self.client.get(f"{self.url}rankings/").json()

        # A competitor's shares come from its own brand rows, not from the own brand's sentiment on the check.
        assert {row["domain"]: tuple(row[field] for field in sentiment_fields) for row in rankings["brands"]} == {
            "acme.co.uk": (1, 1.0, 0.0, 0.0),
            "example.com": (2, 0.0, 0.5, 0.5),
        }
        with CaptureQueriesContext(connection) as repeated:
            stored = self.client.get(f"{self.url}rankings/").json()
        # The second read loads the stored result, and the sentiment shares come back as they were stored.
        assert stored == rankings
        assert [q["sql"] for q in repeated.captured_queries if "posthog_aeo_citation_check" in q["sql"]] == []

        with team_scope(self.team.pk):
            acme_id = AEOBrand.objects.get(team=self.team, domain="acme.co.uk").id
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.patch(
                f"/api/projects/{self.team.id}/aeo_brands/{acme_id}/", {"status": "suggested"}, format="json"
            )
        assert response.status_code == 200, response.json()
        rankings = self.client.get(f"{self.url}rankings/").json()

        assert rankings["competitors_confirmed"] is False
        assert {row["domain"]: row["name"] for row in rankings["brands"] if not row["is_target"]} == {
            "acme.co.uk": "Acme",
            "rival.io": "Rival",
        }

    @time_machine.travel("2026-10-20T12:00:00Z", tick=False)
    def test_rankings_fallback_skips_brands_ignored_or_labeled_otherwise(self) -> None:
        ids = self._import_prompts([{"prompt": "funnels?"}])
        with team_scope(self.team.pk):
            AEOBrand.objects.create(
                team=self.team, name="Rival", domain="rival.io", kind="competitor", status="ignored", source="citations"
            )
            AEOBrand.objects.create(
                team=self.team,
                name="Acme",
                domain="acme.co.uk",
                kind="publisher",
                status="confirmed",
                source="citations",
            )
        self._record_check(
            ids["funnels?"],
            "claude-web-search",
            minutes_ago=10,
            answer_text="Rival and Acme.",
            cited_urls=["https://rival.io/x", "https://acme.co.uk/z", "https://third.io/y"],
        )

        create_own_brand(self.team, "example.com")
        self._catalog_cited_domains()
        rankings = self.client.get(f"{self.url}rankings/").json()

        assert rankings["competitors_confirmed"] is False
        assert [row["domain"] for row in rankings["brands"]] == ["third.io", "example.com"]

    @time_machine.travel("2026-10-20T12:00:00Z", tick=False)
    def test_coverage_fallback_reads_only_the_catalog_brands_the_window_cites(self) -> None:
        ids = self._import_prompts([{"prompt": "funnels?"}])
        with team_scope(self.team.pk):
            for index, status_ in enumerate(["ignored", "suggested", "confirmed"]):
                AEOBrand.objects.create(
                    team=self.team,
                    name=f"Old {index}",
                    domain=f"old{index}.io",
                    kind="publisher",
                    status=status_,
                    source="citations",
                )
        self._record_check(
            ids["funnels?"],
            "claude-web-search",
            minutes_ago=10,
            answer_text="Third.",
            cited_urls=["https://third.io/y"],
        )
        create_own_brand(self.team, "example.com")
        self._catalog_cited_domains()
        loaded: set[str] = set()

        def spy(lookup: Any) -> Any:
            def read(*args: Any, **kwargs: Any) -> Any:
                result = lookup(*args, **kwargs)
                loaded.update(result)
                return result

            return read

        with (
            patch.object(aeo_rankings, "_catalog_brand_ids", spy(aeo_rankings._catalog_brand_ids)),
            patch.object(aeo_rankings, "_catalog_exclusions", spy(aeo_rankings._catalog_exclusions)),
        ):
            response = self.client.get(self.url, {"include_brand_coverage": "true"})

        assert response.status_code == status.HTTP_200_OK
        assert [mention["domain"] for mention in response.json()["results"][0]["brand_coverage"]["brands"]] == [
            "third.io"
        ]
        assert loaded == {"third.io"}

    def _record_topic_matrix_checks(self) -> dict[str, str]:
        ids = self._import_prompts(
            [
                {"prompt": "pricing?", "topic": "Pricing"},
                {"prompt": "cheapest?", "topic": "pricing"},
                {"prompt": "replay?", "topic": "Replay"},
                {"prompt": "is example good at replay?", "topic": "Replay"},
            ]
        )
        with team_scope(self.team.pk):
            AEOBrand.objects.create(
                team=self.team, name="Acme", domain="acme.io", kind="competitor", status="confirmed", source="manual"
            )
        create_own_brand(self.team, "example.com")
        self._record_check(ids["pricing?"], "claude-web-search", minutes_ago=10, answer_text="Acme beats Example.")
        self._record_check(ids["pricing?"], "claude-web-search", minutes_ago=20, answer_text="Example only.")
        # Cited past the hosts the check keeps, so the own brand is visible here without a place in the text.
        self._record_check(ids["cheapest?"], "claude-web-search", minutes_ago=10, answer_text="Nothing.", cited=True)
        self._record_check(ids["replay?"], "exa-answer", minutes_ago=10, answer_text="Acme is good.")
        self._record_check(
            ids["is example good at replay?"], "exa-answer", minutes_ago=10, answer_text="Yes, Example, then Acme."
        )

        other_team = Team.objects.create(organization=self.organization, name="Other")
        with team_scope(other_team.pk):
            other_prompt = AEOPrompt.objects.create(
                team=other_team,
                prompt="pricing?",
                prompt_hash="other",
                prompt_source=AEOPrompt.Source.MANUAL,
                topic="Pricing",
            )
        self._record_check(
            str(other_prompt.id), "claude-web-search", minutes_ago=10, answer_text="Acme.", team=other_team
        )
        return ids

    @parameterized.expand(
        [
            (
                "every_check",
                {},
                [
                    ("Pricing", "example.com", 3, 3, 1.0, 2, 1.5),
                    ("Pricing", "acme.io", 3, 1, 1 / 3, 1, 1.0),
                    ("Replay", "example.com", 2, 1, 0.5, 1, 1.0),
                    ("Replay", "acme.io", 2, 2, 1.0, 2, 1.5),
                ],
            ),
            (
                "one_engine",
                {"engine": "exa-answer"},
                [
                    ("Replay", "example.com", 2, 1, 0.5, 1, 1.0),
                    ("Replay", "acme.io", 2, 2, 1.0, 2, 1.5),
                ],
            ),
            (
                "non_branded",
                {"branded": "non_branded"},
                [
                    ("Pricing", "example.com", 3, 3, 1.0, 2, 1.5),
                    ("Pricing", "acme.io", 3, 1, 1 / 3, 1, 1.0),
                    ("Replay", "example.com", 1, 0, 0.0, 0, None),
                    ("Replay", "acme.io", 1, 1, 1.0, 1, 1.0),
                ],
            ),
            (
                "one_topic",
                {"topic": "replay"},
                [("Replay", "example.com", 2, 1, 0.5, 1, 1.0), ("Replay", "acme.io", 2, 2, 1.0, 2, 1.5)],
            ),
        ]
    )
    @time_machine.travel("2026-10-20T12:00:00Z", tick=False)
    def test_rankings_topic_matrix_counts_each_brand_per_topic(
        self, _name: str, query: dict[str, str], expected: list[tuple[str, str, int, int, float, int, float | None]]
    ) -> None:
        self._record_topic_matrix_checks()

        rankings = self.client.get(f"{self.url}rankings/", query).json()

        assert [
            (
                cell["topic"],
                cell["domain"],
                cell["answers"],
                cell["answers_mentioning"],
                cell["visibility"],
                cell["answers_placed"],
                cell["average_place"],
            )
            for cell in rankings["topic_brands"]
        ] == expected

    @time_machine.travel("2026-10-20T12:00:00Z", tick=False)
    def test_topic_brand_prompts_compare_the_brand_with_one_ranked_brand(self) -> None:
        ids = self._record_topic_matrix_checks()

        response = self.client.get(f"{self.url}topic_brand_prompts/", {"brand": "acme.io", "brand_topic": "pricing"})

        assert response.status_code == status.HTTP_200_OK, response.json()
        body = response.json()
        assert (body["topic"], body["domain"], body["name"], body["is_target"]) == ("pricing", "acme.io", "Acme", False)
        assert [
            (
                row["prompt_id"],
                row["prompt"],
                row["answers"],
                row["target_visibility"],
                row["target_average_place"],
                row["brand_visibility"],
                row["brand_average_place"],
            )
            for row in body["prompts"]
        ] == [
            (ids["pricing?"], "pricing?", 2, 1.0, 1.5, 0.5, 1.0),
            (ids["cheapest?"], "cheapest?", 1, 1.0, None, 0.0, None),
        ]

        filtered = self.client.get(
            f"{self.url}topic_brand_prompts/",
            {"brand": "acme.io", "brand_topic": "Replay", "branded": "non_branded", "engine": "exa-answer"},
        ).json()
        assert [(row["prompt"], row["answers"], row["brand_visibility"]) for row in filtered["prompts"]] == [
            ("replay?", 1, 1.0)
        ]

        unranked = self.client.get(f"{self.url}topic_brand_prompts/", {"brand": "rival.io", "brand_topic": "Pricing"})
        assert unranked.status_code == status.HTTP_404_NOT_FOUND

    @parameterized.expand(
        [
            ("every_prompt", {}, ["pricing?", "cheapest?"]),
            ("current_prompts", {"current_prompts": "true"}, ["pricing?"]),
        ]
    )
    @time_machine.travel("2026-10-20T12:00:00Z", tick=False)
    def test_topic_brand_prompts_keep_the_rankings_current_prompts_filter(
        self, _name: str, query: dict[str, str], expected: list[str]
    ) -> None:
        ids = self._record_topic_matrix_checks()
        with team_scope(self.team.pk):
            AEOPrompt.objects.filter(id=ids["cheapest?"]).update(archived_at=timezone.now())

        body = self.client.get(
            f"{self.url}topic_brand_prompts/", {"brand": "acme.io", "brand_topic": "pricing", **query}
        ).json()

        assert [row["prompt"] for row in body["prompts"]] == expected

    @time_machine.travel("2026-10-20T12:00:00Z", tick=False)
    def test_topic_brand_prompts_never_store_brands_read_before_a_version_bump(self) -> None:
        self._record_topic_matrix_checks()
        cache.clear()
        self.addCleanup(cache.clear)
        read_rankings = facade_api.get_prompt_set_rankings

        def rankings_then_a_brand_edit(*args: Any, **kwargs: Any) -> Any:
            ranked = read_rankings(*args, **kwargs)
            with team_scope(self.team.pk):
                AEOBrand.objects.filter(domain="acme.io").update(name="Acme Labs")
            bump_data_version(self.team.id)
            return ranked

        query = {"brand": "acme.io", "brand_topic": "pricing"}
        with patch.object(facade_api, "get_prompt_set_rankings", side_effect=rankings_then_a_brand_edit):
            self.client.get(f"{self.url}topic_brand_prompts/", query)

        assert self.client.get(f"{self.url}topic_brand_prompts/", query).json()["name"] == "Acme Labs"

    @patch("posthog.rate_limit.is_rate_limit_enabled", return_value=True)
    def test_movers_keep_the_shared_personal_api_key_limit(self, _rate_limit_enabled: MagicMock) -> None:
        cache.clear()
        self.addCleanup(cache.clear)
        value = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            user=self.user, label="aeo read", secure_value=hash_key_value(value), scopes=["web_analytics:read"]
        )
        self.client.logout()

        with patch.object(BurstRateThrottle, "rate", "2/minute"):
            statuses = [
                self.client.get(
                    f"{self.url}movers/", {"topic": f"nonce {index}"}, headers={"authorization": f"Bearer {value}"}
                ).status_code
                for index in range(3)
            ]

        assert statuses == [status.HTTP_200_OK, status.HTTP_200_OK, status.HTTP_429_TOO_MANY_REQUESTS]

    @parameterized.expand(
        [
            ("rankings", "rankings/", AEORankingsBurstRateThrottle),
            ("movers", "movers/", AEOMoversBurstRateThrottle),
        ]
    )
    @patch("posthog.rate_limit.is_rate_limit_enabled", return_value=True)
    def test_report_reads_are_throttled_for_the_session_authenticated_ui(
        self, _name: str, path: str, throttle: type, _rate_limit_enabled: MagicMock
    ) -> None:
        cache.clear()
        self.addCleanup(cache.clear)

        with patch.object(throttle, "rate", "2/minute"):
            statuses = [
                self.client.get(f"{self.url}{path}", {"topic": f"nonce {index}"}).status_code for index in range(3)
            ]

        assert statuses == [status.HTTP_200_OK, status.HTTP_200_OK, status.HTTP_429_TOO_MANY_REQUESTS]

    @patch("posthog.rate_limit.is_rate_limit_enabled", return_value=True)
    @time_machine.travel("2026-10-20T12:00:00Z", tick=False)
    def test_topic_brand_prompts_are_throttled_for_the_session_authenticated_ui(
        self, _rate_limit_enabled: MagicMock
    ) -> None:
        self._record_topic_matrix_checks()
        cache.clear()
        self.addCleanup(cache.clear)

        with patch.object(AEOTopicBrandPromptsBurstRateThrottle, "rate", "2/minute"):
            statuses = [
                self.client.get(
                    f"{self.url}topic_brand_prompts/", {"brand": "acme.io", "brand_topic": f"nonce {index}"}
                ).status_code
                for index in range(3)
            ]

        assert statuses == [status.HTTP_200_OK, status.HTTP_200_OK, status.HTTP_429_TOO_MANY_REQUESTS]

    @parameterized.expand(
        [
            ("read_scope", ["web_analytics:read"], status.HTTP_200_OK),
            ("other_scope", ["insight:read"], status.HTTP_403_FORBIDDEN),
        ]
    )
    @time_machine.travel("2026-10-20T12:00:00Z", tick=False)
    def test_topic_brand_prompts_reads_with_a_personal_api_key(
        self, _name: str, scopes: list[str], expected: int
    ) -> None:
        self._record_topic_matrix_checks()
        value = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            user=self.user, label="aeo read", secure_value=hash_key_value(value), scopes=scopes
        )
        self.client.logout()

        response = self.client.get(
            f"{self.url}topic_brand_prompts/",
            {"brand": "acme.io", "brand_topic": "pricing"},
            headers={"authorization": f"Bearer {value}"},
        )

        assert response.status_code == expected, response.json()

    @time_machine.travel("2026-10-20T12:00:00Z", tick=False)
    def test_rankings_compare_the_brand_with_competitors_from_cited_domains(self) -> None:
        ids = self._import_prompts([{"prompt": "funnels?"}, {"prompt": "replay?"}])
        day = 24 * 60
        self._record_check(
            ids["funnels?"],
            "claude-web-search",
            minutes_ago=10,
            cited=True,
            answer_text="Rival is fine.",
            cited_urls=["https://docs.example.com/a", "https://rival.io/x"],
        )
        self._record_check(
            ids["replay?"],
            "exa-answer",
            minutes_ago=day,
            answer_text="Example works well.",
            cited_urls=["https://www.reddit.com/r/a", "https://blog.rival.io/y", "https://www.example.com/pricing"],
        )
        self._record_check(
            ids["funnels?"],
            "openai-web-search",
            minutes_ago=2 * day,
            answer_text="Nothing to see.",
            cited_urls=["https://acme.co.uk/z", "https://example.de/q", "https://[bad/x"],
        )
        self._record_check(
            ids["funnels?"], "openai-web-search", minutes_ago=10, check_failed=True, cited_urls=["https://rival.io/x"]
        )
        self._record_check(ids["replay?"], "claude-web-search", minutes_ago=35 * day, answer_text="Example.")
        self._record_check(ids["replay?"], "claude-web-search", minutes_ago=day, answer_text="Rival.", mode="no_search")
        # Written after the request's snapshot instant, so no count may include it.
        self._record_check(
            ids["replay?"], "exa-answer", minutes_ago=-5, answer_text="Late.", cited_urls=["https://late.example.net/x"]
        )

        create_own_brand(self.team, "example.com")
        self._catalog_cited_domains()
        response = self.client.get(f"{self.url}rankings/")

        assert response.status_code == status.HTTP_200_OK, response.json()
        rankings = response.json()
        assert (rankings["window_from"], rankings["window_to"], rankings["answers"]) == ("2026-09-20", "2026-10-20", 3)
        assert rankings["competitors_confirmed"] is False
        assert [
            (
                row["domain"],
                row["name"],
                row["is_target"],
                row["answers_mentioning"],
                round(row["visibility"], 3),
                row["previous_visibility"],
            )
            for row in rankings["brands"]
        ] == [
            ("example.com", "example", True, 2, 0.667, 1.0),
            ("rival.io", "rival", False, 2, 0.667, 0.0),
            ("acme.co.uk", "acme", False, 1, 0.333, 0.0),
        ]
        assert [(row["date"], row["visibility"]) for row in rankings["daily"] if row["domain"] == "rival.io"] == [
            ("2026-10-18", 0.0),
            ("2026-10-19", 1.0),
            ("2026-10-20", 1.0),
        ]
        assert [
            (row["domain"], row["answers"], row["urls"], row["is_target"], row["is_competitor"])
            for row in rankings["top_domains"]
        ] == [
            ("example.com", 2, 2, True, False),
            ("rival.io", 2, 2, False, False),
            ("acme.co.uk", 1, 1, False, False),
            ("example.de", 1, 1, False, False),
            ("reddit.com", 1, 1, False, False),
        ]
        assert {row["url"]: row["is_target"] for row in rankings["top_pages"]} == {
            "https://acme.co.uk/z": False,
            "https://blog.rival.io/y": False,
            "https://docs.example.com/a": True,
            "https://example.de/q": False,
            "https://rival.io/x": False,
            "https://www.example.com/pricing": True,
            "https://www.reddit.com/r/a": False,
        }

        rival = AEOBrand.objects.for_team(self.team.id).get(domain="rival.io")
        with self.captureOnCommitCallbacks(execute=True):
            labeled = self.client.patch(
                f"/api/projects/{self.team.id}/aeo_brands/{rival.id}/", {"kind": "competitor"}, format="json"
            )
        assert labeled.status_code == status.HTTP_200_OK, labeled.json()
        rankings = self.client.get(f"{self.url}rankings/").json()
        assert [(row["domain"], row["is_competitor"]) for row in rankings["top_domains"][:3]] == [
            ("example.com", False),
            ("rival.io", True),
            ("acme.co.uk", False),
        ]

    @parameterized.expand(
        [
            (
                "all",
                ["example.com"],
                "all",
                (6, 1, 3, 1, 2, 1, 5, 3, 2),
                ["example.com", "rival.example.org"],
                ["example pricing", "funnel tools"],
                (5, ["https://example.com/pricing", "https://rival.example.org/x"]),
            ),
            (
                "branded",
                ["example.com"],
                "branded",
                (3, 0, 2, 1, 1, 1, 3, 3, 2),
                ["example.com"],
                ["example pricing"],
                (3, ["https://example.com/pricing"]),
            ),
            (
                "non_branded",
                ["example.com"],
                "non_branded",
                (3, 1, 1, 0, 1, 0, 2, 3, 2),
                ["rival.example.org"],
                ["funnel tools"],
                (2, ["https://rival.example.org/x"]),
            ),
            ("no_brand_branded", [], "branded", (0, 0, 0, 0, 0, 0, 0, 0, 5), [], [], (0, [])),
            (
                "no_brand_non_branded",
                [],
                "non_branded",
                (6, 1, 1, 1, 2, 0, 5, 0, 5),
                ["example.com", "rival.example.org"],
                ["example pricing", "funnel tools"],
                (5, ["https://example.com/pricing", "https://rival.example.org/x"]),
            ),
        ]
    )
    @time_machine.travel("2026-10-20T12:00:00Z", tick=False)
    def test_overview_and_rankings_count_one_side_of_the_branded_split(
        self,
        _name: str,
        target_domains: list[str],
        branded: str,
        expected_counts: tuple[int, ...],
        expected_domains: list[str],
        expected_searches: list[str],
        expected_rankings: tuple[int, list[str]],
    ) -> None:
        for domain in target_domains:
            create_own_brand(self.team, domain)
        ids = self._import_prompts(
            [
                {"prompt": "is example good for funnels?"},
                {"prompt": "how does example.com price replay?"},
                {"prompt": "Is EXAMPLE's replay fast?"},
                {"prompt": "are examples of funnels useful?"},
                {"prompt": "best funnel tools?"},
            ]
        )
        ours, rival = "https://example.com/pricing", "https://rival.example.org/x"
        self._record_check(ids["is example good for funnels?"], "exa-answer", minutes_ago=10, answer_text="Example.")
        self._record_check(
            ids["how does example.com price replay?"],
            "exa-answer",
            minutes_ago=10,
            cited=True,
            position=1,
            cited_urls=[ours],
            search_queries=["example pricing"],
        )
        self._record_check(ids["Is EXAMPLE's replay fast?"], "exa-answer", minutes_ago=10, answer_text="Yes.")
        self._record_check(
            ids["are examples of funnels useful?"], "exa-answer", minutes_ago=10, answer_text="Example has funnels."
        )
        self._record_check(
            ids["best funnel tools?"],
            "exa-answer",
            minutes_ago=10,
            answer_text="Rival.",
            cited_urls=[rival],
            search_queries=["funnel tools"],
        )
        self._record_check(ids["best funnel tools?"], "claude-web-search", minutes_ago=10, check_failed=True)
        self._record_check(
            ids["is example good for funnels?"], "exa-answer", minutes_ago=35 * 24 * 60, answer_text="Example."
        )
        self._record_check(ids["best funnel tools?"], "exa-answer", minutes_ago=35 * 24 * 60, answer_text="None.")

        overview = self.client.get(f"{self.url}overview/", {"branded": branded}).json()
        rankings = self.client.get(f"{self.url}rankings/", {"branded": branded}).json()

        current, previous = overview["current"], overview["previous"]
        assert overview["branded"] == rankings["branded"] == branded
        assert (overview["engine"], overview["topic"], rankings["engine"], rankings["topic"]) == (
            None,
            None,
            None,
            None,
        )
        assert (
            current["checks"],
            current["failed"],
            current["mentioned"],
            current["cited"],
            previous["checks"],
            previous["mentioned"],
            overview["prompts_tracked"],
            overview["branded_answers"],
            overview["non_branded_answers"],
        ) == expected_counts
        assert sum(row["answers"] for row in overview["engine_topics"]) == current["checks"] - current["failed"]
        assert [row["domain"] for row in overview["top_domains"]] == expected_domains
        assert [row["query"] for row in overview["top_searches"]] == expected_searches
        assert (rankings["answers"], sorted(row["url"] for row in rankings["top_pages"])) == expected_rankings

    @parameterized.expand(
        [
            (
                "every_check",
                {},
                (3, 3),
                ["claude-web-search", "exa-answer"],
                ["", "Pricing", "Replay"],
                [("claude-web-search", "Pricing"), ("claude-web-search", "Replay"), ("exa-answer", "")],
                2,
            ),
            (
                "one_engine",
                {"engine": "exa-answer"},
                (1, 3),
                ["exa-answer"],
                ["", "Pricing", "Replay"],
                [("exa-answer", "")],
                1,
            ),
            (
                "one_topic",
                {"topic": "Pricing"},
                (1, 1),
                ["claude-web-search"],
                ["Pricing"],
                [("claude-web-search", "Pricing")],
                1,
            ),
            (
                "one_topic_in_other_case",
                {"topic": "pricing"},
                (1, 1),
                ["claude-web-search"],
                ["Pricing"],
                [("claude-web-search", "Pricing")],
                1,
            ),
            ("no_topic", {"topic": ""}, (1, 1), ["exa-answer"], [""], [("exa-answer", "")], 1),
            ("unknown_engine", {"engine": "nope"}, (0, 3), [], ["", "Pricing", "Replay"], [], 0),
        ]
    )
    @time_machine.travel("2026-10-20T12:00:00Z", tick=False)
    def test_overview_and_rankings_narrow_to_one_engine_or_topic(
        self,
        _name: str,
        query: dict[str, str],
        expected_counts: tuple[int, int],
        expected_engines: list[str],
        expected_topics: list[str],
        expected_engine_topics: list[tuple[str, str]],
        expected_cited_pages: int,
    ) -> None:
        ids = self._import_prompts(
            [
                {"prompt": "pricing?", "topic": "Pricing"},
                {"prompt": "replay?", "topic": "Replay"},
                {"prompt": "anything?"},
            ]
        )
        ours = "https://example.com/pricing"
        self._record_check(ids["pricing?"], "claude-web-search", minutes_ago=10, cited=True, cited_urls=[ours])
        self._record_check(ids["replay?"], "claude-web-search", minutes_ago=10)
        self._record_check(ids["anything?"], "exa-answer", minutes_ago=10, cited=True, cited_urls=[ours])
        create_own_brand(self.team, "example.com")

        overview = self.client.get(f"{self.url}overview/", query).json()
        rankings = self.client.get(f"{self.url}rankings/", query).json()

        assert (overview["current"]["checks"], overview["prompts_tracked"]) == expected_counts
        assert [row["engine"] for row in overview["engines"]] == expected_engines
        assert [row["topic"] for row in overview["topics"]] == expected_topics
        assert [(row["engine"], row["topic"]) for row in overview["engine_topics"]] == expected_engine_topics
        assert sum(row["answers"] for row in overview["top_domains"]) == expected_cited_pages
        assert rankings["answers"] == expected_counts[0]
        assert sum(row["answers"] for row in rankings["top_pages"]) == expected_cited_pages
        assert (overview["engine"], overview["topic"]) == (query.get("engine"), query.get("topic"))
        assert (rankings["engine"], rankings["topic"]) == (query.get("engine"), query.get("topic"))

    def _record_head_to_head_answers(self) -> dict[str, str]:
        ids = self._import_prompts(
            [
                {"prompt": "pricing tools?", "topic": "Pricing"},
                {"prompt": "cheap tools?", "topic": "pricing"},
                {"prompt": "replay tools?", "topic": "Replay"},
                {"prompt": "example or acme?", "topic": "Pricing"},
                {"prompt": "anything?"},
            ]
        )
        create_own_brand(self.team, "example.com")
        with team_scope(self.team.pk):
            AEOBrand.objects.create(
                team=self.team, name="Acme", domain="acme.com", kind="competitor", status="confirmed", source="manual"
            )
            AEOBrand.objects.create(
                team=self.team, name="Zeta", domain="zeta.dev", kind="competitor", status="confirmed", source="manual"
            )
        for prompt, engine, answer in [
            ("pricing tools?", "claude-web-search", "Example beats Acme."),
            ("pricing tools?", "claude-web-search", "Acme, then Example."),
            ("cheap tools?", "exa-answer", "Example and Acme."),
            # A third ranked brand named first moves both places down.
            ("replay tools?", "claude-web-search", "Zeta, Acme, then Example."),
            ("example or acme?", "claude-web-search", "Acme leads Example."),
            ("anything?", "claude-web-search", "Example, then Acme."),
            # Each brand is named, but never in the same answer as the other.
            ("replay tools?", "claude-web-search", "Only Acme."),
            ("replay tools?", "claude-web-search", "Only Example."),
        ]:
            self._record_check(ids[prompt], engine, minutes_ago=10, answer_text=answer)
        # Names that share a start, such as a brand and a longer alias, place both at one offset: a tie.
        tie = self._record_check(
            ids["replay tools?"], "claude-web-search", minutes_ago=10, answer_text="Example, Acme."
        )
        with team_scope(self.team.pk):
            AEOCheckBrand.objects.filter(citation_check_id=tie, brand__domain="acme.com").update(first_position=0)
        # An answer that only cites the competitor has no mention order.
        self._record_check(
            ids["pricing tools?"],
            "claude-web-search",
            minutes_ago=10,
            answer_text="Example is popular.",
            cited_urls=["https://acme.com/pricing"],
        )
        self._record_check(ids["pricing tools?"], "claude-web-search", minutes_ago=10, check_failed=True)
        self._record_check(
            ids["pricing tools?"], "claude-web-search", minutes_ago=40 * 24 * 60, answer_text="Example beats Acme."
        )

        other_team = Team.objects.create(organization=self.organization, name="Other")
        self.client.post(
            f"/api/projects/{other_team.id}/aeo_prompts/bulk_import/",
            {"prompts": [{"prompt": "pricing tools?", "topic": "Pricing"}]},
            format="json",
        )
        create_own_brand(other_team, "example.com")
        with team_scope(other_team.pk):
            AEOBrand.objects.create(
                team=other_team, name="Acme", domain="acme.com", kind="competitor", status="confirmed", source="manual"
            )
            AEOBrand.objects.create(
                team=other_team, name="Rival", domain="rival.io", kind="competitor", status="confirmed", source="manual"
            )
            other_prompt = AEOPrompt.objects.get(team=other_team)
        self._record_check(
            str(other_prompt.id),
            "claude-web-search",
            minutes_ago=10,
            answer_text="Example beats Acme.",
            team=other_team,
        )
        return ids

    @parameterized.expand(
        [
            (
                "every_check",
                {},
                (7, 3),
                [("Pricing", 4, 2, 1.5, 1.5), ("Replay", 2, 0, 2.0, 1.5), ("", 1, 1, 1.0, 2.0)],
            ),
            ("one_engine", {"engine": "exa-answer"}, (1, 1), [("pricing", 1, 1, 1.0, 2.0)]),
            ("one_topic", {"topic": "replay"}, (2, 0), [("Replay", 2, 0, 2.0, 1.5)]),
            (
                "non_branded",
                {"branded": "non_branded"},
                (6, 3),
                [("Pricing", 3, 2, 1.333, 1.667), ("Replay", 2, 0, 2.0, 1.5), ("", 1, 1, 1.0, 2.0)],
            ),
        ]
    )
    @time_machine.travel("2026-10-20T12:00:00Z", tick=False)
    def test_rankings_head_to_head_counts_the_answers_naming_both_brands(
        self,
        _name: str,
        query: dict[str, str],
        expected_total: tuple[int, int],
        expected_topics: list[tuple[str, int, int, float, float]],
    ) -> None:
        self._record_head_to_head_answers()

        rankings = self.client.get(f"{self.url}rankings/", query).json()

        brands = {row["domain"]: row for row in rankings["brands"]}
        assert set(brands) == {"example.com", "acme.com", "zeta.dev"}
        assert brands["example.com"]["head_to_head"] is None
        head_to_head = brands["acme.com"]["head_to_head"]
        assert (head_to_head["shared_answers"], head_to_head["own_first"]) == expected_total
        assert head_to_head["own_first_share"] == expected_total[1] / expected_total[0]
        assert [
            (
                row["topic"],
                row["shared_answers"],
                row["own_first"],
                round(row["own_average_place"], 3),
                round(row["rival_average_place"], 3),
            )
            for row in head_to_head["topics"]
        ] == expected_topics

    @time_machine.travel("2026-10-20T12:00:00Z", tick=False)
    def test_head_to_head_prompts_list_one_topics_shared_answers_with_one_competitor(self) -> None:
        ids = self._record_head_to_head_answers()

        response = self.client.get(f"{self.url}head_to_head_prompts/", {"brand": "acme.com", "topic": "PRICING"})

        assert response.status_code == 200, response.json()
        body = response.json()
        assert (body["domain"], body["name"], body["topic"]) == ("acme.com", "Acme", "PRICING")
        assert [(row["prompt_id"], row["shared_answers"], row["own_first"]) for row in body["prompts"]] == [
            (ids["pricing tools?"], 2, 1),
            (ids["cheap tools?"], 1, 1),
            (ids["example or acme?"], 1, 0),
        ]
        assert body["prompts"][0]["prompt"] == "pricing tools?"

        narrowed = self.client.get(
            f"{self.url}head_to_head_prompts/", {"brand": "acme.com", "topic": "Pricing", "branded": "non_branded"}
        ).json()
        assert [row["prompt_id"] for row in narrowed["prompts"]] == [ids["pricing tools?"], ids["cheap tools?"]]

        # The own brand is no competitor, and another project's competitor is not in this catalog.
        for brand_domain in ("example.com", "rival.io"):
            response = self.client.get(f"{self.url}head_to_head_prompts/", {"brand": brand_domain, "topic": "Pricing"})
            assert response.status_code == 404, brand_domain

    @parameterized.expand(
        [
            ("every_prompt", {}, ["pricing tools?", "cheap tools?", "example or acme?"]),
            ("current_prompts", {"current_prompts": "true"}, ["pricing tools?", "example or acme?"]),
        ]
    )
    @time_machine.travel("2026-10-20T12:00:00Z", tick=False)
    def test_head_to_head_prompts_keep_the_rankings_current_prompts_filter(
        self, _name: str, query: dict[str, str], expected: list[str]
    ) -> None:
        ids = self._record_head_to_head_answers()
        with team_scope(self.team.pk):
            AEOPrompt.objects.filter(id=ids["cheap tools?"]).update(archived_at=timezone.now())

        body = self.client.get(
            f"{self.url}head_to_head_prompts/", {"brand": "acme.com", "topic": "Pricing", **query}
        ).json()

        assert [row["prompt"] for row in body["prompts"]] == expected

    @patch("posthog.rate_limit.is_rate_limit_enabled", return_value=True)
    @time_machine.travel("2026-10-20T12:00:00Z", tick=False)
    def test_head_to_head_prompts_are_throttled_for_the_session_authenticated_ui(
        self, _rate_limit_enabled: MagicMock
    ) -> None:
        self._record_head_to_head_answers()
        cache.clear()
        self.addCleanup(cache.clear)

        with patch.object(AEOHeadToHeadPromptsBurstRateThrottle, "rate", "2/minute"):
            statuses = [
                self.client.get(
                    f"{self.url}head_to_head_prompts/", {"brand": "acme.com", "topic": f"nonce {index}"}
                ).status_code
                for index in range(3)
            ]

        assert statuses == [status.HTTP_200_OK, status.HTTP_200_OK, status.HTTP_429_TOO_MANY_REQUESTS]

    @parameterized.expand(
        [
            (
                "every_check",
                {},
                (16, 15),
                ([("rising?", 1.0), ("is example steady?", 0.333)], [("falling?", -0.75)]),
                (["/rising", "/thin", "/steady"], ["/falling"]),
            ),
            ("one_engine", {"engine": "claude-web-search"}, (4, 4), ([], [("falling?", -0.75)]), ([], ["/falling"])),
            ("one_topic", {"topic": "Funnels"}, (3, 3), ([("rising?", 1.0)], []), (["/rising"], [])),
            ("too_few_answers_before", {"topic": "Thin"}, (3, 2), ([], []), ([], [])),
            ("branded", {"branded": "branded"}, (3, 3), ([("is example steady?", 0.333)], []), (["/steady"], [])),
            (
                "non_branded",
                {"branded": "non_branded"},
                (13, 12),
                ([("rising?", 1.0)], [("falling?", -0.75)]),
                (["/rising", "/thin"], ["/falling"]),
            ),
        ]
    )
    @time_machine.travel("2026-10-20T12:00:00Z", tick=False)
    def test_movers_rank_prompts_and_own_pages_by_their_change_against_the_window_before(
        self,
        _name: str,
        query: dict[str, str],
        expected_answers: tuple[int, int],
        expected_prompts: tuple[list[tuple[str, float]], list[tuple[str, float]]],
        expected_pages: tuple[list[str], list[str]],
    ) -> None:
        create_own_brand(self.team, "example.com")
        ids = self._import_prompts(
            [
                {"prompt": "rising?", "topic": "Funnels"},
                {"prompt": "falling?", "topic": "Replay"},
                {"prompt": "is example steady?"},
                {"prompt": "thin?", "topic": "Thin"},
                {"prompt": "flat?"},
            ]
        )
        other_team = Team.objects.create(organization=self.organization, name="Other")
        with team_scope(other_team.pk):
            other_prompt = AEOPrompt.objects.create(
                team=other_team, prompt="other?", prompt_hash="other", prompt_source=AEOPrompt.Source.MANUAL
            )
        now, before = 10, 35 * 24 * 60
        site = "https://example.com"
        # Each row: prompt, engine, minutes ago, answers, how many of them cite the page, the page.
        for prompt_id, engine, minutes_ago, answers, citing, page, team in [
            (ids["rising?"], "exa-answer", before, 3, 0, "/rising", None),
            (ids["rising?"], "exa-answer", now, 3, 3, "/rising", None),
            (ids["falling?"], "claude-web-search", before, 4, 4, "/falling", None),
            (ids["falling?"], "claude-web-search", now, 4, 1, "/falling", None),
            (ids["thin?"], "exa-answer", before, 2, 0, "/thin", None),
            (ids["thin?"], "exa-answer", now, 3, 3, "/thin", None),
            (ids["flat?"], "exa-answer", before, 3, 0, "/flat", None),
            (ids["flat?"], "exa-answer", now, 3, 0, "/flat", None),
            (str(other_prompt.id), "exa-answer", before, 3, 0, "/other", other_team),
            (str(other_prompt.id), "exa-answer", now, 3, 3, "/other", other_team),
        ]:
            for index in range(answers):
                self._record_check(
                    prompt_id,
                    engine,
                    minutes_ago=minutes_ago,
                    cited=index < citing,
                    cited_urls=[site + page if index < citing else "https://rival.io/x"],
                    names_brand=False,
                    team=team,
                )
        # Named without a link, so the prompt moves and its page only by the one answer that cites it.
        for minutes_ago, named, citing in [(before, 2, 0), (now, 3, 1)]:
            for index in range(3):
                self._record_check(
                    ids["is example steady?"],
                    "exa-answer",
                    minutes_ago=minutes_ago,
                    cited=index < citing,
                    cited_urls=[f"{site}/steady"] if index < citing else [],
                    names_brand=index < named,
                )
        # Neither a failed check nor a no-search answer is an answer the rates count.
        self._record_check(
            ids["falling?"], "claude-web-search", minutes_ago=now, check_failed=True, cited_urls=[f"{site}/failed"]
        )
        self._record_check(ids["thin?"], "exa-answer", minutes_ago=before, check_failed=True)
        self._record_check(ids["thin?"], "exa-answer", minutes_ago=before, mode="no_search", names_brand=False)

        response = self.client.get(f"{self.url}movers/", query)

        assert response.status_code == status.HTTP_200_OK, response.json()
        movers = response.json()
        assert (movers["answers"], movers["previous_answers"], movers["min_answers"]) == (*expected_answers, 3)
        assert (
            [(row["prompt"], round(row["change"], 3)) for row in movers["prompt_gainers"]],
            [(row["prompt"], round(row["change"], 3)) for row in movers["prompt_losers"]],
        ) == expected_prompts
        assert (
            [row["url"].removeprefix(site) for row in movers["page_gainers"]],
            [row["url"].removeprefix(site) for row in movers["page_losers"]],
        ) == expected_pages
        if not query:
            assert movers["prompt_losers"] == [
                {
                    "prompt_id": ids["falling?"],
                    "prompt": "falling?",
                    "topic": "Replay",
                    "answers": 4,
                    "mentioned": 1,
                    "mention_rate": 0.25,
                    "previous_answers": 4,
                    "previous_mentioned": 4,
                    "previous_mention_rate": 1.0,
                    "change": -0.75,
                }
            ]
            assert movers["page_gainers"][0] == {
                "url": f"{site}/rising",
                "answers_citing": 3,
                "citation_rate": 3 / 16,
                "previous_answers_citing": 0,
                "previous_citation_rate": 0.0,
                "change": 3 / 16,
            }

    @time_machine.travel("2026-10-20T12:00:00Z", tick=False)
    def test_pages_count_once_whatever_tracking_parameters_the_engines_added(self) -> None:
        create_own_brand(self.team, "example.com")
        prompt_id = self._import_one_prompt()
        page = "https://example.com/docs/feature-flags"
        for minutes_ago, cited_urls in [
            (35 * 24 * 60, ["https://rival.io/x"]),
            (35 * 24 * 60, ["https://rival.io/x"]),
            (35 * 24 * 60, ["https://rival.io/x"]),
            (10, [f"{page}?utm_source=openai"]),
            (10, [page]),
            # Both variants in one answer still make one answer that cites the page.
            (10, [f"{page}?utm_source=chatgpt.com&utm_medium=referral", page]),
        ]:
            self._record_check(prompt_id, "exa-answer", minutes_ago=minutes_ago, cited_urls=cited_urls, cited=True)

        movers = self.client.get(f"{self.url}movers/").json()
        rankings = self.client.get(f"{self.url}rankings/").json()
        citations = self.client.get(f"{self.url}citations/", {"url": f"{page}?utm_source=openai"}).json()

        assert [(row["url"], row["answers_citing"]) for row in movers["page_gainers"]] == [(page, 3)]
        assert [(row["url"], row["answers"]) for row in rankings["top_pages"] if row["is_target"]] == [(page, 3)]
        assert {row["domain"]: row["urls"] for row in rankings["top_domains"]}["example.com"] == 1
        assert citations["count"] == 3

    @parameterized.expand(
        [
            ("unknown_branded", "overview", "branded=yes"),
            ("unreadable_date_from", "overview", "date_from=yesterday"),
            ("hours_are_not_days", "overview", "date_from=-24h"),
            ("date_from_after_date_to", "overview", "date_from=2026-10-10&date_to=2026-10-01"),
            ("window_above_bounds", "rankings", "date_from=-91d"),
            ("movers_window_above_bounds", "movers", "date_from=-91d"),
            ("engine_too_long", "overview", f"engine={'e' * 65}"),
            ("topic_too_long", "rankings", f"topic={'t' * 201}"),
            ("needs_improvement_window_above_bounds", "", "needs_improvement=true&date_from=-91d"),
        ]
    )
    def test_set_reads_reject_invalid_filters(self, _name: str, endpoint: str, query: str) -> None:
        path = f"{self.url}{endpoint}/" if endpoint else self.url
        assert self.client.get(f"{path}?{query}").status_code == status.HTTP_400_BAD_REQUEST

    @parameterized.expand(
        [
            ("exact_url", "url=https://docs.example.com/funnels", ["best funnel tools?"]),
            ("url_is_not_a_prefix", "url=https://docs.example.com/", []),
            ("domain_matches_subdomains", "domain=Example.com", ["best funnel tools?"]),
            ("host", "domain=docs.example.com", ["best funnel tools?"]),
            ("domain_skips_lookalikes", "domain=notexample.com", ["is example good?"]),
            ("longer_window", "domain=example.com&date_from=-60d", ["best funnel tools?", "best funnel tools?"]),
            ("past_range", "domain=example.com&date_from=-60d&date_to=-30d", ["best funnel tools?"]),
            ("engine", "domain=example.com&engine=claude-web-search", []),
            ("topic", "domain=example.com&topic=Flags", []),
            ("no_topic", "domain=example.com&topic=", ["best funnel tools?"]),
            ("unset_filters_sent_as_null", "domain=example.com&engine=null&topic=null", ["best funnel tools?"]),
            ("search_normalized", "search=%20FUNNEL%20%20tools%20", ["best funnel tools?"]),
            ("search_branded", "search=funnel%20tools%20pricing&branded=branded", ["is example good?"]),
            ("search_non_branded", "search=funnel%20tools%20pricing&branded=non_branded", []),
            ("no_filter", "date_from=-7d", None),
            ("two_filters", "url=https://example.com/&domain=example.com", None),
        ]
    )
    def test_citations_list_the_answers_behind_a_page_site_or_search(
        self, _name: str, query: str, expected: list[str] | None
    ) -> None:
        create_own_brand(self.team, "example.com")
        ids = self._import_prompts([{"prompt": "best funnel tools?"}, {"prompt": "is example good?"}])
        self._record_check(
            ids["best funnel tools?"],
            "exa-answer",
            minutes_ago=10,
            cited=True,
            position=1,
            cited_urls=["https://docs.example.com/funnels", "https://rival.example.org/x"],
            search_queries=["Funnel  Tools"],
        )
        self._record_check(
            ids["is example good?"],
            "claude-web-search",
            minutes_ago=20,
            answer_text="Example is fine.",
            cited_urls=["https://notexample.com/a"],
            search_queries=["funnel tools pricing"],
        )
        self._record_check(
            ids["best funnel tools?"], "exa-answer", minutes_ago=40 * 24 * 60, cited_urls=["https://example.com/"]
        )
        self._record_check(
            ids["is example good?"], "exa-answer", minutes_ago=5, check_failed=True, search_queries=["funnel tools"]
        )
        self._record_check(
            ids["is example good?"],
            "openai-no-search",
            minutes_ago=5,
            mode="no_search",
            cited_urls=["https://example.com/"],
        )
        other_team = Team.objects.create(organization=self.organization, name="Other")
        other_check_id = create_citation_check(other_team, "other")
        with team_scope(other_team.pk):
            AEOCitationCheck.objects.filter(id=other_check_id).update(
                cited_urls=["https://example.com/"], top_cited_domains=["example.com"], search_queries=["funnel tools"]
            )

        response = self.client.get(f"{self.url}citations/?{query}")

        if expected is None:
            assert response.status_code == status.HTTP_400_BAD_REQUEST
            return
        assert response.status_code == status.HTTP_200_OK, response.json()
        body = response.json()
        assert body["count"] == len(expected)
        assert [row["prompt_text"] for row in body["results"]] == expected
        for row in body["results"]:
            assert row["prompt_id"] == ids[row["prompt_text"]]
            assert row["answer_text"] is None

    def test_citations_flag_mentions_and_return_answer_snippets(self) -> None:
        create_own_brand(self.team, "example.com")
        ids = self._import_prompts([{"prompt": "best replay tool?", "topic": "Replay"}])
        for minutes_ago, answer in ((10, "Example does replay."), (20, "Rival does replay.")):
            self._record_check(
                ids["best replay tool?"],
                "exa-answer",
                minutes_ago=minutes_ago,
                answer_text=answer,
                cited_urls=["https://rival.example.org/replay"],
            )

        rows = self.client.get(f"{self.url}citations/?domain=rival.example.org&limit=1&offset=1").json()

        assert rows["count"] == 2
        assert [(row["answer_snippet"], row["mentioned"], row["prompt_topic"]) for row in rows["results"]] == [
            ("Rival does replay.", False, "Replay")
        ]

    @parameterized.expand([("above_range", 140), ("not_a_number", "NaN"), ("infinite", "Infinity")])
    def test_bulk_import_rejects_invalid_visibility(self, _name: str, visibility: object) -> None:
        response = self.client.post(
            f"{self.url}bulk_import/",
            {"prompts": [{"prompt": "q?", "external_visibility": visibility}]},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not AEOPrompt.objects.for_team(self.team.id).exists()

    @parameterized.expand(
        [
            ("write_scope", "bulk_import/", ["web_analytics:write"], status.HTTP_200_OK),
            ("read_scope_only", "bulk_import/", ["web_analytics:read"], status.HTTP_403_FORBIDDEN),
            ("topic_rename_read_scope_only", "topics/rename/", ["web_analytics:read"], status.HTTP_403_FORBIDDEN),
            ("topic_merge_read_scope_only", "topics/merge/", ["web_analytics:read"], status.HTTP_403_FORBIDDEN),
            ("topic_remove_read_scope_only", "topics/remove/", ["web_analytics:read"], status.HTTP_403_FORBIDDEN),
            ("set_topic_read_scope_only", "bulk_set_topic/", ["web_analytics:read"], status.HTTP_403_FORBIDDEN),
        ]
    )
    def test_writes_with_a_personal_api_key(self, _name: str, path: str, scopes: list[str], expected: int) -> None:
        # Session auth skips scope checks, so only a scoped key catches a custom action left out of the write actions.
        value = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            user=self.user, label="aeo import", secure_value=hash_key_value(value), scopes=scopes
        )
        self.client.logout()

        response = self.client.post(
            f"{self.url}{path}",
            {"prompts": [{"prompt": "Best session replay tool?"}]},
            format="json",
            headers={"authorization": f"Bearer {value}"},
        )

        assert response.status_code == expected, response.json()

    def _active_prompts(self) -> list[str]:
        return sorted(
            AEOPrompt.objects.for_team(self.team.id)
            .filter(active=True, archived_at__isnull=True)
            .values_list("prompt", flat=True)
        )

    def _project_at_limit(self, limit: int) -> dict[str, str]:
        ids = self._import_prompts([{"prompt": text} for text in ("on one?", "on two?", "off?", "archived?")])
        self.client.patch(f"{self.url}{ids['off?']}/", {"active": False}, format="json")
        self.client.delete(f"{self.url}{ids['archived?']}/")
        call_command("set_aeo_prompt_limit", team_id=self.team.id, max_active_prompts=limit)
        return ids

    def _assert_refused_by_the_limit(self, response: Any, expected_detail: str) -> None:
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["code"] == "prompt_limit_reached"
        assert response.json()["detail"] == expected_detail
        assert self._active_prompts() == ["on one?", "on two?"]
        assert AEOPrompt.objects.for_team(self.team.id).count() == 4

    @parameterized.expand(
        [
            (
                "past_the_room_left",
                3,
                ["new?", "newer?"],
                "This would turn on 2 prompts, but only 1 more fit in this project's limit of 3 tracked prompts. "
                "Turn off some prompts first.",
            ),
            (
                "when_full",
                2,
                ["new?"],
                "You're tracking 2 prompts, and this project can track up to 2. Turn off some prompts first.",
            ),
        ]
    )
    def test_an_import_past_the_limit_is_refused_whole(
        self, _name: str, limit: int, texts: list[str], expected_detail: str
    ) -> None:
        self._project_at_limit(limit)

        response = self.client.post(
            f"{self.url}bulk_import/", {"prompts": [{"prompt": text} for text in texts]}, format="json"
        )

        self._assert_refused_by_the_limit(response, expected_detail)

    @parameterized.expand(
        [
            ("turn_on", "off?", {"active": True}),
            ("restore_turned_on", "archived?", {"archived": False, "active": True}),
        ]
    )
    def test_turning_a_prompt_on_when_full_is_refused(self, _name: str, prompt: str, body: dict) -> None:
        ids = self._project_at_limit(2)

        response = self.client.patch(f"{self.url}{ids[prompt]}/", body, format="json")

        self._assert_refused_by_the_limit(
            response,
            "You're tracking 2 prompts, and this project can track up to 2. Turn off some prompts first.",
        )

    def test_a_project_over_a_lowered_limit_keeps_its_prompts_and_can_only_turn_them_off(self) -> None:
        ids = self._import_prompts([{"prompt": "first?"}, {"prompt": "second?"}, {"prompt": "third?"}])
        call_command("set_aeo_prompt_limit", team_id=self.team.id, max_active_prompts=1)

        retopic = self.client.patch(f"{self.url}{ids['first?']}/", {"topic": "Replay"}, format="json")
        turn_off = self.client.patch(f"{self.url}{ids['second?']}/", {"active": False}, format="json")
        turn_back_on = self.client.patch(f"{self.url}{ids['second?']}/", {"active": True}, format="json")

        assert (retopic.status_code, turn_off.status_code, turn_back_on.status_code) == (
            status.HTTP_200_OK,
            status.HTTP_200_OK,
            status.HTTP_400_BAD_REQUEST,
        )
        assert self._active_prompts() == ["first?", "third?"]
        assert self.client.get(f"/api/projects/{self.team.id}/aeo_setup/context/").json()["max_active_prompts"] == 1

    def _brand(self, team: Team, domain: str, kind: str = "unknown") -> str:
        brand = AEOBrand.objects.for_team(team.id).create(
            team=team, name=domain.split(".")[0], domain=domain, kind=kind, source="citations"
        )
        return str(brand.id)

    def test_brands_list_by_domain_and_update_relabels(self) -> None:
        url = f"/api/projects/{self.team.id}/aeo_brands/"
        self._brand(self.team, "statsig.com")
        amplitude_id = self._brand(self.team, "amplitude.com")
        self._brand(self.team, "reddit.com", kind="publisher")

        first_page = self.client.get(f"{url}?limit=2").json()
        second_page = self.client.get(f"{url}?limit=2&offset=2").json()
        # A later shadow run that did not ask about amplitude.com leaves its trace alone.
        caches[SUGGESTION_CACHE_ALIAS].set(f"aeo_shadow_trace:{self.team.id}:amplitude.com", "trace-amplitude")
        caches[SUGGESTION_CACHE_ALIAS].set(f"aeo_shadow_trace:{self.team.id}:statsig.com", "trace-later")
        with (
            patch("posthog.ph_client.posthoganalytics.get_feature_flag", return_value="shadow"),
            patch("products.aeo.backend.shadow.capture_internal") as capture,
            patch("products.aeo.backend.shadow.get_team_api_token", return_value="phc_test"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self.client.patch(
                f"{url}{amplitude_id}/",
                {
                    "kind": "competitor",
                    "status": "confirmed",
                    "aliases": [" Amplitude Analytics ", "Amplitude Analytics"],
                },
                format="json",
            )

        # The person's verdict is the ground truth the shadow models are scored against.
        reviewed = capture.call_args.kwargs
        assert reviewed["event_name"] == "aeo brand reviewed"
        assert {
            k: reviewed["properties"][k]
            for k in ("aeo_brand_domain", "aeo_is_competitor", "aeo_previous_kind", "aeo_shadow_trace_id")
        } == {
            "aeo_brand_domain": "amplitude.com",
            "aeo_is_competitor": True,
            "aeo_previous_kind": "unknown",
            "aeo_shadow_trace_id": "trace-amplitude",
        }
        assert first_page["count"] == 3
        assert [brand["domain"] for brand in first_page["results"] + second_page["results"]] == [
            "amplitude.com",
            "reddit.com",
            "statsig.com",
        ]
        assert response.status_code == status.HTTP_200_OK, response.json()
        assert {key: response.json()[key] for key in ("kind", "status", "aliases")} == {
            "kind": "competitor",
            "status": "confirmed",
            "aliases": ["Amplitude Analytics"],
        }
        competitors = self.client.get(f"{url}?kind=competitor").json()["results"]
        assert [brand["domain"] for brand in competitors] == ["amplitude.com"]
        searched = self.client.get(f"{url}?search=STAT").json()["results"]
        assert [brand["domain"] for brand in searched] == ["statsig.com"]

    def test_brand_reviews_carry_each_edit_as_saved_and_a_failed_enqueue_keeps_the_edit(self) -> None:
        url = f"/api/projects/{self.team.id}/aeo_brands/{self._brand(self.team, 'amplitude.com')}/"
        with (
            patch("posthog.ph_client.posthoganalytics.get_feature_flag", return_value="shadow"),
            patch("products.aeo.backend.tasks.tasks.capture_aeo_brand_reviewed_task.delay") as delay,
            self.captureOnCommitCallbacks(execute=True),
        ):
            # Both edits land before any worker runs, so the confirmation must not be read back as ignored.
            self.client.patch(url, {"kind": "competitor", "status": "confirmed"}, format="json")
            self.client.patch(url, {"status": "ignored"}, format="json")
            delay.side_effect = ConnectionError
            failed = self.client.patch(url, {"status": "confirmed"}, format="json")

        reviews = [call.args[1] for call in delay.call_args_list]
        assert [(r["aeo_previous_status"], r["aeo_is_competitor"]) for r in reviews] == [
            ("suggested", True),
            ("confirmed", False),
            ("ignored", True),
        ]
        assert failed.status_code == status.HTTP_200_OK
        assert AEOBrand.objects.for_team(self.team.id).get(domain="amplitude.com").status == "confirmed"

    @parameterized.expand(
        [
            (
                "url_becomes_registrable_domain",
                {"domain": "https://Docs.Example.com/pricing", "kind": "own", "aliases": [" Example ", "Example"]},
                status.HTTP_201_CREATED,
                {"domain": "example.com", "name": "Example", "kind": "own", "aliases": ["Example"]},
            ),
            (
                "bare_host_with_a_name",
                {"domain": "rival.example.org", "kind": "competitor", "name": "Rival"},
                status.HTTP_201_CREATED,
                {"domain": "example.org", "name": "Rival", "kind": "competitor", "aliases": []},
            ),
            ("invalid_domain", {"domain": "not a domain", "kind": "own"}, status.HTTP_400_BAD_REQUEST, None),
            ("space_in_a_label", {"domain": "not a domain.com", "kind": "own"}, status.HTTP_400_BAD_REQUEST, None),
            ("underscore_in_a_label", {"domain": "my_site.com", "kind": "own"}, status.HTTP_400_BAD_REQUEST, None),
            ("label_ends_with_a_hyphen", {"domain": "example-.com", "kind": "own"}, status.HTTP_400_BAD_REQUEST, None),
            ("missing_kind", {"domain": "example.com"}, status.HTTP_400_BAD_REQUEST, None),
        ]
    )
    def test_brands_create(self, _name: str, body: dict, expected_status: int, expected: dict | None) -> None:
        self._brand(self.team, "example.net")
        other_team = Team.objects.create(organization=self.organization, name="Other")
        self._brand(other_team, "example.com")
        self._brand(other_team, "example.org")

        response = self.client.post(f"/api/projects/{self.team.id}/aeo_brands/", body, format="json")

        assert response.status_code == expected_status, response.json()
        if expected is None:
            assert AEOBrand.objects.for_team(self.team.id).count() == 1
            return
        brand = response.json()
        assert {key: brand[key] for key in expected} == expected
        assert (brand["status"], brand["source"]) == ("confirmed", "manual")
        assert AEOBrand.objects.for_team(other_team.id).count() == 2

    @parameterized.expand(
        [
            ("create_own", None, {"domain": "example.com", "kind": "own"}, 1),
            ("create_competitor", None, {"domain": "example.com", "kind": "competitor"}, 0),
            ("relabel_to_own", "competitor", {"kind": "own"}, 1),
            ("relabel_own_to_competitor", "own", {"kind": "competitor"}, 1),
            ("ignore_own", "own", {"status": "ignored"}, 1),
            # Any kind or status edit, since concurrent edits can each look like no change.
            ("confirm_own", "own", {"status": "confirmed"}, 1),
            ("relabel_competitor_as_competitor", "competitor", {"kind": "competitor"}, 1),
            ("rename_own", "own", {"name": "Example Inc", "aliases": ["Example"]}, 0),
        ]
    )
    def test_own_brand_changes_recompute_past_citations_after_commit(
        self, _name: str, existing_kind: str | None, body: dict, expected_calls: int
    ) -> None:
        url = f"/api/projects/{self.team.id}/aeo_brands/"
        brand_id = self._brand(self.team, "example.com", kind=existing_kind) if existing_kind else None

        with (
            patch("products.aeo.backend.facade.api.recompute_aeo_own_citations_task") as task,
            self.captureOnCommitCallbacks(execute=True),
        ):
            if brand_id is None:
                response = self.client.post(url, body, format="json")
            else:
                response = self.client.patch(f"{url}{brand_id}/", body, format="json")

        assert response.status_code in (status.HTTP_200_OK, status.HTTP_201_CREATED), response.json()
        assert task.apply_async.call_count == expected_calls
        if expected_calls:
            task.apply_async.assert_called_with((self.team.id,), countdown=RECOMPUTE_DEBOUNCE_SECONDS)

    def test_a_burst_of_own_brand_edits_queues_one_recompute(self) -> None:
        brand_id = self._brand(self.team, "example.com", kind="competitor")
        url = f"/api/projects/{self.team.id}/aeo_brands/{brand_id}/"

        with (
            patch("products.aeo.backend.facade.api.recompute_aeo_own_citations_task") as task,
            self.captureOnCommitCallbacks(execute=True),
        ):
            for kind in ("own", "competitor", "own"):
                assert self.client.patch(url, {"kind": kind}, format="json").status_code == status.HTTP_200_OK

        assert task.apply_async.call_count == 1

    def test_a_failed_recompute_enqueue_keeps_the_brand_change(self) -> None:
        with (
            patch("products.aeo.backend.facade.api.recompute_aeo_own_citations_task") as task,
            self.captureOnCommitCallbacks(execute=True),
        ):
            task.apply_async.side_effect = ConnectionError("broker unavailable")
            response = self.client.post(
                f"/api/projects/{self.team.id}/aeo_brands/", {"domain": "example.com", "kind": "own"}, format="json"
            )

        assert response.status_code == status.HTTP_201_CREATED
        assert AEOBrand.objects.for_team(self.team.id).filter(domain="example.com", kind="own").exists()

    def test_brands_create_rejects_a_known_domain_with_a_pointer_to_update(self) -> None:
        self._brand(self.team, "example.com")

        response = self.client.post(
            f"/api/projects/{self.team.id}/aeo_brands/", {"domain": "example.com", "kind": "own"}, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Update the existing brand" in json.dumps(response.json())

    @parameterized.expand(
        [
            ("create_with_one_character_name", "post", {"domain": "x.com", "kind": "competitor", "name": "X"}, "name"),
            ("update_with_punctuation_alias", "patch", {"aliases": ["Acme", "!!"]}, "aliases"),
        ]
    )
    def test_brands_reject_a_name_answers_cannot_be_searched_for(
        self, _name: str, method: str, body: dict, field: str
    ) -> None:
        brand_id = self._brand(self.team, "example.com")
        url = f"/api/projects/{self.team.id}/aeo_brands/" + (f"{brand_id}/" if method == "patch" else "")

        response = getattr(self.client, method)(url, body, format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["attr"].startswith(field)
        assert AEOBrand.objects.for_team(self.team.id).count() == 1
        assert AEOBrand.objects.for_team(self.team.id).get(id=brand_id).aliases == []

    @parameterized.expand(
        [("get", "", None), ("patch", "", {"status": "ignored"}), ("detail", "detail/", None)],
    )
    def test_another_teams_brand_is_not_found(self, name: str, suffix: str, body: dict | None) -> None:
        other_team = Team.objects.create(organization=self.organization, name="Other")
        brand_id = self._brand(other_team, "amplitude.com")
        method = "patch" if name == "patch" else "get"

        response = getattr(self.client, method)(
            f"/api/projects/{self.team.id}/aeo_brands/{brand_id}/{suffix}", body, format="json"
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert AEOBrand.objects.for_team(other_team.id).get(id=brand_id).status == "suggested"

    @time_machine.travel("2026-10-20T12:00:00Z", tick=False)
    def test_brand_detail_counts_the_answers_that_name_a_competitor(self) -> None:
        create_own_brand(self.team, "example.com")
        acme_id = self._brand(self.team, "acme.com", kind="competitor")
        ids = self._import_prompts([{"prompt": "best crm?", "topic": "CRM"}, {"prompt": "cheap crm?"}])
        named = self._record_check(
            ids["best crm?"],
            "openai-web-search",
            minutes_ago=60,
            answer_text="Acme is great for teams. Other tools exist.",
            cited_urls=[
                "https://acme.com/pricing?utm_source=openai",
                "https://acme.com/pricing",
                "https://www.g2.com/acme",
                "https://example.com/blog",
            ],
            search_queries=["acme pricing"],
        )
        # Names only another brand of the catalog, so it counts as an answer but not as one naming Acme.
        self._record_check(
            ids["best crm?"],
            "openai-web-search",
            minutes_ago=70,
            answer_text="example.com is cheaper.",
            cited_urls=["https://www.g2.com/x"],
        )
        slow = self._record_check(
            ids["cheap crm?"],
            "claude-web-search",
            minutes_ago=80,
            answer_text="Acme is slow.",
            search_queries=["acme pricing", "acme review"],
        )
        unscorable = self._record_check(
            ids["cheap crm?"], "openai-web-search", minutes_ago=90, answer_text="We like Acme."
        )
        # Left out: a failed answer, and the window before, which only feeds the comparison.
        self._record_check(ids["cheap crm?"], "openai-web-search", minutes_ago=30, check_failed=True)
        ten_days = 10 * 24 * 60
        self._record_check(ids["best crm?"], "openai-web-search", minutes_ago=ten_days, answer_text="Acme works.")
        self._record_check(ids["best crm?"], "openai-web-search", minutes_ago=ten_days + 1, answer_text="No idea.")
        with team_scope(self.team.pk):
            rows = AEOCheckBrand.objects.filter(brand_id=acme_id)
            rows.filter(citation_check_id=named).update(sentiment="positive")
            rows.filter(citation_check_id=slow).update(sentiment="negative")
            rows.filter(citation_check_id=unscorable).update(sentiment="unscorable")

        response = self.client.get(f"/api/projects/{self.team.id}/aeo_brands/{acme_id}/detail/", {"date_from": "-7d"})

        assert response.status_code == status.HTTP_200_OK, response.json()
        detail = response.json()
        assert (detail["brand"]["domain"], detail["domains"], detail["days_with_answers"]) == (
            "acme.com",
            ["acme.com"],
            1,
        )
        rates = ("answers", "answers_mentioning", "visibility", "citation_rate", "average_position", "positive_share")
        assert [detail["current"][key] for key in rates] == [4, 3, 0.75, 0.25, 1.0, 0.5]
        assert [detail["previous"][key] for key in rates] == [2, 1, 0.5, 0.0, None, None]
        assert detail["latest_date"] == "2026-10-20"
        assert [
            (row["text"], row["topic"], row["answers"], row["mention_rate"], row["engines"])
            for row in detail["prompts"]
        ] == [
            ("cheap crm?", None, 2, 1.0, ["claude-web-search", "openai-web-search"]),
            ("best crm?", "CRM", 2, 0.5, ["openai-web-search"]),
        ]
        assert [
            (
                site["domain"],
                site["relation"],
                round(site["share_of_answers"], 3),
                [page["url"] for page in site["pages"]],
            )
            for site in detail["cited_sites"]
        ] == [
            ("acme.com", "owned", 0.333, ["https://acme.com/pricing"]),
            ("example.com", "competitor", 0.333, ["https://example.com/blog"]),
            ("g2.com", "other", 0.333, ["https://www.g2.com/acme"]),
        ]
        sentiment = detail["sentiment"]
        assert (
            sentiment["scored"],
            sentiment["positive_share"],
            sentiment["neutral_share"],
            sentiment["negative_share"],
        ) == (
            2,
            0.5,
            0.0,
            0.5,
        )
        assert [(example["sentiment"], example["sentence"]) for example in sentiment["examples"]] == [
            ("negative", "Acme is slow."),
            ("positive", "Acme is great for teams."),
        ]
        assert [(row["query"], row["answers"], row["prompts"], row["engines"]) for row in detail["searches"]] == [
            ("acme pricing", 2, 2, ["claude-web-search", "openai-web-search"]),
            ("acme review", 1, 1, ["claude-web-search"]),
        ]

    @time_machine.travel("2026-10-20T12:00:00Z", tick=False)
    def test_citations_of_a_brand_list_only_the_answers_that_name_it(self) -> None:
        acme_id = self._brand(self.team, "acme.com", kind="competitor")
        prompt_id = self._import_one_prompt()
        named = self._record_check(
            prompt_id, "openai-web-search", minutes_ago=10, answer_text="Acme is fine.", cited_urls=["https://g2.com/a"]
        )
        self._record_check(
            prompt_id,
            "openai-web-search",
            minutes_ago=20,
            answer_text="Try a spreadsheet.",
            cited_urls=["https://g2.com/b"],
        )

        listed = self.client.get(f"{self.url}citations/", {"domain": "g2.com", "brand": acme_id})
        everyone = self.client.get(f"{self.url}citations/", {"domain": "g2.com"})
        unknown = self.client.get(f"{self.url}citations/", {"domain": "g2.com", "brand": str(uuid.uuid4())})

        assert listed.status_code == status.HTTP_200_OK, listed.json()
        assert [row["id"] for row in listed.json()["results"]] == [named]
        assert everyone.json()["count"] == 2
        assert unknown.status_code == status.HTTP_404_NOT_FOUND

    @patch("posthog.rate_limit.is_rate_limit_enabled", return_value=True)
    def test_brand_detail_is_throttled_for_the_session_authenticated_ui(self, _rate_limit_enabled: MagicMock) -> None:
        cache.clear()
        self.addCleanup(cache.clear)
        acme_id = self._brand(self.team, "acme.com", kind="competitor")

        with patch.object(AEOBrandDetailBurstRateThrottle, "rate", "2/minute"):
            statuses = [
                self.client.get(
                    f"/api/projects/{self.team.id}/aeo_brands/{acme_id}/detail/", {"topic": f"t{index}"}
                ).status_code
                for index in range(3)
            ]

        assert statuses == [status.HTTP_200_OK, status.HTTP_200_OK, status.HTTP_429_TOO_MANY_REQUESTS]

    @time_machine.travel("2026-10-20T12:00:00Z", tick=False)
    def test_rankings_ignore_a_result_stored_before_brand_ids(self) -> None:
        create_own_brand(self.team, "example.com")
        timezone_name = self.team.timezone
        # What a release before `brand_id` left in the cache for the default request.
        stored_result(
            self.team.id,
            "rankings",
            _window_key(timezone_name, _window(timezone_name, None, None), BrandedSegment.ALL, None, None),
            lambda: "a result with the old fields",
        )

        response = self.client.get(f"{self.url}rankings/", {"branded": "all"})

        assert response.status_code == status.HTTP_200_OK, response.content
        assert [row["brand_id"] for row in response.json()["brands"]] == [
            str(AEOBrand.objects.for_team(self.team.id).get(domain="example.com").id)
        ]

    @time_machine.travel("2026-10-20T12:00:00Z", tick=False)
    def test_brand_detail_of_an_own_brand_counts_every_own_brand_and_the_checks_cited_flag(self) -> None:
        create_own_brand(self.team, "example.com")
        create_own_brand(self.team, "example.org")
        own_id = str(AEOBrand.objects.for_team(self.team.id).get(domain="example.org").id)
        prompt_id = self._import_one_prompt()
        named = self._record_check(
            prompt_id,
            "openai-web-search",
            minutes_ago=10,
            cited=True,
            position=1,
            answer_text="example.com is fine.",
            cited_urls=["https://example.com/a"],
        )
        # Cited past the hosts the check keeps: only its cited flag knows.
        self._record_check(prompt_id, "openai-web-search", minutes_ago=20, cited=True, position=5, answer_text="Hmm.")
        self._record_check(prompt_id, "openai-web-search", minutes_ago=30, answer_text="Nothing here.")
        with team_scope(self.team.pk):
            AEOCitationCheck.objects.filter(id=named).update(
                brand_sentiment="positive",
                brand_sentiment_sentences=[{"start": 0, "end": 20, "label": "positive", "score": 0.9}],
            )
            bump_data_version_on_commit(self.team.id)

        detail = self.client.get(f"/api/projects/{self.team.id}/aeo_brands/{own_id}/detail/").json()

        assert detail["domains"] == ["example.com", "example.org"]
        assert [round(detail["current"][key], 3) for key in ("visibility", "citation_rate", "average_position")] == [
            0.667,
            0.667,
            3.0,
        ]
        assert detail["sentiment"]["positive_share"] == 1.0
        assert [example["sentence"] for example in detail["sentiment"]["examples"]] == ["example.com is fine."]
        assert [site["relation"] for site in detail["cited_sites"]] == ["owned"]

    def test_competitor_candidates_lists_brands_answers_name_and_cite(self) -> None:
        ids = self._import_prompts([{"prompt": "which lighting tools?"}])
        brand_id = self._brand(self.team, "lantern.example.org")
        self._record_check(
            ids["which lighting tools?"],
            "claude-web-search",
            minutes_ago=10,
            answer_text="Lantern is a good pick.",
            cited_urls=["https://lantern.example.org/pricing"],
        )

        url = f"/api/projects/{self.team.id}/aeo_brands/competitor_candidates/"
        response = self.client.get(url)

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json() == [
            {
                "brand_id": brand_id,
                "name": "lantern",
                "domain": "lantern.example.org",
                "answers_naming": 1,
                "answers_citing": 1,
            }
        ]
        assert self.client.get(f"{url}?limit=0").status_code == status.HTTP_400_BAD_REQUEST

    @parameterized.expand(
        [
            ("answer", True, "completed", ["Best session replay tool?"], 2),
            ("paused", True, "completed", ["Best session replay tool?"], 3),
            ("cut_off", True, "completed", ["Best session replay tool?"], 2),
            ("timeout", True, "failed", [], 2),
            ("answer", False, None, [], 0),
        ]
    )
    def test_suggest_runs_as_a_job_and_never_saves_prompts(
        self, outcome: str, ai_approved: bool, final_status: str | None, expected_prompts: list[str], calls: int
    ) -> None:
        self.organization.is_ai_data_processing_approved = ai_approved
        self.organization.save(update_fields=["is_ai_data_processing_approved"])
        self.client.post(
            f"{self.url}bulk_import/",
            {"prompts": [{"prompt": "Tracked already?"}, {"prompt": "Old wording?"}]},
            format="json",
        )
        old_id = next(r["id"] for r in self.client.get(self.url).json()["results"] if r["prompt"] == "Old wording?")
        self.client.patch(f"{self.url}{old_id}/", {"prompt": "New wording?"}, format="json")
        items = [
            {"prompt": p, "topic": "Replay", "circle": "battleground", "funnel_stage": "bottom", "branded": False}
            for p in ["Best session replay tool?", "Tracked already?", "Old wording?"]
        ]
        paused = MagicMock(status_code=200)
        paused.json.return_value = {"stop_reason": "pause_turn", "content": [{"type": "text", "text": "Reading."}]}
        answered = MagicMock(status_code=200)
        answered.json.return_value = {
            "stop_reason": "end_turn",
            "content": [{"type": "text", "text": json.dumps(items)}],
        }
        # The token limit cut the array mid-way through its second object.
        cut_off = MagicMock(status_code=200)
        cut_off.json.return_value = {
            "stop_reason": "max_tokens",
            "content": [{"type": "text", "text": json.dumps(items[:1])[:-1] + ', {"prompt": "Half'}],
        }
        top_up = MagicMock(status_code=200)
        top_up.json.return_value = {"stop_reason": "end_turn", "content": [{"type": "text", "text": "[]"}]}
        post = MagicMock(
            side_effect={
                "answer": [answered, top_up],
                "paused": [paused, answered, top_up],
                "cut_off": [cut_off, top_up],
                "timeout": requests.Timeout(),
            }[outcome]
        )
        gateway = MagicMock(url="http://gateway", api_key="test-key")

        with (
            patch("products.aeo.backend.suggestions.TRANSIENT_RETRY_SECONDS", 0),
            patch("products.aeo.backend.suggestions.resolve_ai_gateway_config", return_value=gateway),
            patch("products.aeo.backend.suggestions.requests.Session.post", post),
        ):
            started = self.client.post(f"{self.url}suggest/", {"domain": "example.com"}, format="json")

        assert post.call_count == calls
        assert AEOPrompt.objects.for_team(self.team.id).count() == 2
        if final_status is None:
            assert started.status_code == status.HTTP_403_FORBIDDEN
            return
        assert started.status_code == status.HTTP_202_ACCEPTED, started.json()
        assert started.json()["status"] == "pending"
        job = self.client.get(f"{self.url}suggest/{started.json()['id']}/").json()
        assert job["status"] == final_status
        assert [s["prompt"] for s in job["suggestions"]] == expected_prompts
        if outcome == "paused":
            resumed = post.call_args_list[1].kwargs["json"]["messages"]
            assert resumed[-1] == {"role": "assistant", "content": [{"type": "text", "text": "Reading."}]}

    def test_a_pending_job_past_its_deadline_reads_as_failed(self) -> None:
        with patch("products.aeo.backend.facade.api.suggest_aeo_prompts_task.delay"):
            started = self.client.post(f"{self.url}suggest/", {"domain": "example.com"}, format="json").json()

        with time_machine.travel(timezone.now() + dt.timedelta(minutes=9), tick=False):
            job = self.client.get(f"{self.url}suggest/{started['id']}/").json()

        assert job["status"] == "failed"
        assert job["error"] == "Prompt suggestions stopped before they finished. Try again."

    def test_import_records_that_a_prompt_came_from_a_suggestion(self) -> None:
        self.client.post(
            f"{self.url}bulk_import/",
            {"prompts": [{"prompt": "Suggested?", "origin": "suggestion"}, {"prompt": "Written?"}]},
            format="json",
        )

        evidence = {p.prompt: p.evidence for p in AEOPrompt.objects.for_team(self.team.id)}
        assert evidence["Suggested?"]["via"] == "suggestion"
        assert evidence["Written?"]["via"] == "api"

    def test_suggestion_get_returns_404_for_an_unknown_job(self) -> None:
        response = self.client.get(f"{self.url}suggest/{uuid.uuid4()}/")
        assert response.status_code == status.HTTP_404_NOT_FOUND


class TestAEOKeywordAPI(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        flag_patcher = patch(
            "posthog.permissions.posthog_feature_flag_enabled",
            return_value=True,
        )
        self.feature_enabled = flag_patcher.start()
        self.addCleanup(flag_patcher.stop)
        self.url = f"/api/projects/{self.team.id}/aeo_keywords/"
        self._prompts: dict[str, AEOPrompt] = {}

    def _record(
        self,
        prompt_text: str,
        *,
        engine: str = "openai-web-search",
        searches: list[str] | None = None,
        answer_text: str | None = None,
        cited: bool = False,
        position: int | None = None,
        check_failed: bool = False,
        days_ago: int = 0,
        topic: str = "",
    ) -> None:
        with team_scope(self.team.pk):
            prompt = self._prompts.get(prompt_text)
            if prompt is None:
                prompt = AEOPrompt.objects.create(
                    team=self.team,
                    prompt=prompt_text,
                    prompt_hash=str(uuid.uuid4()),
                    prompt_source=AEOPrompt.Source.MANUAL,
                )
                self._prompts[prompt_text] = prompt
            check = AEOCitationCheck.objects.create(
                team=self.team,
                prompt=prompt,
                run_id=uuid.uuid4(),
                prompt_text=prompt_text,
                prompt_source=prompt.prompt_source,
                prompt_hash=prompt.prompt_hash,
                prompt_topic=topic,
                engine=engine,
                model=engine,
                cited=cited,
                target_best_position=position,
                check_failed=check_failed,
                answer_text=answer_text,
                search_queries=searches or [],
            )
            AEOCitationCheck.objects.filter(id=check.id).update(
                created_at=timezone.now() - dt.timedelta(days=days_ago, minutes=5)
            )
        store_what_the_runner_stores(check.id)

    def _keywords(self) -> list[str]:
        return [row["keyword"] for row in self.client.get(self.url).json()]

    def test_requires_the_rollout_flag(self) -> None:
        self.feature_enabled.return_value = False

        assert self.client.get(self.url).status_code == status.HTTP_403_FORBIDDEN
        response = self.client.post(self.url, {"keywords": ["pricing"]}, format="json")
        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert self.client.get(f"{self.url}report/").status_code == status.HTTP_403_FORBIDDEN
        assert not AEOKeyword.objects.for_team(self.team.id).exists()

    def test_create_skips_blanks_and_duplicates_then_delete_removes_one(self) -> None:
        self.client.post(self.url, {"keywords": ["pricing"]}, format="json")

        response = self.client.post(
            self.url,
            {"keywords": ["  Session   Replay ", "session replay", "", "   ", "PRICING", "x" * 150, "feature flags"]},
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        assert response.json() == {"created": 2, "skipped": 5}
        assert self._keywords() == ["feature flags", "pricing", "session replay"]

        keyword_id = self.client.get(self.url).json()[0]["id"]
        assert self.client.get(f"{self.url}{keyword_id}/").json()["keyword"] == "feature flags"
        assert self.client.delete(f"{self.url}{keyword_id}/").status_code == status.HTTP_204_NO_CONTENT
        assert self._keywords() == ["pricing", "session replay"]

        child = Team.objects.create(organization=self.organization, name="child env", parent_team=self.team)
        assert create_keywords(child.id, ["roadmap", "pricing"]).created == 1
        assert self._keywords() == ["pricing", "roadmap", "session replay"]

    @parameterized.expand(
        [
            ("at_the_cap", 195, 5, status.HTTP_201_CREATED, 200),
            ("past_the_cap", 195, 6, status.HTTP_400_BAD_REQUEST, 195),
        ]
    )
    def test_create_enforces_the_keyword_cap(
        self, _name: str, existing: int, adding: int, expected_status: int, expected_count: int
    ) -> None:
        self.client.post(self.url, {"keywords": [f"existing {i}" for i in range(existing)]}, format="json")

        response = self.client.post(self.url, {"keywords": [f"new {i}" for i in range(adding)]}, format="json")

        assert response.status_code == expected_status, response.json()
        if expected_status == status.HTTP_400_BAD_REQUEST:
            assert "up to 200 keywords" in response.json()["detail"]
        assert AEOKeyword.objects.for_team(self.team.id).count() == expected_count

    @parameterized.expand([("retrieve", "get"), ("delete", "delete")])
    def test_another_teams_keyword_is_not_found(self, _name: str, method: str) -> None:
        other_team = Team.objects.create(organization=self.organization, name="Other")
        with team_scope(other_team.pk):
            other_keyword = AEOKeyword.objects.create(team=other_team, keyword="pricing")

        response = getattr(self.client, method)(f"{self.url}{other_keyword.id}/")

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert self._keywords() == []
        with team_scope(other_team.pk):
            assert AEOKeyword.objects.filter(id=other_keyword.id).exists()

    @time_machine.travel("2026-10-20T12:00:00Z", tick=False)
    def test_report_measures_each_keyword_in_prompts_searches_and_answers(self) -> None:
        self.client.post(self.url, {"keywords": ["session replay", "pricing", "zebra"]}, format="json")
        replay, cost = "Best session replay tool?", "How much does product analytics cost?"
        self._record(
            replay,
            engine="claude-web-search",
            searches=["session replay tools 2026", "example pricing"],
            answer_text="Example offers session replay. Session replay is free.",
            cited=True,
            position=2,
        )
        self._record(replay, searches=["best session replay"], answer_text="Acme has session replay. Example too.")
        self._record(cost, searches=["product analytics pricing"], answer_text="Pricing varies. Acme pricing is free.")
        self._record(
            cost, engine="exa-answer", answer_text="Session replay pricing at Example.", cited=True, position=1
        )
        self._record(replay, check_failed=True)
        self._record(replay, searches=["session replay"], answer_text="Session replay", cited=True, days_ago=10)

        create_own_brand(self.team, "example.com")
        # The brand is added after its answers, so its rows come from the pass a brand edit queues.
        enrich_check_brands(self.team.pk)
        response = self.client.get(f"{self.url}report/?date_from=-7d")

        assert response.status_code == status.HTTP_200_OK, response.json()
        body = response.json()
        assert (body["answers"], body["brand_names"], body["window_from"]) == (4, ["example"], "2026-10-13")
        rows = {row.pop("keyword"): row for row in body["keywords"]}
        assert rows["session replay"] == {
            "prompts": 1,
            "prompt_checks": 2,
            "prompt_mention_rate": 1.0,
            "prompt_cited_rate": 0.5,
            "searched_checks": 2,
            "searched_rate": 0.5,
            "searched_cited_rate": 0.5,
            "answer_checks": 3,
            "answer_rate": 0.75,
            "uses_per_answer": pytest.approx(4 / 3),
            "answer_mention_rate": 1.0,
            "avg_citation_position": 1.5,
            "median_first_mention_depth": pytest.approx(25 / 37),
        }
        assert rows["pricing"] == {
            "prompts": 0,
            "prompt_checks": 0,
            "prompt_mention_rate": None,
            "prompt_cited_rate": None,
            "searched_checks": 2,
            "searched_rate": 0.5,
            "searched_cited_rate": 0.5,
            "answer_checks": 2,
            "answer_rate": 0.5,
            "uses_per_answer": 1.5,
            "answer_mention_rate": 0.5,
            "avg_citation_position": 1.0,
            "median_first_mention_depth": pytest.approx(26 / 34),
        }
        assert rows["zebra"]["answer_rate"] == 0.0
        assert rows["zebra"]["uses_per_answer"] is None

        # A keyword added after the answers gets its history from the match its creation queues.
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(self.url, {"keywords": ["acme"]}, format="json")
        refreshed = self.client.get(f"{self.url}report/?date_from=-7d").json()
        assert [row["keyword"] for row in refreshed["keywords"]] == ["acme", "pricing", "session replay", "zebra"]
        assert next(row for row in refreshed["keywords"] if row["keyword"] == "acme")["answer_checks"] == 2

    @parameterized.expand(
        [
            (
                "all_answers",
                "",
                4,
                [
                    ("acme", "competitor", 2, 0.0),
                    ("self hosted", "other", 2, 0.5),
                    ("2026", "freshness", 1, 1.0),
                    ("acme.io", "competitor", 1, 0.0),
                    ("example", "other", 1, 0.0),
                    ("pricing", "pricing", 1, 1.0),
                    ("site:example.com", "site", 1, 0.0),
                    ("vs acme", "comparison", 1, 0.0),
                ],
            ),
            (
                "keyword_filter",
                "&keyword=Self%20Hosted",
                2,
                [
                    ("self hosted", "other", 2, 0.5),
                    ("2026", "freshness", 1, 1.0),
                    ("acme", "competitor", 1, 0.0),
                    ("pricing", "pricing", 1, 1.0),
                ],
            ),
        ]
    )
    @time_machine.travel("2026-10-20T12:00:00Z", tick=False)
    def test_modifiers_count_new_search_words_once_per_answer(
        self, _name: str, query: str, expected_answers: int, expected: list[tuple[str, str, int, float]]
    ) -> None:
        with team_scope(self.team.pk):
            AEOBrand.objects.create(
                team=self.team, name="Acme Analytics", domain="acme.io", kind="competitor", source="manual"
            )
        self._record(
            "best analytics tool",
            engine="claude-web-search",
            searches=["self hosted analytics 2026", "self hosted analytics pricing"],
            cited=True,
        )
        self._record("analytics for startups", searches=["self hosted analytics", "acme"])
        self._record("web analytics", searches=["site:example.com analytics", "example com vs acme", "acme.io"])
        self._record("privacy analytics", engine="exa-answer", cited=True)
        self._record("web analytics", searches=["acme pricing"], check_failed=True)

        response = self.client.get(f"{self.url}modifiers/?date_from=-7d{query}")

        assert response.status_code == status.HTTP_200_OK, response.json()
        body = response.json()
        assert (body["answers"], body["baseline_cited_rate"]) == (expected_answers, 0.5)
        assert [(row["term"], row["kind"], row["answers"], row["cited_rate"]) for row in body["modifiers"]] == expected
        self_hosted = next(row for row in body["modifiers"] if row["term"] == "self hosted")
        assert self_hosted["share"] == 2 / expected_answers
        assert self_hosted["engines"] == [
            {"engine": "claude-web-search", "answers": 1},
            {"engine": "openai-web-search", "answers": 1},
        ]
        assert self_hosted["example_searches"] == ["self hosted analytics 2026", "self hosted analytics"]

    @parameterized.expand(
        [
            ("every_answer", {}, 3, 3, ["claude-web-search", "exa-answer", "openai-web-search"]),
            ("one_engine", {"engine": "exa-answer"}, 1, 1, ["exa-answer"]),
            ("one_topic", {"topic": "Pricing"}, 2, 2, ["claude-web-search", "openai-web-search"]),
            ("one_topic_in_other_case", {"topic": "PRICING"}, 2, 2, ["claude-web-search", "openai-web-search"]),
            ("no_topic", {"topic": ""}, 1, 1, ["exa-answer"]),
            ("branded", {"branded": "branded"}, 1, 1, ["claude-web-search"]),
            ("non_branded", {"branded": "non_branded"}, 2, 2, ["exa-answer", "openai-web-search"]),
        ]
    )
    @time_machine.travel("2026-10-20T12:00:00Z", tick=False)
    def test_report_and_modifiers_count_only_the_answers_in_scope(
        self,
        _name: str,
        query: dict[str, str],
        expected_answers: int,
        expected_pricing_answers: int,
        expected_engines: list[str],
    ) -> None:
        cache.clear()
        self.addCleanup(cache.clear)
        self.client.post(self.url, {"keywords": ["pricing"]}, format="json")
        create_own_brand(self.team, "example.com")
        self._record("example costs?", engine="claude-web-search", searches=["example pricing"], topic="Pricing")
        self._record("tool costs?", searches=["tool pricing"], topic="Pricing")
        self._record("anything?", engine="exa-answer", searches=["anything pricing"])
        # An unfiltered report first, so a filtered one served from its cache entry fails.
        self.client.get(f"{self.url}report/")

        report = self.client.get(f"{self.url}report/", query).json()
        modifiers = self.client.get(f"{self.url}modifiers/", query).json()

        pricing = next(row for row in report["keywords"] if row["keyword"] == "pricing")
        assert (report["answers"], pricing["searched_checks"]) == (expected_answers, expected_pricing_answers)
        assert modifiers["answers"] == expected_answers
        pricing_modifier = next(row for row in modifiers["modifiers"] if row["term"] == "pricing")
        assert sorted(row["engine"] for row in pricing_modifier["engines"]) == expected_engines

    @parameterized.expand(
        [
            ("window_above_bounds", "report", "date_from=-91d"),
            ("unknown_branded", "modifiers", "branded=yes"),
            ("engine_too_long", "report", f"engine={'e' * 65}"),
        ]
    )
    def test_report_endpoints_reject_invalid_filters(self, _name: str, endpoint: str, query: str) -> None:
        assert self.client.get(f"{self.url}{endpoint}/?{query}").status_code == status.HTTP_400_BAD_REQUEST

    @parameterized.expand([("report",), ("modifiers",)])
    @patch("posthog.rate_limit.is_rate_limit_enabled", return_value=True)
    def test_report_endpoints_are_throttled_for_the_session_authenticated_ui(
        self, endpoint: str, _rate_limit_enabled: MagicMock
    ) -> None:
        cache.clear()
        self.addCleanup(cache.clear)

        with patch.object(AEOKeywordReportBurstRateThrottle, "rate", "2/minute"):
            statuses = [self.client.get(f"{self.url}{endpoint}/").status_code for _ in range(3)]

        assert statuses == [status.HTTP_200_OK, status.HTTP_200_OK, status.HTTP_429_TOO_MANY_REQUESTS]

    @parameterized.expand(
        [
            ("answer", True, 1, status.HTTP_202_ACCEPTED, "completed", ["session replay"]),
            ("timeout", True, 1, status.HTTP_202_ACCEPTED, "failed", []),
            ("answer", False, 1, status.HTTP_403_FORBIDDEN, None, []),
            ("answer", True, 200, status.HTTP_400_BAD_REQUEST, None, []),
        ]
    )
    def test_suggest_runs_as_a_job_and_never_saves_keywords(
        self,
        outcome: str,
        ai_approved: bool,
        tracked: int,
        start_status: int,
        final_status: str | None,
        expected: list[str],
    ) -> None:
        self.organization.is_ai_data_processing_approved = ai_approved
        self.organization.save(update_fields=["is_ai_data_processing_approved"])
        create_keywords(self.team.id, ["pricing", *(f"keyword {i}" for i in range(tracked - 1))])
        self._record("Best session replay tool?", searches=["session replay tools", "Session  replay pricing"])
        answered = MagicMock(status_code=200)
        answered.json.return_value = {
            "stop_reason": "end_turn",
            "content": [
                {
                    "type": "text",
                    "text": json.dumps(
                        [
                            {"keyword": "session replay", "reason": "Buyers search for it."},
                            {"keyword": "Pricing", "reason": "Already tracked."},
                        ]
                    ),
                }
            ],
        }
        post = MagicMock(side_effect={"answer": [answered], "timeout": requests.Timeout()}[outcome])
        gateway = MagicMock(url="http://gateway", api_key="test-key")

        with (
            patch("products.aeo.backend.keyword_suggestions.resolve_ai_gateway_config", return_value=gateway),
            patch("products.aeo.backend.llm.requests.Session.post", post),
        ):
            started = self.client.post(f"{self.url}suggest/", {"domain": "example.com"}, format="json")

        assert started.status_code == start_status, started.json()
        assert AEOKeyword.objects.for_team(self.team.id).count() == tracked
        if final_status is None:
            assert post.call_count == 0
            return
        instructions = post.call_args.kwargs["json"]["messages"][0]["content"]
        assert "- session replay pricing (1)" in instructions
        assert "- Best session replay tool?" in instructions
        job = self.client.get(f"{self.url}suggest/{started.json()['id']}/").json()
        assert job["status"] == final_status
        # Two of the check's searches contain the keyword, and the check counts once, as in the keyword report.
        assert [(s["keyword"], s["searched_checks"]) for s in job["suggestions"]] == [(k, 1) for k in expected]

    def test_suggestion_get_returns_404_for_an_unknown_job(self) -> None:
        response = self.client.get(f"{self.url}suggest/{uuid.uuid4()}/")
        assert response.status_code == status.HTTP_404_NOT_FOUND
