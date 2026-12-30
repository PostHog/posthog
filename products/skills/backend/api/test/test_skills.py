import uuid
import hashlib
import contextlib
from datetime import timedelta

from posthog.test.base import APIBaseTest
from unittest.mock import patch

from django.core.cache import cache
from django.db import connection
from django.test import SimpleTestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

import yaml
from parameterized import parameterized
from rest_framework import serializers, status

from posthog.constants import AvailableFeature
from posthog.models import Team, User
from posthog.models.activity_logging.activity_log import ActivityLog
from posthog.models.oauth import OAuthAccessToken, OAuthApplication
from posthog.models.organization import OrganizationMembership
from posthog.test.id_jag import id_jag_access_token

from products.access_control.backend.models.access_control import AccessControl
from products.signals.backend.models import SignalScoutRun
from products.signals.backend.scout_experiments import ExperimentUnit, ExperimentVaries, ScoutExperiment
from products.signals.backend.scout_harness.trial_launch import TrialLaunch
from products.signals.backend.scout_skill_variants import SkillVariant, SkillVariantFile
from products.tasks.backend.models import Task, TaskRun

from ...api.community_publish_services import (
    CommunitySkillPublishError,
    CommunitySkillPublishNotConfiguredError,
    CommunitySkillPublishValidationError,
)
from ...api.skill_search import SKILL_SEARCH_RESULT_LIMIT
from ...api.skill_serializers import (
    DEFAULT_BODY_PAGE_LENGTH,
    LLMSkillCreateSerializer,
    LLMSkillListSerializer,
    LLMSkillSerializer,
)
from ...api.skill_services import (
    MAX_SKILL_FILE_COUNT,
    SkillDigestBackfillCounts,
    archive_skill,
    backfill_skill_digests,
    compute_spec_problems,
    create_skill,
    create_skill_file,
    publish_skill_version,
    rename_skill,
    resolve_skill_owners,
    set_skill_owners,
)
from ...marketplace.packaging import SPEC_DESCRIPTION_MAX_LENGTH, parse_skill_md
from ...models.community_skills import CommunitySkill
from ...models.skills import SCOUT_SKILL_CATEGORY, LLMSkill, LLMSkillFile

COMMUNITY_FLAG = "products.skills.backend.api.community_skills.posthoganalytics.feature_enabled"
SKILL_ANALYTICS_REPORT = "products.skills.backend.api.skill_analytics.report_user_action"


class TestLLMSkillAPI(APIBaseTest):
    def _url(self, path: str = "") -> str:
        return f"/api/environments/{self.team.id}/llm_skills/{path}"

    def create_skill(
        self,
        *,
        name: str = "my-skill",
        description: str = "A test skill",
        body: str = "# Test\nDo the thing.",
        version: int = 1,
        is_latest: bool = True,
        deleted: bool = False,
        license: str = "",
        compatibility: str = "",
        allowed_tools: list | None = None,
        metadata: dict | None = None,
        category: str = "",
        created_by: User | None = None,
    ) -> LLMSkill:
        owner = created_by or self.user
        skill = LLMSkill.objects.create(
            team=self.team,
            name=name,
            description=description,
            body=body,
            version=version,
            is_latest=is_latest,
            deleted=deleted,
            license=license,
            compatibility=compatibility,
            allowed_tools=allowed_tools or [],
            metadata=metadata or {},
            category=category,
            created_by=owner,
        )
        # The create endpoint seeds the creator as owner, so a fixture built straight from the ORM
        # has to as well. Publishing to the community is owner-only.
        set_skill_owners(self.team, name, [owner], acting_user=None)
        return skill

    # --- Create ---

    @parameterized.expand([("session",), ("id_jag",)])
    def test_create_skill_succeeds(self, credential: str):
        if credential == "id_jag":
            self.client.logout()
            self.client.credentials(
                HTTP_AUTHORIZATION=f"Bearer {id_jag_access_token(self.user, self.organization, 'llm_skill:write')}"
            )

        response = self.client.post(
            self._url(),
            data={
                "name": "my-skill",
                "description": "Extract PDF text and tables.",
                "body": "# PDF Processing\n\nUse pdfplumber.",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        data = response.json()
        assert data["name"] == "my-skill"
        assert data["description"] == "Extract PDF text and tables."
        assert data["body"] == "# PDF Processing\n\nUse pdfplumber."
        assert data["version"] == 1
        assert data["is_latest"] is True
        assert data["latest_version"] == 1
        assert data["version_count"] == 1

    def test_create_skill_with_all_fields(self):
        response = self.client.post(
            self._url(),
            data={
                "name": "full-skill",
                "description": "Full featured skill.",
                "body": "# Full\nEverything.",
                "license": "Apache-2.0",
                "compatibility": "Requires Python 3.12+",
                "allowed_tools": ["Bash", "Read"],
                "metadata": {
                    "author": "test-org",
                    "version": "1.0",
                    "seeded_by": "example-harness",
                    "canonical_hash": "example-hash",
                    "source": "example-source",
                },
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        data = response.json()
        assert data["license"] == "Apache-2.0"
        assert data["compatibility"] == "Requires Python 3.12+"
        assert data["allowed_tools"] == ["Bash", "Read"]
        assert data["metadata"] == {"author": "test-org", "version": "1.0"}
        assert LLMSkill.objects.get(team=self.team, name="full-skill").metadata == data["metadata"]

    @parameterized.expand(
        [
            ("review_hog_prefix", "review-hog-perspective-custom-x", "review_hog"),
            ("scout_prefix", "signals-scout-custom-x", "scout"),
            ("plain_name", "my-plain-skill", ""),
        ]
    )
    def test_create_stamps_category_from_name_prefix(self, _label, name, expected_category):
        # The Skills page's category tabs filter on `category`, which is server-owned (read-only on
        # the serializer) — without the create-time stamp, a custom scout / review-hog skill never
        # surfaces on its tab beside the canonical siblings.
        response = self.client.post(
            self._url(),
            data={"name": name, "description": "d", "body": "# B\nDo."},
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        assert LLMSkill.objects.get(team=self.team, name=name).category == expected_category

    def test_create_skill_with_duplicate_name_fails(self):
        self.create_skill(name="existing-skill")

        response = self.client.post(
            self._url(),
            data={
                "name": "existing-skill",
                "description": "Duplicate.",
                "body": "# Dup",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["attr"] == "name"
        assert "already exists" in response.json()["detail"]

    @parameterized.expand(
        [
            ("uppercase", "Invalid_Name"),
            ("leading_hyphen", "-my-skill"),
            ("trailing_hyphen", "my-skill-"),
            ("consecutive_hyphens", "my--skill"),
            ("reserved_new", "new"),
            ("reserved_scouts", "scouts"),
            ("reserved_review_hog", "review-hog"),
            ("reserved_community", "community"),
        ]
    )
    def test_create_skill_validates_name_format(self, _label, skill_name):
        response = self.client.post(
            self._url(),
            data={
                "name": skill_name,
                "description": "Bad name.",
                "body": "# Bad",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    @parameterized.expand(
        [
            # Named by its directory under products/signals/skills/.
            ("skill_directory", "signals-scout-logs"),
            # Named by its directory under products/customer_analytics/skills/.
            ("second_product_directory", "adding-warehouse-person-properties"),
        ]
    )
    def test_create_skill_rejects_a_bundled_skill_name(self, _label, skill_name):
        response = self.client.post(
            self._url(),
            data={"name": skill_name, "description": "Shadows a bundled skill.", "body": "# Shadow"},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["attr"] == "name"
        assert "already ships a skill" in response.json()["detail"]
        assert not LLMSkill.objects.filter(team=self.team, name=skill_name).exists()

    def test_create_skill_requires_description(self):
        response = self.client.post(
            self._url(),
            data={
                "name": "no-desc",
                "body": "# No desc",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_create_skill_caps_description_at_spec_limit(self):
        # Writes cap at the Agent Skills spec limit so a skill cannot grow past what publish and export accept.
        over = self.client.post(
            self._url(),
            data={"name": "too-long", "description": "x" * (SPEC_DESCRIPTION_MAX_LENGTH + 1), "body": "# Body"},
            format="json",
        )
        assert over.status_code == status.HTTP_400_BAD_REQUEST

        at_limit = self.client.post(
            self._url(),
            data={"name": "at-limit", "description": "x" * SPEC_DESCRIPTION_MAX_LENGTH, "body": "# Body"},
            format="json",
        )
        assert at_limit.status_code == status.HTTP_201_CREATED

    def test_create_skill_with_files(self):
        response = self.client.post(
            self._url(),
            data={
                "name": "skill-with-files",
                "description": "Has bundled files from the start.",
                "body": "# Files",
                "files": [
                    {"path": "scripts/run.sh", "content": "#!/bin/bash\necho hi", "content_type": "text/x-shellscript"},
                    {"path": "references/guide.md", "content": "# Guide"},
                ],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        data = response.json()
        assert data["version"] == 1
        file_manifest = data.get("files", [])
        paths = sorted(f["path"] for f in file_manifest)
        assert paths == ["references/guide.md", "scripts/run.sh"]

        # The bundled file body is fetchable via the file endpoint.
        file_response = self.client.get(f"{self._url()}name/skill-with-files/files/scripts/run.sh")
        assert file_response.status_code == status.HTTP_200_OK
        assert file_response.json()["content"] == "#!/bin/bash\necho hi"
        assert file_response.json()["content_type"] == "text/x-shellscript"

    def test_create_skill_with_oversized_file_fails(self):
        response = self.client.post(
            self._url(),
            data={
                "name": "big-file-skill",
                "description": "Has a huge file.",
                "body": "# Body",
                "files": [
                    {"path": "big.txt", "content": "x" * 1_100_000},
                ],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_create_skill_with_too_many_files_fails(self):
        response = self.client.post(
            self._url(),
            data={
                "name": "many-files-skill",
                "description": "Has too many files.",
                "body": "# Body",
                "files": [{"path": f"file-{i}.txt", "content": "content"} for i in range(MAX_SKILL_FILE_COUNT + 1)],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_create_skill_with_duplicate_file_paths_fails(self):
        response = self.client.post(
            self._url(),
            data={
                "name": "dup-files-skill",
                "description": "Has duplicate file paths.",
                "body": "# Body",
                "files": [
                    {"path": "scripts/run.sh", "content": "echo a"},
                    {"path": "scripts/run.sh", "content": "echo b"},
                ],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    # --- List ---

    def test_list_skills_returns_name_and_description_without_body(self):
        self.create_skill(name="skill-a", description="Does A things.")
        self.create_skill(name="skill-b", description="Does B things.")

        response = self.client.get(self._url())

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["count"] == 2
        results = data["results"]
        assert len(results) == 2
        assert all("description" in r for r in results)
        assert all("body" not in r for r in results)
        # Body-paging metadata is meaningless without the body — it must not leak into the list.
        assert all("body_total_length" not in r and "body_next_offset" not in r for r in results)

    def test_list_skills_reports_spec_problems_in_one_file_query(self):
        # The list serializer drops the file manifest but still reports spec_problems, so the file
        # paths must come from one query for the page, not one query per skill.
        for index in range(3):
            skill = self.create_skill(name=f"skill-{index}", description="Does things.")
            LLMSkillFile.objects.create(skill=skill, path="references/guide.md", content="x")
        broken = self.create_skill(name="broken", description="Does things.")
        # Bypasses the serializer validation so the row looks like one that predates it.
        LLMSkillFile.objects.create(skill=broken, path="references\\guide.md", content="x")

        with CaptureQueriesContext(connection) as captured_queries:
            response = self.client.get(self._url())

        assert response.status_code == status.HTTP_200_OK
        problems_by_name = {result["name"]: result["spec_problems"] for result in response.json()["results"]}
        assert problems_by_name["skill-0"] == []
        assert problems_by_name["broken"] == [
            {
                "code": "file_path_not_canonical",
                "message": "Rename this file to 'references/guide.md'. The stored path does not unpack to that location.",
                "file_path": "references\\guide.md",
            }
        ]
        file_queries = [
            query["sql"]
            for query in captured_queries.captured_queries
            if query["sql"].lstrip().startswith('SELECT "llm_analytics_llmskillfile".')
        ]
        assert len(file_queries) == 1, "\n---\n".join(file_queries)

    def test_list_skills_search_by_name(self):
        self.create_skill(name="pdf-processing", description="Handles PDFs.")
        self.create_skill(name="code-review", description="Reviews code.")

        response = self.client.get(self._url() + "?search=pdf")

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["count"] == 1
        assert response.json()["results"][0]["name"] == "pdf-processing"

    def test_list_skills_search_by_description(self):
        self.create_skill(name="skill-one", description="Handles PDF documents.")
        self.create_skill(name="skill-two", description="Reviews Python code.")

        response = self.client.get(self._url() + "?search=python")

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["count"] == 1
        assert response.json()["results"][0]["name"] == "skill-two"

    def test_list_skills_filter_by_created_by_id(self):
        other_user = self._create_user("other-skills-author@example.com")
        self.create_skill(name="mine-one", description="Mine.")
        self.create_skill(name="mine-two", description="Mine too.")
        self.create_skill(name="theirs", description="Theirs.", created_by=other_user)

        response = self.client.get(self._url() + f"?created_by_id={other_user.id}")

        assert response.status_code == status.HTTP_200_OK
        results = response.json()["results"]
        assert response.json()["count"] == 1
        assert [r["name"] for r in results] == ["theirs"]

    def test_list_skills_without_created_by_id_returns_all(self):
        other_user = self._create_user("other-skills-author@example.com")
        self.create_skill(name="mine", description="Mine.")
        self.create_skill(name="theirs", description="Theirs.", created_by=other_user)

        response = self.client.get(self._url())

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["count"] == 2

    @parameterized.expand(
        [
            ("non_numeric", "abc", ""),
            ("float", "1.5", ""),
            ("conditional", "abc", "*"),
        ]
    )
    def test_list_skills_invalid_created_by_id_returns_400(self, _label, value, etag):
        self.create_skill(name="some-skill")

        response = self.client.get(self._url() + f"?created_by_id={value}", HTTP_IF_NONE_MATCH=etag)

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    @parameterized.expand(
        [
            # (label, query_suffix, expected names) — scouts only, uncategorized only, all categories.
            ("scout_only", "?category=scout", ["signals-scout-errors", "signals-scout-web"]),
            ("uncategorized_only", "?category=", ["ordinary-skill"]),
            ("no_param_returns_all", "", ["ordinary-skill", "signals-scout-errors", "signals-scout-web"]),
        ]
    )
    def test_list_skills_filter_by_category(self, _label, query_suffix, expected_names):
        self.create_skill(name="ordinary-skill", description="Plain.")
        self.create_skill(name="signals-scout-errors", description="A scout.", category="scout")
        self.create_skill(name="signals-scout-web", description="Another scout.", category="scout")

        response = self.client.get(self._url() + query_suffix)

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["count"] == len(expected_names)
        assert sorted(r["name"] for r in response.json()["results"]) == sorted(expected_names)

    @parameterized.expand([("weak",), ("strong",), ("wildcard",)])
    def test_list_answers_304_when_nothing_changed(self, validator: str) -> None:
        self.create_skill(name="skill-a", description="Does A things.")
        first = self.client.get(self._url())
        assert first.status_code == status.HTTP_200_OK
        assert first["ETag"]
        assert first["Cache-Control"] == "private, no-cache"

        etag = first["ETag"]
        if validator == "strong":
            etag = etag.removeprefix("W/")
        elif validator == "wildcard":
            etag = "*"
        second = self.client.get(self._url(), HTTP_IF_NONE_MATCH=etag)

        assert second.status_code == status.HTTP_304_NOT_MODIFIED
        assert second["ETag"] == first["ETag"]
        assert second["X-Skills-Version"] == first["X-Skills-Version"]
        assert not second.content

    @parameterized.expand(
        [
            (
                "publish",
                lambda self: publish_skill_version(
                    self.team, user=self.user, skill_name="skill-a", description="Does B things.", base_version=1
                ),
            ),
            (
                "file_edit",
                lambda self: create_skill_file(
                    self.team, user=self.user, skill_name="skill-a", path="notes.md", content="x"
                ),
            ),
            ("archive", lambda self: archive_skill(self.team, "skill-a", acting_user=None)),
            # Owners are keyed on the skill name, so an owner-only change touches no skill row. The
            # skills version alone cannot see it, and the list serializes owners.
            (
                "owner_change",
                lambda self: set_skill_owners(
                    self.team, "skill-a", [self._create_user("newowner@example.com")], acting_user=None
                ),
            ),
            ("category", lambda self: LLMSkill.objects.filter(team=self.team, name="skill-a").update(category="scout")),
            ("hard_delete", lambda self: LLMSkill.objects.filter(team=self.team, name="skill-a").delete()),
            ("creator_profile", lambda self: User.objects.filter(pk=self.user.pk).update(first_name="Updated")),
            (
                "owner_profile",
                lambda self: User.objects.filter(email="listowner@example.com").update(first_name="Updated"),
            ),
            (
                "owner_access",
                lambda self: OrganizationMembership.objects.filter(
                    organization=self.organization, user__email="listowner@example.com"
                ).delete(),
            ),
        ]
    )
    def test_list_etag_changes_after_a_store_change(self, _label, change):
        self.create_skill(name="skill-a", description="Does A things.")
        set_skill_owners(self.team, "skill-a", [], acting_user=None)
        self.create_skill(name="skill-b", description="Does B things.")
        set_skill_owners(self.team, "skill-b", [self._create_user("listowner@example.com")], acting_user=None)
        first = self.client.get(self._url())

        change(self)
        response = self.client.get(self._url(), HTTP_IF_NONE_MATCH=first["ETag"])

        assert response.status_code == status.HTTP_200_OK
        assert response["ETag"] != first["ETag"]
        assert response.json() != first.json()

    def test_list_etag_does_not_carry_across_a_deploy(self):
        # Every other seed input is a store row, so without the revision a release that serializes
        # the list differently would answer 304 with the previous shape until the next store write.
        self.create_skill(name="skill-a", description="Does A things.")
        with patch("products.skills.backend.api.skills.get_git_commit_short", return_value="1111111111"):
            etag = self.client.get(self._url())["ETag"]

        with patch("products.skills.backend.api.skills.get_git_commit_short", return_value="2222222222"):
            response = self.client.get(self._url(), HTTP_IF_NONE_MATCH=etag)

        assert response.status_code == status.HTTP_200_OK
        assert response["ETag"] != etag

    def test_list_etag_does_not_carry_between_filtered_pages(self):
        self.create_skill(name="pdf-processing", description="Handles PDFs.")
        self.create_skill(name="code-review", description="Reviews code.")
        etag = self.client.get(self._url())["ETag"]

        response = self.client.get(self._url() + "?search=pdf", HTTP_IF_NONE_MATCH=etag)

        assert response.status_code == status.HTTP_200_OK
        assert [r["name"] for r in response.json()["results"]] == ["pdf-processing"]

    def test_list_etag_does_not_carry_between_users(self):
        # Access filtering is per user, so one member's validator must never match another's list.
        other = self._create_user("otherlister@example.com")
        self.create_skill(name="skill-a", description="Does A things.")
        etag = self.client.get(self._url())["ETag"]

        self.client.force_login(other)
        response = self.client.get(self._url(), HTTP_IF_NONE_MATCH=etag)

        assert response.status_code == status.HTTP_200_OK
        assert [r["name"] for r in response.json()["results"]] == ["skill-a"]

    @parameterized.expand([("burst", "Burst"), ("sustained", "Sustained")])
    def test_list_skills_throttles_a_session_caller(self, _label: str, window: str) -> None:
        # The default burst/sustained classes count personal-API-key traffic only, so without its
        # own throttles the list action lets a session or OAuth client poll it with no ceiling.
        self.create_skill(name="throttle-list-skill")
        period = "minute" if window == "Burst" else "hour"
        with (
            patch("posthog.rate_limit.is_rate_limit_enabled", return_value=True),
            patch("posthog.rate_limit.team_is_allowed_to_bypass_throttle", return_value=False),
            patch(f"products.skills.backend.api.skills.SkillList{window}Throttle.rate", new=f"1/{period}"),
            patch("rest_framework.throttling.SimpleRateThrottle.timer", return_value=1000),
        ):
            assert self.client.get(self._url()).status_code == status.HTTP_200_OK
            blocked = self.client.get(self._url())

            assert blocked.status_code == status.HTTP_429_TOO_MANY_REQUESTS, blocked.content
            assert int(blocked["Retry-After"]) > 0

    # --- Search ---

    def test_search_skills_orders_fields_by_relevance_and_skips_non_markdown_file_contents(self):
        self.create_skill(name="needle", description="Exact name match.", body="# Exact")
        self.create_skill(name="needle-name", description="Partial name match.", body="# Name")
        self.create_skill(name="description-skill", description="Contains the needle here.", body="# Description")
        self.create_skill(name="body-skill", description="Body match.", body="# Body\nContains the needle here.")

        path_skill = self.create_skill(name="file-path-skill", description="Path match.", body="# Path")
        LLMSkillFile.objects.create(
            skill=path_skill,
            path="references/needle-guide.txt",
            content="No matching content.",
        )
        content_skill = self.create_skill(name="file-content-skill", description="File match.", body="# File")
        LLMSkillFile.objects.create(
            skill=content_skill,
            path="references/guide.md",
            content="# Guide\nContains the needle here.",
            content_type="text/markdown",
        )
        script_skill = self.create_skill(name="script-content-skill", description="Script match.", body="# Script")
        LLMSkillFile.objects.create(
            skill=script_skill,
            path="scripts/run.py",
            content="print('needle')",
            content_type="text/x-python",
        )

        response = self.client.get(self._url("search?query=NeEdLe"))

        assert response.status_code == status.HTTP_200_OK
        results = response.json()["results"]
        assert [result["name"] for result in results] == [
            "needle",
            "needle-name",
            "description-skill",
            "file-path-skill",
            "body-skill",
            "file-content-skill",
        ]
        assert [result["matches"][0]["matched_field"] for result in results] == [
            "name",
            "name",
            "description",
            "file_path",
            "body",
            "file_content",
        ]
        assert [result["score"] for result in results] == [8000, 3000, 900, 360, 240, 120]
        assert results[4]["matches"][0]["path"] == "SKILL.md"
        assert results[5]["matches"][0]["line"] == 2

    @parameterized.expand(
        [
            (
                "path",
                [
                    {"path": "references/a-support.txt", "content": "No match."},
                    {"path": "references/z-support-queue.txt", "content": "No match."},
                ],
                "references/z-support-queue.txt",
            ),
            (
                "content",
                [
                    {"path": "references/a.md", "content": "Support only.", "content_type": "text/markdown"},
                    {
                        "path": "references/z.md",
                        "content": "Support queue.",
                        "content_type": "text/markdown",
                    },
                ],
                "references/z.md",
            ),
        ]
    )
    def test_search_skills_returns_the_file_that_produced_the_highest_score(
        self, _label: str, files: list[dict[str, str]], expected_path: str
    ) -> None:
        skill = self.create_skill(name="ranked-file-match", description="A ranked file match.", body="# Body")
        for file in files:
            LLMSkillFile.objects.create(skill=skill, **file)

        response = self.client.get(self._url("search?query=support%20queue"))

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["results"][0]["matches"][0]["path"] == expected_path

    def test_search_skills_ranks_multi_token_project_workflow_before_generic_matches(self):
        self.create_skill(
            name="self-driving-support-hero",
            description="Run the prioritized support inbox for tickets by SLA and priority.",
            body="# Support hero\nWork the queue without missing tickets.",
        )
        for index in range(12):
            self.create_skill(
                name=f"generic-support-queue-{index:02d}",
                description="Generic project workflow.",
                body="# Generic\nLook up tickets.",
            )

        response = self.client.get(self._url("search?query=support%20queue%20tickets"))

        assert response.status_code == status.HTTP_200_OK
        results = response.json()["results"]
        assert results[0]["name"] == "self-driving-support-hero"
        assert results[0]["score"] == 213
        assert len(results) == SKILL_SEARCH_RESULT_LIMIT

    def test_search_skills_ranks_exact_name_before_substring_matches(self):
        self.create_skill(name="support", description="Exact match.", body="# Support")
        for index in range(SKILL_SEARCH_RESULT_LIMIT):
            self.create_skill(
                name=f"{chr(ord('a') + index)}-support",
                description="Substring match.",
                body="# Support",
            )

        response = self.client.get(self._url("search?query=support"))

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["results"][0]["name"] == "support"

    def test_search_skills_bounds_token_expansion(self):
        self.create_skill(name="first-token-match", description="Contains alpha.", body="# First")
        self.create_skill(name="long-token-match", description="Contains ninthtoken.", body="# Long")
        self.create_skill(name="overflow-match", description="Contains golf.", body="# Overflow")

        response = self.client.get(
            self._url("search?query=a%20alpha%20bravo%20charlie%20delta%20echo%20foxtrot%20golf%20hotel%20ninthtoken")
        )

        assert response.status_code == status.HTTP_200_OK
        assert [result["name"] for result in response.json()["results"]] == [
            "first-token-match",
            "long-token-match",
        ]

    @parameterized.expand(
        [
            ("ies_plural", "queries", "querying", "Run a query.", True),
            ("u_plural", "bayous", "wetlands", "Explore a bayou.", True),
            ("short_derived_stem", "types", "classification", "Review a stereotype.", False),
            ("distinct_final_character", "states", "statistics", "Analyze numerical data.", False),
        ]
    )
    def test_search_skills_applies_bounded_stemming(
        self, _label: str, query: str, name: str, description: str, should_match: bool
    ) -> None:
        self.create_skill(name=name, description=description, body="# Guide")

        response = self.client.get(self._url(f"search?query={query}"))

        assert response.status_code == status.HTTP_200_OK
        assert [result["name"] for result in response.json()["results"]] == ([name] if should_match else [])

    def test_search_skills_matches_body_and_file_words_through_each_write_path(self):
        body_skill = self.create_skill(name="body-words", description="Body.", body="# Guide\nRun a query.")
        file_skill = self.create_skill(name="file-words", description="File.", body="# Guide")
        LLMSkillFile.objects.bulk_create(
            [
                LLMSkillFile(
                    skill=file_skill,
                    path="references/guide.md",
                    content="Studied cohorts.",
                    content_type="text/markdown",
                ),
                LLMSkillFile(
                    skill=file_skill, path="scripts/run.py", content="print('cohorts')", content_type="text/x-python"
                ),
            ]
        )

        def indexed_paths() -> list[str]:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT path FROM llm_analytics_llmskillfile WHERE skill_id = %s AND search_vector IS NOT NULL "
                    "ORDER BY path",
                    [file_skill.id],
                )
                return [row[0] for row in cursor.fetchall()]

        def search(query: str) -> list[tuple[str, list[str]]]:
            response = self.client.get(self._url(f"search?query={query}"))
            assert response.status_code == status.HTTP_200_OK, response.content
            return [
                (result["name"], [match["excerpt"] for match in result["matches"]])
                for result in response.json()["results"]
            ]

        assert search("running") == [("body-words", ["Run a query."])]
        assert search("studies") == [("file-words", ["Studied cohorts."])]
        assert indexed_paths() == ["references/guide.md"]

        LLMSkillFile.objects.filter(skill=file_skill, path="scripts/run.py").update(path="scripts/run.md")
        LLMSkillFile.objects.filter(skill=file_skill, path="references/guide.md").update(content_type="text/plain")
        assert indexed_paths() == ["references/guide.md", "scripts/run.md"]
        LLMSkillFile.objects.filter(skill=file_skill, path="references/guide.md").update(path="references/guide.txt")
        assert indexed_paths() == ["scripts/run.md"]

        LLMSkill.objects.filter(pk=body_skill.pk).update(body="# Guide\nNothing relevant.")

        assert search("running") == []

    def test_search_skills_saves_and_searches_a_body_past_the_vector_size_limit(self):
        unique_tokens = " ".join(uuid.UUID(int=index).hex for index in range(30_000))
        self.create_skill(name="large-body", description="Large.", body=f"Onboarding checklist.\n{unique_tokens}")

        response = self.client.get(self._url("search?query=onboarding"))

        assert response.status_code == status.HTTP_200_OK, response.content
        assert [result["name"] for result in response.json()["results"]] == ["large-body"]

    def test_search_skills_does_not_stem_singular_s_words(self):
        self.create_skill(name="statue", description="Sculpture reference.", body="# Statue")
        self.create_skill(name="support-workflow", description="Track support status.", body="# Support workflow")

        response = self.client.get(self._url("search?query=status"))

        assert response.status_code == status.HTTP_200_OK
        assert [result["name"] for result in response.json()["results"]] == ["support-workflow"]

    def test_search_skills_limits_file_queries_to_remaining_matches(self):
        path_skill = self.create_skill(name="path-skill", body="# Path\nContains needle.")
        content_skill = self.create_skill(name="content-skill", description="Contains needle.")
        for index in range(3):
            LLMSkillFile.objects.create(
                skill=path_skill,
                path=f"references/needle-{index}.txt",
                content="Unused file content.",
            )
            LLMSkillFile.objects.create(
                skill=content_skill,
                path=f"references/guide-{index}.md",
                content="# Guide\nContains needle.",
                content_type="text/markdown",
            )

        with CaptureQueriesContext(connection) as captured_queries:
            response = self.client.get(self._url("search?query=needle"))

        assert response.status_code == status.HTTP_200_OK
        assert [result["matches"][-1]["matched_field"] for result in response.json()["results"]] == [
            "file_content",
            "file_path",
        ]
        file_queries = [
            query["sql"]
            for query in captured_queries.captured_queries
            if query["sql"].lstrip().startswith('SELECT "llm_analytics_llmskillfile".')
        ]
        assert file_queries
        assert all("LIMIT 1" in query for query in file_queries), "\n---\n".join(file_queries)
        path_queries = [
            query
            for query in file_queries
            if query.lstrip().startswith('SELECT "llm_analytics_llmskillfile"."path" AS "path" FROM ')
        ]
        assert len(path_queries) == 2

    def test_search_skills_returns_only_latest_active_ordinary_skills_for_the_current_team(self):
        self.create_skill(name="current-skill", body="Contains boundary-match.")
        self.create_skill(name="scout-skill", body="Contains boundary-match.", category="scout")
        self.create_skill(name="deleted-skill", body="Contains boundary-match.", deleted=True)
        self.create_skill(name="versioned-skill", body="Old boundary-match.", version=1, is_latest=False)
        self.create_skill(name="versioned-skill", body="Latest content.", version=2, is_latest=True)

        other_team = self.create_team_with_organization(self.organization)
        LLMSkill.objects.create(
            team=other_team,
            name="other-team-skill",
            description="Other team.",
            body="Contains boundary-match.",
            created_by=self.user,
        )

        response = self.client.get(self._url("search?query=boundary-match"))

        assert response.status_code == status.HTTP_200_OK
        assert [result["name"] for result in response.json()["results"]] == ["current-skill"]

        names = ["current-skill", "scout-skill", "deleted-skill", "versioned-skill", "other-team-skill", "missing"]
        response = self.client.post(self._url("by_names"), {"names": names}, format="json")

        assert response.status_code == status.HTTP_200_OK
        assert [result["name"] for result in response.json()["results"]] == ["current-skill", "versioned-skill"]

    @parameterized.expand(
        [
            (f"{endpoint}_{auth_method}_{label}", method, path, body, auth_method, scopes, expected_status)
            for endpoint, method, path, body in [
                ("search", "get", "search?query=scope", None),
                ("skill_md", "get", "name/scope-search-skill/skill-md", None),
                ("by_names", "post", "by_names", {"names": ["scope-search-skill"]}),
            ]
            for auth_method in ["personal_key", "oauth"]
            for label, scopes, expected_status in [
                ("read_scope_allowed", ["llm_skill:read"], status.HTTP_200_OK),
                ("unrelated_scope_denied", ["dashboard:read"], status.HTTP_403_FORBIDDEN),
            ]
        ]
    )
    def test_skill_read_scope_end_to_end(self, _label, method, path, body, auth_method, scopes, expected_status):
        self.create_skill(name="scope-search-skill")
        if auth_method == "personal_key":
            token = self.create_personal_api_key_with_scopes(scopes)
        else:
            app = OAuthApplication.objects.create(
                name="Skill read scope test",
                client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
                authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
                algorithm="RS256",
                redirect_uris="https://example.com/callback",
                organization=self.organization,
                user=self.user,
            )
            token = OAuthAccessToken.objects.create(
                user=self.user,
                application=app,
                token="pha_skill_read_scope_test",
                scope=" ".join(scopes),
                expires=timezone.now() + timedelta(hours=1),
                scoped_teams=[self.team.id],
            ).token
        self.client.logout()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")

        response = getattr(self.client, method)(self._url(path), body, format="json")

        assert response.status_code == expected_status

    @parameterized.expand(
        [
            (f"{auth_method}_{window.lower()}", auth_method, window)
            for auth_method in ["personal_key", "oauth", "session"]
            for window in ["Burst", "Sustained"]
        ]
    )
    def test_search_skills_throttles_each_auth_method(self, _label: str, auth_method: str, window: str) -> None:
        self.create_skill(name="throttle-search-skill")
        self.client.logout()
        if auth_method == "personal_key":
            token = self.create_personal_api_key_with_scopes(["llm_skill:read"])
            self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
        elif auth_method == "oauth":
            app = OAuthApplication.objects.create(
                name="Skill search throttle test",
                client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
                authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
                algorithm="RS256",
                redirect_uris="https://example.com/callback",
                organization=self.organization,
                user=self.user,
            )
            access_token = OAuthAccessToken.objects.create(
                user=self.user,
                application=app,
                token="pha_skill_search_throttle_test",
                scope="llm_skill:read",
                expires=timezone.now() + timedelta(hours=1),
                scoped_teams=[self.team.id],
            )
            self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {access_token.token}")
        else:
            self.client.force_login(self.user)

        period = "minute" if window == "Burst" else "hour"
        with (
            patch("posthog.rate_limit.is_rate_limit_enabled", return_value=True),
            patch("posthog.rate_limit.team_is_allowed_to_bypass_throttle", return_value=False),
            patch(f"products.skills.backend.api.skill_throttles.SkillSearch{window}Throttle.rate", new=f"1/{period}"),
            patch("rest_framework.throttling.SimpleRateThrottle.timer", return_value=1000) as timer,
        ):
            url = self._url("search?query=throttle")
            first = self.client.get(url)
            assert first.status_code == status.HTTP_200_OK, first.content
            assert first.json()["results"][0]["name"] == "throttle-search-skill"
            blocked = self.client.get(url)
            assert blocked.status_code == status.HTTP_429_TOO_MANY_REQUESTS, blocked.content
            assert int(blocked["Retry-After"]) > 0

            assert self.client.get(self._url("name/throttle-search-skill")).status_code == status.HTTP_200_OK

            if auth_method == "personal_key":
                second_key = self.create_personal_api_key_with_scopes(["llm_skill:read"])
                self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {second_key}")
                assert self.client.get(url).status_code == status.HTTP_200_OK
                self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
            elif auth_method == "oauth":
                self.client.credentials()
                self.client.force_login(self.user)
                assert self.client.get(url).status_code == status.HTTP_429_TOO_MANY_REQUESTS

            timer.return_value += 60 if window == "Burst" else 3600
            assert self.client.get(url).status_code == status.HTTP_200_OK

            other_user = User.objects.create_and_join(self.organization, "throttle-other@example.com", None)
            self.client.credentials()
            self.client.force_login(other_user)
            assert self.client.get(url).status_code == status.HTTP_200_OK

    # --- Get by name ---

    def test_get_skill_by_name(self):
        self.create_skill(name="fetch-me", description="Fetchable.", body="# Fetch me body")

        response = self.client.get(self._url("name/fetch-me"))

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["name"] == "fetch-me"
        assert data["description"] == "Fetchable."
        assert data["body"] == "# Fetch me body"
        assert "files" in data

    def test_get_skill_by_name_returns_short_body_whole_without_paging(self):
        self.create_skill(name="whole-body", body="0123456789")

        data = self.client.get(self._url("name/whole-body")).json()

        assert data["body"] == "0123456789"
        assert data["body_total_length"] == 10
        # A body under the default page cap fits in the first page, so nothing is left to fetch.
        assert data["body_next_offset"] is None

    def test_get_skill_by_name_caps_first_page_and_reports_next_offset_without_paging(self):
        # A body larger than the default page cap would be truncated in transit; the un-paged
        # response must hand back a valid continuation offset rather than claiming completeness.
        body = "x" * (DEFAULT_BODY_PAGE_LENGTH + 50)
        self.create_skill(name="huge-body", body=body)

        data = self.client.get(self._url("name/huge-body")).json()

        assert data["body"] == body[:DEFAULT_BODY_PAGE_LENGTH]
        assert data["body_total_length"] == DEFAULT_BODY_PAGE_LENGTH + 50
        assert data["body_next_offset"] == DEFAULT_BODY_PAGE_LENGTH

    @parameterized.expand(
        [
            # label, query, expected_body, expected_next_offset
            ("first_page_has_more", "?body_offset=0&body_length=4", "0123", 4),
            ("middle_page_has_more", "?body_offset=4&body_length=3", "456", 7),
            ("last_page_exact_end", "?body_offset=8&body_length=2", "89", None),
            ("length_past_end", "?body_offset=8&body_length=50", "89", None),
            ("offset_only_returns_remainder", "?body_offset=7", "789", None),
        ]
    )
    def test_get_skill_by_name_pages_through_body(self, _label, query, expected_body, expected_next_offset):
        self.create_skill(name="paged-body", body="0123456789")

        data = self.client.get(self._url(f"name/paged-body{query}")).json()

        assert data["body"] == expected_body
        # Total always reflects the full body, so a client can detect a truncated response.
        assert data["body_total_length"] == 10
        assert data["body_next_offset"] == expected_next_offset

    def test_get_skill_by_name_rejects_negative_body_offset(self):
        self.create_skill(name="bad-offset", body="hello")

        response = self.client.get(self._url("name/bad-offset?body_offset=-1"))

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_get_skill_by_name_returns_file_manifest(self):
        skill = self.create_skill(name="with-files")
        LLMSkillFile.objects.create(skill=skill, path="scripts/setup.sh", content="#!/bin/bash\necho hi")
        # Multibyte on purpose: the MCP Skills extension sizes a file in bytes, so a manifest that
        # reported the character count would understate this one and a host would reject the file.
        LLMSkillFile.objects.create(skill=skill, path="references/guide.md", content="# Guía ✅")

        response = self.client.get(self._url("name/with-files"))

        assert response.status_code == status.HTTP_200_OK
        files = response.json()["files"]
        assert len(files) == 2
        manifest = {f["path"]: f for f in files}
        assert (manifest["scripts/setup.sh"]["line_count"], manifest["scripts/setup.sh"]["char_count"]) == (
            2,
            len("#!/bin/bash\necho hi"),
        )
        guide = manifest["references/guide.md"]
        assert (guide["line_count"], guide["char_count"]) == (1, 8)
        assert guide["size"] == len("# Guía ✅".encode()) == 11
        assert guide["sha256"] == hashlib.sha256("# Guía ✅".encode()).hexdigest()

    def test_get_skill_not_found(self):
        response = self.client.get(self._url("name/nonexistent"))

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_listed_skill_is_readable_by_the_name_and_version_the_list_returned(self):
        self.create_skill(name="signals-scout-drive-session-completion", version=1)

        listed = self.client.get(self._url()).json()["results"][0]
        response = self.client.get(self._url(f"name/{listed['name']}?version={listed['version']}"))

        assert response.status_code == status.HTTP_200_OK
        assert (response.json()["name"], response.json()["version"]) == (listed["name"], listed["version"])

    def test_get_skill_by_near_miss_name_suggests_the_listed_name(self):
        self.create_skill(name="signals-scout-drive-session-completion")

        response = self.client.get(self._url("name/signals-scout-drive-session?version=1"))

        assert response.status_code == status.HTTP_404_NOT_FOUND
        body = response.json()
        assert body["type"] == "skill_not_found"
        assert body["suggestions"] == ["signals-scout-drive-session-completion"]
        assert "signals-scout-drive-session-completion" in body["detail"]

    def test_get_skill_at_absent_version_names_the_versions_the_store_holds(self):
        self.create_skill(name="versioned-skill", version=1, is_latest=False)
        self.create_skill(name="versioned-skill", version=2)

        response = self.client.get(self._url("name/versioned-skill?version=7"))

        assert response.status_code == status.HTTP_404_NOT_FOUND
        body = response.json()
        assert body["type"] == "skill_version_not_found"
        assert body["available_versions"] == [1, 2]
        assert "has no version 7" in body["detail"]

    @parameterized.expand(
        [
            ("no_query_string", "", None),
            ("with_version_query_string", "?version=1", 1),
        ]
    )
    def test_get_skill_by_uuid_redirects_to_name(self, _label, query_suffix, _version):
        skill = self.create_skill(name="uuid-redirect-target")
        skill_id = str(skill.id)

        response = self.client.get(self._url(f"name/{skill_id}{query_suffix}"))

        assert response.status_code == status.HTTP_302_FOUND
        assert "uuid-redirect-target" in response["Location"]
        assert skill_id not in response["Location"]
        if query_suffix:
            assert query_suffix.lstrip("?") in response["Location"]

    def test_get_skill_by_uuid_not_found_returns_404(self):
        nonexistent_id = str(uuid.uuid4())
        response = self.client.get(self._url(f"name/{nonexistent_id}"))

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_get_skill_with_uuid_shaped_name_returns_skill_not_redirect(self):
        uuid_shaped_name = "a1b2c3d4-e5f6-7890-abcd-ef1234567890"
        self.create_skill(name=uuid_shaped_name, body="# UUID-named skill")

        response = self.client.get(self._url(f"name/{uuid_shaped_name}"))

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["name"] == uuid_shaped_name

    # --- Rendered SKILL.md ---

    def test_skill_md_round_trips_every_stored_spec_field(self):
        self.create_skill(
            name="rendered",
            description="Renders a SKILL.md.",
            body="# Rendered\nDo the thing.",
            license="Apache-2.0",
            compatibility="Requires Python 3.12+",
            allowed_tools=["Read", "Bash"],
            metadata={"author": "posthog"},
        )

        response = self.client.get(self._url("name/rendered/skill-md"))

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["name"] == "rendered"
        assert data["version"] == 1
        assert parse_skill_md(data["content"]) == {
            "name": "rendered",
            "description": "Renders a SKILL.md.",
            "license": "Apache-2.0",
            "compatibility": "Requires Python 3.12+",
            "metadata": {"author": "posthog"},
            "allowed_tools": ["Read", "Bash"],
            "body": "# Rendered\nDo the thing.",
        }

    def test_skill_md_frontmatter_matches_the_block_in_the_content(self):
        self.create_skill(name="paired", allowed_tools=["Read"], metadata={"author": "posthog"})

        data = self.client.get(self._url("name/paired/skill-md")).json()

        block = data["content"].split("---\n")[1]
        assert yaml.safe_load(block) == data["frontmatter"]
        assert data["frontmatter"]["metadata"]["version"] == "1"

    def test_skill_md_pins_to_a_requested_version(self):
        self.create_skill(name="pinned", body="# v1", version=1, is_latest=False)
        self.create_skill(name="pinned", body="# v2", version=2)

        data = self.client.get(self._url("name/pinned/skill-md?version=1")).json()

        assert data["version"] == 1
        assert parse_skill_md(data["content"])["body"] == "# v1"
        assert data["frontmatter"]["metadata"]["version"] == "1"

    @parameterized.expand(
        [
            ("missing_skill", "name/nonexistent/skill-md"),
            ("missing_version", "name/rendered/skill-md?version=9"),
            ("manifest_missing_skill", "name/nonexistent/manifest"),
            ("manifest_missing_version", "name/rendered/manifest?version=9"),
        ]
    )
    def test_skill_md_not_found(self, _label, path):
        self.create_skill(name="rendered")

        response = self.client.get(self._url(path))

        assert response.status_code == status.HTTP_404_NOT_FOUND

    # --- Resource manifests ---

    def test_manifest_digests_match_the_served_bytes(self):
        skill = self.create_skill(
            name="served",
            body="# Guía ✅\r\nDo the thing.",
            allowed_tools=["Read"],
            metadata={"author": "posthog", "nested": {"z": "1", "a": "2"}},
        )
        LLMSkillFile.objects.create(skill=skill, path="scripts/run.bat", content="echo hi\r\necho bye\r\n")
        LLMSkillFile.objects.create(
            skill=skill, path="references/guía.md", content="# Guía ✅\n", content_type="text/markdown"
        )

        with CaptureQueriesContext(connection) as captured_queries:
            response = self.client.get(self._url("name/served/manifest"))

        assert response.status_code == status.HTTP_200_OK
        manifest = response.json()
        skill_md = self.client.get(self._url("name/served/skill-md")).json()
        served = {"SKILL.md": skill_md["content"]}
        for path in ("references/guía.md", "scripts/run.bat"):
            served[path] = self.client.get(self._url(f"name/served/files/{path}")).json()["content"]
        assert [resource["path"] for resource in manifest["resources"]] == list(served)
        for resource in manifest["resources"]:
            content = served[resource["path"]].encode("utf-8")
            assert resource["sha256"] == hashlib.sha256(content).hexdigest(), resource["path"]
            assert resource["size"] == len(content), resource["path"]
        assert manifest["frontmatter"] == skill_md["frontmatter"]
        assert manifest["version"] == 1
        assert manifest["file_count"] == 3
        assert manifest["total_size"] == sum(len(content.encode("utf-8")) for content in served.values())
        assert (manifest["servable"], manifest["unservable_reasons"]) == (True, [])
        loaded_content = [
            query["sql"]
            for query in captured_queries.captured_queries
            if '"llm_analytics_llmskill"."body"' in query["sql"]
            or '"llm_analytics_llmskillfile"."content"' in query["sql"]
        ]
        assert loaded_content == []

        listed = self.client.get(self._url("manifests")).json()["results"]
        assert listed == [manifest]

    def test_manifest_pins_to_a_requested_version(self):
        first = self.create_skill(name="pinned", body="# v1", version=1, is_latest=False)
        self.create_skill(name="pinned", body="# v2", version=2)

        data = self.client.get(self._url("name/pinned/manifest?version=1")).json()

        assert data["version"] == 1
        assert data["frontmatter"]["metadata"]["version"] == "1"
        assert data["resources"][0]["sha256"] == first.skill_md_sha256

    @parameterized.expand(
        [
            ("too_many_files", "MCP_MAX_SKILL_FILES", "file_count", -1, {}, ["too_many_files"]),
            ("files_at_limit", "MCP_MAX_SKILL_FILES", "file_count", 0, {}, []),
            ("too_large", "MCP_MAX_SKILL_BYTES", "total_size", -1, {}, ["too_large"]),
            ("bytes_at_limit", "MCP_MAX_SKILL_BYTES", "total_size", 0, {}, []),
            ("digest_missing", None, None, 0, {"content_sha256": None, "content_size": None}, ["digest_missing"]),
            # Bypasses the serializer validation so the row looks like one that predates it.
            ("spec_problems", None, None, 0, {"path": "references\\guide.md"}, ["spec_problems"]),
        ]
    )
    def test_manifest_reports_whether_a_skill_is_servable(
        self, _label, limit_name, measured_field, limit_delta, file_update, expected_reasons
    ):
        skill = self.create_skill(name="limited")
        LLMSkillFile.objects.create(skill=skill, path="references/guide.md", content="# Guide")
        LLMSkillFile.objects.filter(skill=skill).update(**file_update)
        limit_patch: contextlib.AbstractContextManager = contextlib.nullcontext()
        if limit_name:
            measured = self.client.get(self._url("name/limited/manifest")).json()[measured_field]
            limit_patch = patch(f"products.skills.backend.api.skill_manifest.{limit_name}", measured + limit_delta)

        with limit_patch:
            response = self.client.get(self._url("name/limited/manifest"))

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert (data["servable"], data["unservable_reasons"]) == (not expected_reasons, expected_reasons)

    def test_manifests_query_count_does_not_grow_with_the_page(self):
        def add_skills(names: list[str], file_count: int) -> None:
            for name in names:
                skill = self.create_skill(name=name)
                for index in range(file_count):
                    LLMSkillFile.objects.create(skill=skill, path=f"references/{index}.md", content="x")

        add_skills(["skill-a"], file_count=1)
        # The first request warms per-request caches, so it would count queries the page does not cost.
        self.client.get(self._url("manifests"))
        with CaptureQueriesContext(connection) as small_page:
            self.client.get(self._url("manifests"))
        add_skills(["skill-b", "skill-c", "skill-d"], file_count=3)
        with CaptureQueriesContext(connection) as large_page:
            response = self.client.get(self._url("manifests"))

        assert response.status_code == status.HTTP_200_OK
        assert sorted(entry["file_count"] for entry in response.json()["results"]) == [2, 4, 4, 4]
        assert len(large_page.captured_queries) == len(small_page.captured_queries)
        loaded_content = [
            query["sql"]
            for query in large_page.captured_queries
            if '"llm_analytics_llmskill"."body"' in query["sql"]
            or '"llm_analytics_llmskillfile"."content"' in query["sql"]
        ]
        assert loaded_content == []

    @parameterized.expand(
        [
            ("exclude_category", lambda self: "?exclude_category=scout", ["ordinary-skill", "theirs"]),
            ("owner_id", lambda self: f"?owner_id={self.user.id}", ["ordinary-skill", "signals-scout-errors"]),
        ]
    )
    def test_manifests_filter_like_the_list(self, _label, query_suffix, expected_names):
        self.create_skill(name="ordinary-skill")
        self.create_skill(name="signals-scout-errors", category="scout")
        self.create_skill(name="theirs", created_by=self._create_user("manifest-other@example.com"))

        response = self.client.get(self._url("manifests") + query_suffix(self))

        assert response.status_code == status.HTTP_200_OK
        assert sorted(entry["name"] for entry in response.json()["results"]) == expected_names

    def test_manifests_answer_304_until_a_publish(self):
        self.create_skill(name="skill-a")
        first = self.client.get(self._url("manifests"))

        unchanged = self.client.get(self._url("manifests"), HTTP_IF_NONE_MATCH=first["ETag"])
        publish_skill_version(self.team, user=self.user, skill_name="skill-a", body="# Changed", base_version=1)
        changed = self.client.get(self._url("manifests"), HTTP_IF_NONE_MATCH=first["ETag"])

        assert unchanged.status_code == status.HTTP_304_NOT_MODIFIED
        assert changed.status_code == status.HTTP_200_OK
        assert changed["ETag"] != first["ETag"]
        assert [entry["version"] for entry in changed.json()["results"]] == [2]

    # --- Publish new version ---

    def test_publish_new_version(self):
        self.create_skill(name="evolving-skill", body="# V1")

        response = self.client.patch(
            self._url("name/evolving-skill"),
            data={"body": "# V2 - improved", "base_version": 1},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["version"] == 2
        assert data["body"] == "# V2 - improved"
        assert data["is_latest"] is True

    def test_publish_stores_version_description(self):
        self.create_skill(name="described-skill", body="# V1")

        response = self.client.patch(
            self._url("name/described-skill"),
            data={"body": "# V2", "base_version": 1, "version_description": "  Tightened the steps.  "},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["version_description"] == "Tightened the steps."

        resolve = self.client.get(self._url("resolve/name/described-skill"))
        versions = resolve.json()["versions"]
        assert versions[0]["version_description"] == "Tightened the steps."
        assert versions[1]["version_description"] is None

    @parameterized.expand(
        [
            ("note", {"version_description": "  Ported from a repo skill.  "}, "Ported from a repo skill."),
            ("blank", {"version_description": "   "}, None),
            ("absent", {}, None),
        ]
    )
    @patch(SKILL_ANALYTICS_REPORT)
    def test_create_stores_version_description_on_version_one(self, _label, extra, expected, mock_report):
        response = self.client.post(
            self._url(),
            data={"name": "origin-skill", "description": "Has an origin.", "body": "# V1", **extra},
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED, response.content
        assert response.json()["version_description"] == expected
        versions = self.client.get(self._url("resolve/name/origin-skill")).json()["versions"]
        assert [v["version_description"] for v in versions] == [expected]
        assert mock_report.call_args.args[2]["version_description_set"] is (expected is not None)

    def test_publish_carries_forward_unchanged_fields(self):
        self.create_skill(
            name="carry-forward",
            description="Original desc.",
            body="# V1",
            license="MIT",
            compatibility="Python 3.12+",
        )

        response = self.client.patch(
            self._url("name/carry-forward"),
            data={"body": "# V2", "base_version": 1},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["description"] == "Original desc."
        assert data["license"] == "MIT"
        assert data["compatibility"] == "Python 3.12+"

    @parameterized.expand(
        [
            ("drops_the_hash", {"seeded_by": "signals_scout_harness"}),
            ("forges_the_hash", {"seeded_by": "signals_scout_harness", "canonical_hash": "forged"}),
            ("forges_the_seed_tag", {"seeded_by": "someone_else", "canonical_hash": "forged", "source": "elsewhere"}),
        ]
    )
    def test_publish_cannot_rewrite_harness_provenance_metadata(self, _label, supplied_metadata):
        seeded = {"seeded_by": "signals_scout_harness", "canonical_hash": "abc123", "source": "products/signals/skills"}
        self.create_skill(name="signals-scout-health-checks", metadata=seeded)

        response = self.client.patch(
            self._url("name/signals-scout-health-checks"),
            data={"body": "# Repurposed", "metadata": {**supplied_metadata, "note": "mine"}, "base_version": 1},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["metadata"] == {**seeded, "note": "mine"}

    def test_publish_can_update_description(self):
        self.create_skill(name="update-desc", description="Old desc.", body="# Body")

        response = self.client.patch(
            self._url("name/update-desc"),
            data={"description": "New desc.", "body": "# Body v2", "base_version": 1},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["description"] == "New desc."

    def test_publish_rejects_legacy_description_carried_into_new_version(self):
        skill = self.create_skill(
            name="legacy-description",
            description="x" * (SPEC_DESCRIPTION_MAX_LENGTH + 1),
            body="# V1",
        )

        response = self.client.patch(
            self._url("name/legacy-description"),
            data={"body": "# V2", "base_version": 1},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["detail"] == (
            f"Shorten the skill description to {SPEC_DESCRIPTION_MAX_LENGTH} characters before creating a new version."
        )
        skill.refresh_from_db()
        assert skill.is_latest is True
        assert not LLMSkill.objects.filter(name="legacy-description", version=2).exists()

    def test_publish_with_version_conflict_fails(self):
        self.create_skill(name="conflict-skill", body="# V1")
        self.client.patch(
            self._url("name/conflict-skill"),
            data={"body": "# V2", "base_version": 1},
            format="json",
        )

        response = self.client.patch(
            self._url("name/conflict-skill"),
            data={"body": "# V2-conflict", "base_version": 1},
            format="json",
        )

        assert response.status_code == status.HTTP_409_CONFLICT

    def test_publish_copies_files_forward(self):
        skill = self.create_skill(name="files-carry", body="# V1")
        LLMSkillFile.objects.create(skill=skill, path="scripts/run.sh", content="#!/bin/bash")

        response = self.client.patch(
            self._url("name/files-carry"),
            data={"body": "# V2", "base_version": 1},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        new_skill = LLMSkill.objects.get(name="files-carry", version=2, deleted=False)
        assert LLMSkillFile.objects.filter(skill=new_skill).count() == 1
        assert LLMSkillFile.objects.get(skill=new_skill).path == "scripts/run.sh"

    # --- Publish with edits (find/replace) ---

    def test_publish_with_edits_applies_single_replacement(self):
        self.create_skill(name="edit-me", body="# Title\n\nHello world.\n")

        response = self.client.patch(
            self._url("name/edit-me"),
            data={
                "edits": [{"old": "Hello world.", "new": "Hello there."}],
                "base_version": 1,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["version"] == 2
        assert data["body"] == "# Title\n\nHello there.\n"

    def test_publish_with_edits_applies_sequential_replacements(self):
        self.create_skill(name="seq-edits", body="alpha\nbeta\ngamma\n")

        response = self.client.patch(
            self._url("name/seq-edits"),
            data={
                "edits": [
                    {"old": "alpha", "new": "ALPHA"},
                    {"old": "beta", "new": "BETA"},
                ],
                "base_version": 1,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["body"] == "ALPHA\nBETA\ngamma\n"

    @parameterized.expand(
        [
            ("zero_matches", "some content\n", [{"old": "missing", "new": "x"}], None),
            ("multi_matches", "pick pick pick\n", [{"old": "pick", "new": "chose"}], "3 times"),
        ]
    )
    def test_publish_with_edits_apply_errors(self, label, initial_body, edits, detail_fragment):
        skill_name = f"edit-apply-err-{label.replace('_', '-')}"
        self.create_skill(name=skill_name, body=initial_body)

        response = self.client.patch(
            self._url(f"name/{skill_name}"),
            data={"edits": edits, "base_version": 1},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        body_resp = response.json()
        assert body_resp["edit_index"] == 0
        if detail_fragment is not None:
            assert detail_fragment in body_resp["detail"]

    @parameterized.expand(
        [
            (
                "body_and_edits_conflict",
                {
                    "body": "new content\n",
                    "edits": [{"old": "content", "new": "other"}],
                    "base_version": 1,
                },
            ),
            ("empty_edits_list", {"edits": [], "base_version": 1}),
        ]
    )
    def test_publish_rejects_invalid_edit_requests(self, label, payload):
        skill_name = f"invalid-{label.replace('_', '-')}"
        self.create_skill(name=skill_name, body="content\n")

        response = self.client.patch(
            self._url(f"name/{skill_name}"),
            data=payload,
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_publish_with_edits_exceeding_body_size_limit_fails(self):
        # Seed a body just under the 1 MB limit, then edit to push the result over.
        seeded_body = "x" * (1_000_000 - len("MARKER")) + "MARKER"
        self.create_skill(name="size-edit", body=seeded_body)

        response = self.client.patch(
            self._url("name/size-edit"),
            data={
                "edits": [{"old": "MARKER", "new": "MARKER" + "y" * 100}],
                "base_version": 1,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        body_resp = response.json()
        assert body_resp["edit_index"] == 0
        assert "size limit" in body_resp["detail"]

    def test_publish_with_edits_carries_files_forward(self):
        skill = self.create_skill(name="edits-files", body="original\n")
        LLMSkillFile.objects.create(skill=skill, path="references/a.md", content="A")

        response = self.client.patch(
            self._url("name/edits-files"),
            data={
                "edits": [{"old": "original", "new": "edited"}],
                "base_version": 1,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        new_skill = LLMSkill.objects.get(name="edits-files", version=2, deleted=False)
        assert new_skill.body == "edited\n"
        assert LLMSkillFile.objects.filter(skill=new_skill, path="references/a.md").exists()

    # --- Publish with file_edits (per-file find/replace) ---

    def test_publish_with_file_edits_patches_single_file(self):
        skill = self.create_skill(name="file-patch", body="# Body\n")
        LLMSkillFile.objects.create(skill=skill, path="references/ranking.md", content="rank high\n")
        LLMSkillFile.objects.create(skill=skill, path="references/other.md", content="untouched\n")

        response = self.client.patch(
            self._url("name/file-patch"),
            data={
                "file_edits": [
                    {
                        "path": "references/ranking.md",
                        "edits": [{"old": "rank high", "new": "rank higher"}],
                    }
                ],
                "base_version": 1,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        new_skill = LLMSkill.objects.get(name="file-patch", version=2, deleted=False)
        ranking = LLMSkillFile.objects.get(skill=new_skill, path="references/ranking.md")
        other = LLMSkillFile.objects.get(skill=new_skill, path="references/other.md")
        assert ranking.content == "rank higher\n"
        assert other.content == "untouched\n"

    def test_publish_with_file_edits_patches_multiple_files(self):
        skill = self.create_skill(name="multi-patch", body="# Body\n")
        LLMSkillFile.objects.create(skill=skill, path="references/a.md", content="alpha\n")
        LLMSkillFile.objects.create(skill=skill, path="references/b.md", content="beta\n")

        response = self.client.patch(
            self._url("name/multi-patch"),
            data={
                "file_edits": [
                    {"path": "references/a.md", "edits": [{"old": "alpha", "new": "ALPHA"}]},
                    {"path": "references/b.md", "edits": [{"old": "beta", "new": "BETA"}]},
                ],
                "base_version": 1,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        new_skill = LLMSkill.objects.get(name="multi-patch", version=2, deleted=False)
        assert LLMSkillFile.objects.get(skill=new_skill, path="references/a.md").content == "ALPHA\n"
        assert LLMSkillFile.objects.get(skill=new_skill, path="references/b.md").content == "BETA\n"

    @parameterized.expand(
        [
            (
                "unknown_path",
                "references/exists.md",
                "hello\n",
                [{"path": "references/missing.md", "edits": [{"old": "x", "new": "y"}]}],
                "references/missing.md",
                None,
                None,
            ),
            (
                "zero_matches",
                "references/a.md",
                "hello\n",
                [{"path": "references/a.md", "edits": [{"old": "missing", "new": "x"}]}],
                "references/a.md",
                None,
                0,
            ),
            (
                "multi_matches",
                "references/a.md",
                "pick pick\n",
                [{"path": "references/a.md", "edits": [{"old": "pick", "new": "chose"}]}],
                "references/a.md",
                "2 times",
                0,
            ),
        ]
    )
    def test_publish_with_file_edits_apply_errors(
        self,
        label,
        seed_path,
        seed_content,
        file_edits,
        expected_file_path,
        detail_fragment,
        expected_edit_index,
    ):
        skill_name = f"file-edit-apply-err-{label.replace('_', '-')}"
        skill = self.create_skill(name=skill_name, body="# Body\n")
        LLMSkillFile.objects.create(skill=skill, path=seed_path, content=seed_content)

        response = self.client.patch(
            self._url(f"name/{skill_name}"),
            data={"file_edits": file_edits, "base_version": 1},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        body_resp = response.json()
        assert body_resp["file_path"] == expected_file_path
        if expected_edit_index is None:
            assert "edit_index" not in body_resp
        else:
            assert body_resp["edit_index"] == expected_edit_index
        if detail_fragment is not None:
            assert detail_fragment in body_resp["detail"]

    @parameterized.expand(
        [
            (
                "files_and_file_edits_conflict",
                {
                    "files": [{"path": "references/a.md", "content": "new"}],
                    "file_edits": [{"path": "references/a.md", "edits": [{"old": "hello", "new": "bye"}]}],
                    "base_version": 1,
                },
            ),
            (
                "duplicate_file_edit_paths",
                {
                    "file_edits": [
                        {"path": "references/a.md", "edits": [{"old": "a", "new": "A"}]},
                        {"path": "references/a.md", "edits": [{"old": "b", "new": "B"}]},
                    ],
                    "base_version": 1,
                },
            ),
            ("empty_file_edits_list", {"file_edits": [], "base_version": 1}),
            (
                "traversal_path",
                {
                    "file_edits": [
                        {"path": "../escape.md", "edits": [{"old": "a", "new": "b"}]},
                    ],
                    "base_version": 1,
                },
            ),
            (
                "absolute_path",
                {
                    "file_edits": [
                        {"path": "/absolute/path.md", "edits": [{"old": "a", "new": "b"}]},
                    ],
                    "base_version": 1,
                },
            ),
        ]
    )
    def test_publish_rejects_invalid_file_edit_requests(self, label, payload):
        skill_name = f"invalid-file-edit-{label.replace('_', '-')}"
        skill = self.create_skill(name=skill_name, body="# Body\n")
        LLMSkillFile.objects.create(skill=skill, path="references/a.md", content="hello\n")

        response = self.client.patch(
            self._url(f"name/{skill_name}"),
            data=payload,
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_publish_combines_body_edits_and_file_edits(self):
        skill = self.create_skill(name="body-and-file", body="# Title\noriginal\n")
        LLMSkillFile.objects.create(skill=skill, path="references/a.md", content="old\n")

        response = self.client.patch(
            self._url("name/body-and-file"),
            data={
                "edits": [{"old": "original", "new": "updated"}],
                "file_edits": [{"path": "references/a.md", "edits": [{"old": "old", "new": "new"}]}],
                "base_version": 1,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        new_skill = LLMSkill.objects.get(name="body-and-file", version=2, deleted=False)
        assert new_skill.body == "# Title\nupdated\n"
        assert LLMSkillFile.objects.get(skill=new_skill, path="references/a.md").content == "new\n"

    # --- Archive ---

    def test_archive_skill(self):
        self.create_skill(name="to-archive")

        response = self.client.post(self._url("name/to-archive/archive"))

        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert not LLMSkill.objects.filter(name="to-archive", deleted=False).exists()

    # --- Duplicate ---

    def test_duplicate_skill(self):
        skill = self.create_skill(name="original", description="Original skill.", body="# Original")
        LLMSkillFile.objects.create(skill=skill, path="scripts/run.sh", content="#!/bin/bash")

        response = self.client.post(
            self._url("name/original/duplicate"),
            data={"new_name": "the-copy"},
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        data = response.json()
        assert data["name"] == "the-copy"
        assert data["description"] == "Original skill."
        assert data["version"] == 1

        copy_skill = LLMSkill.objects.get(name="the-copy", deleted=False)
        assert LLMSkillFile.objects.filter(skill=copy_skill).count() == 1

    def test_duplicate_rejects_legacy_description_over_spec_limit(self):
        self.create_skill(
            name="legacy-description",
            description="x" * (SPEC_DESCRIPTION_MAX_LENGTH + 1),
        )

        response = self.client.post(
            self._url("name/legacy-description/duplicate"),
            data={"new_name": "legacy-copy"},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["detail"] == (
            f"Shorten the source skill description to {SPEC_DESCRIPTION_MAX_LENGTH} characters before duplicating it."
        )
        assert not LLMSkill.objects.filter(name="legacy-copy").exists()

    @parameterized.expand(
        [
            ("plain-name-copy", "", ""),
            ("review-hog-perspective-my-lens", "", "review_hog"),
            ("plain-copy-of-scout", "scout", ""),
        ]
    )
    def test_duplicate_derives_category_from_new_name(
        self, new_name: str, source_category: str, expected_category: str
    ):
        self.create_skill(name="category-source", category=source_category)

        response = self.client.post(
            self._url("name/category-source/duplicate"),
            data={"new_name": new_name},
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        assert response.json()["category"] == expected_category
        assert LLMSkill.objects.get(name=new_name, deleted=False).category == expected_category

    def test_duplicate_to_existing_name_fails(self):
        self.create_skill(name="source")
        self.create_skill(name="taken")

        response = self.client.post(
            self._url("name/source/duplicate"),
            data={"new_name": "taken"},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    # --- Rename ---

    def test_rename_moves_every_version_with_its_files_and_owners(self):
        v1 = self.create_skill(name="typoo", version=1, is_latest=False)
        v2 = self.create_skill(name="typoo", version=2)
        LLMSkillFile.objects.create(skill=v2, path="scripts/run.sh", content="#!/bin/bash")
        member = User.objects.create_and_join(self.organization, "rename-owner@example.com", None)
        set_skill_owners(self.team, "typoo", [member], acting_user=None)
        updated_at_before = v2.updated_at

        response = self.client.post(
            self._url("name/typoo/rename"),
            data={"new_name": "typo-free"},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        data = response.json()
        assert data["name"] == "typo-free"
        # A rename is not an edit: the version history carries over intact rather than restarting.
        assert data["version"] == 2
        assert data["version_count"] == 2
        assert not LLMSkill.objects.filter(team=self.team, name="typoo", deleted=False).exists()
        assert sorted(
            LLMSkill.objects.filter(team=self.team, name="typo-free", deleted=False).values_list("version", flat=True)
        ) == [1, 2]
        assert [f["path"] for f in data["files"]] == ["scripts/run.sh"]
        assert [o.email for o in resolve_skill_owners(self.team, "typo-free")] == [member.email]
        assert resolve_skill_owners(self.team, "typoo") == []
        # The marketplace plugin version is max(updated_at) across the team, so the rename has to
        # advance it or installs keep the old directory name.
        v1.refresh_from_db()
        v2.refresh_from_db()
        assert v2.updated_at > updated_at_before
        assert v1.name == "typo-free"
        # The name is the first frontmatter key of the rendered SKILL.md, so a digest left behind by
        # the rename describes bytes no version serves any more.
        for version in (v1, v2):
            rendered = version.rendered_skill_md().encode()
            assert version.skill_md_sha256 == hashlib.sha256(rendered).hexdigest()
            assert version.skill_md_size == len(rendered)

    def test_rename_to_an_existing_name_is_rejected(self):
        self.create_skill(name="source")
        self.create_skill(name="taken")

        response = self.client.post(
            self._url("name/source/rename"),
            data={"new_name": "taken"},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert LLMSkill.objects.filter(team=self.team, name="source", deleted=False).exists()

    @parameterized.expand(
        [
            ("out_of_scout", "signals-scout-churn", "churn-watch"),
            ("into_scout", "churn-watch", "signals-scout-churn"),
            ("into_review_hog", "churn-watch", "review-hog-perspective-churn"),
        ]
    )
    def test_rename_touching_a_product_owned_prefix_is_rejected(self, _name: str, old_name: str, new_name: str):
        self.create_skill(name=old_name)

        response = self.client.post(
            self._url(f"name/{old_name}/rename"),
            data={"new_name": new_name},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert LLMSkill.objects.filter(team=self.team, name=old_name, deleted=False).exists()
        assert not LLMSkill.objects.filter(team=self.team, name=new_name).exists()

    @parameterized.expand([("rename", "rename"), ("duplicate", "duplicate")])
    def test_taking_a_bundled_skill_name_is_rejected(self, _label, action):
        self.create_skill(name="source")

        response = self.client.post(
            self._url(f"name/source/{action}"),
            data={"new_name": "signals-scout-logs"},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not LLMSkill.objects.filter(team=self.team, name="signals-scout-logs").exists()

    def test_rename_of_a_missing_skill_is_not_found(self):
        response = self.client.post(
            self._url("name/nope/rename"),
            data={"new_name": "still-nope"},
            format="json",
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND

    # --- Get file ---

    def test_get_file_by_path(self):
        skill = self.create_skill(name="file-skill")
        LLMSkillFile.objects.create(
            skill=skill,
            path="scripts/setup.sh",
            content="#!/bin/bash\necho hello",
            content_type="text/x-shellscript",
        )

        response = self.client.get(self._url("name/file-skill/files/scripts/setup.sh"))

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["path"] == "scripts/setup.sh"
        assert data["content"] == "#!/bin/bash\necho hello"
        assert data["content_type"] == "text/x-shellscript"

    @parameterized.expand(
        [
            # label, query, expected_content, expected_next_offset
            ("no_paging_returns_whole_file", "", "0123456789", None),
            ("first_page_has_more", "?content_offset=0&content_length=4", "0123", 4),
            ("middle_page_has_more", "?content_offset=4&content_length=3", "456", 7),
            ("last_page_exact_end", "?content_offset=8&content_length=2", "89", None),
            ("length_past_end", "?content_offset=8&content_length=50", "89", None),
            ("offset_only_returns_remainder", "?content_offset=7", "789", None),
        ]
    )
    def test_get_file_pages_through_content(self, _label, query, expected_content, expected_next_offset):
        skill = self.create_skill(name="paged-file")
        LLMSkillFile.objects.create(skill=skill, path="references/guide.md", content="0123456789")

        data = self.client.get(self._url(f"name/paged-file/files/references/guide.md{query}")).json()

        assert data["content"] == expected_content
        assert data["content_total_length"] == 10
        assert data["content_next_offset"] == expected_next_offset

    def test_get_file_pages_reconstruct_file_larger_than_one_page(self):
        content = "".join(f"- [ ] queue item {i} — verify ✓\n" for i in range(700))
        skill = self.create_skill(name="large-file")
        LLMSkillFile.objects.create(skill=skill, path="handover.md", content=content)

        pages: list[str] = []
        offset: int | None = 0
        while offset is not None:
            response = self.client.get(
                self._url(f"name/large-file/files/handover.md?content_offset={offset}&content_length=8000")
            )
            assert response.status_code == status.HTTP_200_OK
            data = response.json()
            assert data["content_total_length"] == len(content)
            pages.append(data["content"])
            offset = data["content_next_offset"]

        assert len(pages) > 1
        assert "".join(pages) == content

    def test_get_nonexistent_file_returns_404(self):
        self.create_skill(name="no-files")

        response = self.client.get(self._url("name/no-files/files/missing.txt"))

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert response.json()["type"] == "skill_file_not_found"

    # --- File CRUD (create / delete / rename) ---

    def test_create_file_adds_file_and_bumps_version(self):
        self.create_skill(name="crud-create", body="# V1")

        response = self.client.post(
            self._url("name/crud-create/files"),
            data={"path": "scripts/setup.sh", "content": "#!/bin/bash\necho hi"},
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        data = response.json()
        assert data["version"] == 2
        assert {(f["path"], f["content_type"]) for f in data["files"]} == {("scripts/setup.sh", "text/plain")}
        stored = LLMSkillFile.objects.get(skill__name="crud-create", skill__is_latest=True, path="scripts/setup.sh")
        assert stored.content == "#!/bin/bash\necho hi"

    def test_file_writes_store_version_description_on_the_new_version(self):
        skill = self.create_skill(name="crud-notes", body="# V1")
        LLMSkillFile.objects.create(skill=skill, path="old.md", content="O")

        created = self.client.post(
            self._url("name/crud-notes/files"),
            data={
                "path": "new.md",
                "content": "N",
                "base_version": 1,
                "version_description": "  Added new.md.  ",
            },
            format="json",
        )
        assert created.status_code == status.HTTP_201_CREATED, created.content
        assert created.json()["version"] == 2
        assert created.json()["version_description"] == "Added new.md."

        renamed = self.client.post(
            self._url("name/crud-notes/files-rename"),
            data={
                "old_path": "old.md",
                "new_path": "renamed.md",
                "base_version": 2,
                "version_description": "  Renamed old.md.  ",
            },
            format="json",
        )
        assert renamed.status_code == status.HTTP_200_OK, renamed.content
        assert renamed.json()["version"] == 3
        assert renamed.json()["version_description"] == "Renamed old.md."

        deleted = self.client.delete(
            self._url("name/crud-notes/files/new.md") + "?base_version=3&version_description=%20Removed%20new.md.%20"
        )
        assert deleted.status_code == status.HTTP_200_OK, deleted.content
        assert deleted.json()["version"] == 4
        assert deleted.json()["version_description"] == "Removed new.md."

        without_note = self.client.post(
            self._url("name/crud-notes/files"),
            data={"path": "other.md", "content": "O", "base_version": 4},
            format="json",
        )
        assert without_note.status_code == status.HTTP_201_CREATED, without_note.content
        assert without_note.json()["version"] == 5
        assert without_note.json()["version_description"] is None

        versions = self.client.get(self._url("resolve/name/crud-notes")).json()["versions"]
        assert [v["version_description"] for v in versions] == [
            None,
            "Removed new.md.",
            "Renamed old.md.",
            "Added new.md.",
            None,
        ]

    @parameterized.expand(
        [
            ("create",),
            ("rename",),
            ("delete",),
        ]
    )
    def test_file_write_stores_whitespace_only_version_description_as_null(self, endpoint):
        skill_name = f"crud-blank-note-{endpoint}"
        skill = self.create_skill(name=skill_name, body="# V1")
        LLMSkillFile.objects.create(skill=skill, path="target.md", content="T")

        if endpoint == "create":
            response = self.client.post(
                self._url(f"name/{skill_name}/files"),
                data={"path": "new.md", "content": "N", "version_description": "   "},
                format="json",
            )
        elif endpoint == "rename":
            response = self.client.post(
                self._url(f"name/{skill_name}/files-rename"),
                data={"old_path": "target.md", "new_path": "renamed.md", "version_description": "   "},
                format="json",
            )
        else:
            response = self.client.delete(
                self._url(f"name/{skill_name}/files/target.md") + "?version_description=%20%20%20"
            )

        assert response.status_code in (status.HTTP_200_OK, status.HTTP_201_CREATED), response.content
        assert response.json()["version"] == 2
        assert response.json()["version_description"] is None
        assert LLMSkill.objects.get(team=self.team, name=skill_name, version=2).version_description is None

    @parameterized.expand(
        [
            ("create",),
            ("rename",),
            ("delete",),
        ]
    )
    def test_file_write_rejects_version_description_over_400_characters(self, endpoint):
        skill_name = f"crud-long-note-{endpoint}"
        skill = self.create_skill(name=skill_name, body="# V1")
        LLMSkillFile.objects.create(skill=skill, path="target.md", content="T")
        too_long = "x" * 401

        if endpoint == "create":
            response = self.client.post(
                self._url(f"name/{skill_name}/files"),
                data={"path": "new.md", "content": "N", "version_description": too_long},
                format="json",
            )
        elif endpoint == "rename":
            response = self.client.post(
                self._url(f"name/{skill_name}/files-rename"),
                data={"old_path": "target.md", "new_path": "renamed.md", "version_description": too_long},
                format="json",
            )
        else:
            response = self.client.delete(
                self._url(f"name/{skill_name}/files/target.md") + f"?version_description={too_long}"
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["attr"] == "version_description"
        assert response.json()["code"] == "max_length"
        assert not LLMSkill.objects.filter(team=self.team, name=skill_name, version=2).exists()

    def test_create_file_rejects_legacy_description_carried_into_new_version(self):
        skill = self.create_skill(
            name="legacy-description-file",
            description="x" * (SPEC_DESCRIPTION_MAX_LENGTH + 1),
        )

        response = self.client.post(
            self._url("name/legacy-description-file/files"),
            data={"path": "references/new.md", "content": "new"},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["detail"] == (
            f"Shorten the skill description to {SPEC_DESCRIPTION_MAX_LENGTH} characters before creating a new version."
        )
        skill.refresh_from_db()
        assert skill.is_latest is True
        assert not LLMSkill.objects.filter(name="legacy-description-file", version=2).exists()

    def test_create_file_carries_existing_files_forward(self):
        skill = self.create_skill(name="crud-carry")
        LLMSkillFile.objects.create(skill=skill, path="references/a.md", content="A")

        response = self.client.post(
            self._url("name/crud-carry/files"),
            data={"path": "references/b.md", "content": "B"},
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        paths = {f["path"] for f in response.json()["files"]}
        assert paths == {"references/a.md", "references/b.md"}

    def test_create_file_fails_when_path_exists(self):
        skill = self.create_skill(name="crud-dup")
        LLMSkillFile.objects.create(skill=skill, path="dup.md", content="existing")

        response = self.client.post(
            self._url("name/crud-dup/files"),
            data={"path": "dup.md", "content": "new"},
            format="json",
        )

        assert response.status_code == status.HTTP_409_CONFLICT
        assert "already exists" in response.json()["detail"]

    def test_create_file_rejects_path_traversal(self):
        self.create_skill(name="crud-traversal")

        response = self.client.post(
            self._url("name/crud-traversal/files"),
            data={"path": "../etc/passwd", "content": "no"},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    @parameterized.expand(
        [
            ("last_file_fits", MAX_SKILL_FILE_COUNT - 1, status.HTTP_201_CREATED),
            ("one_past_the_limit", MAX_SKILL_FILE_COUNT, status.HTTP_400_BAD_REQUEST),
        ]
    )
    def test_create_file_enforces_max_file_count(self, _name: str, existing_count: int, expected_status: int):
        skill = self.create_skill(name="crud-max")
        LLMSkillFile.objects.bulk_create(
            [LLMSkillFile(skill=skill, path=f"f{i}.md", content="x") for i in range(existing_count)]
        )

        response = self.client.post(
            self._url("name/crud-max/files"),
            data={"path": "overflow.md", "content": "x"},
            format="json",
        )

        assert response.status_code == expected_status, response.json()
        if expected_status == status.HTTP_400_BAD_REQUEST:
            assert str(MAX_SKILL_FILE_COUNT) in response.json()["detail"]
        else:
            assert len(response.json()["files"]) == MAX_SKILL_FILE_COUNT

    def test_create_file_on_unknown_skill_returns_404(self):
        response = self.client.post(
            self._url("name/missing/files"),
            data={"path": "a.md", "content": "A"},
            format="json",
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_delete_file_removes_file_and_bumps_version(self):
        skill = self.create_skill(name="crud-delete")
        LLMSkillFile.objects.create(skill=skill, path="keep.md", content="K")
        LLMSkillFile.objects.create(skill=skill, path="remove.md", content="R")

        response = self.client.delete(self._url("name/crud-delete/files/remove.md"))

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["version"] == 2
        paths = {f["path"] for f in data["files"]}
        assert paths == {"keep.md"}

    def test_delete_file_returns_404_when_path_missing(self):
        self.create_skill(name="crud-delete-missing")

        response = self.client.delete(self._url("name/crud-delete-missing/files/nope.md"))

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert response.json()["type"] == "skill_file_not_found"

    def test_delete_file_rejects_path_traversal(self):
        self.create_skill(name="crud-delete-traversal")

        response = self.client.delete(self._url("name/crud-delete-traversal/files/..%2Fetc%2Fpasswd"))

        # %2F decodes to '/' so the path *does* reach delete_file; the in-view ".." segment
        # check is what produces the 400. 404 is also tolerated in case routing/middleware
        # rejects it earlier for some setups.
        assert response.status_code in {status.HTTP_400_BAD_REQUEST, status.HTTP_404_NOT_FOUND}

    # Scope enforcement for the shared get_file/delete_file URL lives in
    # LLMSkillViewSet.dangerously_get_required_scopes (see skills.py). It is NOT enforced by
    # the @action decorator on get_file — required_scopes is intentionally absent there to
    # avoid being injected as a URL-pattern initkwarg that would short-circuit the per-method
    # branching. Removing the dangerously_get_required_scopes block in skills.py would
    # silently reintroduce the read-scope DELETE bypass — keep these tests as the safety net.

    @parameterized.expand(
        [
            ("read_scope_denied", ["llm_skill:read"], status.HTTP_403_FORBIDDEN),
            ("write_scope_allowed", ["llm_skill:write"], status.HTTP_200_OK),
        ]
    )
    def test_delete_file_pak_scope_end_to_end(self, _label, scopes, expected_status):
        skill = self.create_skill(name="pak-scope-delete")
        LLMSkillFile.objects.create(skill=skill, path="doomed.md", content="bye")
        api_key = self.create_personal_api_key_with_scopes(scopes)
        self.client.logout()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {api_key}")

        response = self.client.delete(self._url("name/pak-scope-delete/files/doomed.md"))

        assert response.status_code == expected_status, response.json()
        # If the read-scope request was wrongly allowed through, the file would be gone.
        if scopes == ["llm_skill:read"]:
            assert LLMSkillFile.objects.filter(skill=skill, path="doomed.md").exists()

    # write scope implies read in PostHog's scope check (see permissions.py), so a write-scoped
    # key can still GET. We just need to confirm read scope is enough — and that HEAD doesn't 403
    # after dropping required_scopes from get_file's @action (regression guard for the codex bot
    # finding on this PR).
    @parameterized.expand(
        [
            ("get_with_read_scope", "get"),
            ("head_with_read_scope", "head"),
        ]
    )
    def test_get_file_pak_read_scope_end_to_end(self, _label, method):
        skill = self.create_skill(name="pak-scope-get")
        LLMSkillFile.objects.create(skill=skill, path="readable.md", content="hello")
        api_key = self.create_personal_api_key_with_scopes(["llm_skill:read"])
        self.client.logout()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {api_key}")

        response = getattr(self.client, method)(self._url("name/pak-scope-get/files/readable.md"))

        assert response.status_code == status.HTTP_200_OK

    def test_rename_file_moves_file_and_bumps_version(self):
        skill = self.create_skill(name="crud-rename")
        LLMSkillFile.objects.create(skill=skill, path="old/name.md", content="X", content_type="text/markdown")

        response = self.client.post(
            self._url("name/crud-rename/files-rename"),
            data={"old_path": "old/name.md", "new_path": "new/name.md"},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["version"] == 2
        paths = {f["path"]: f["content_type"] for f in data["files"]}
        assert paths == {"new/name.md": "text/markdown"}
        new_file = LLMSkillFile.objects.get(skill__name="crud-rename", skill__is_latest=True)
        assert new_file.path == "new/name.md"
        assert new_file.content == "X"
        assert new_file.content_type == "text/markdown"

    def test_rename_file_returns_404_when_old_path_missing(self):
        self.create_skill(name="crud-rename-missing")

        response = self.client.post(
            self._url("name/crud-rename-missing/files-rename"),
            data={"old_path": "missing.md", "new_path": "new.md"},
            format="json",
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert response.json()["type"] == "skill_file_not_found"

    def test_rename_file_returns_409_when_new_path_exists(self):
        skill = self.create_skill(name="crud-rename-conflict")
        LLMSkillFile.objects.create(skill=skill, path="a.md", content="A")
        LLMSkillFile.objects.create(skill=skill, path="b.md", content="B")

        response = self.client.post(
            self._url("name/crud-rename-conflict/files-rename"),
            data={"old_path": "a.md", "new_path": "b.md"},
            format="json",
        )

        assert response.status_code == status.HTTP_409_CONFLICT

    def test_rename_file_rejects_same_path(self):
        skill = self.create_skill(name="crud-rename-noop")
        LLMSkillFile.objects.create(skill=skill, path="a.md", content="A")

        response = self.client.post(
            self._url("name/crud-rename-noop/files-rename"),
            data={"old_path": "a.md", "new_path": "a.md"},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    @parameterized.expand(
        [
            ("create",),
            ("delete",),
            ("rename",),
        ]
    )
    def test_file_write_respects_base_version(self, endpoint):
        skill_name = f"crud-{endpoint}-bv"
        skill = self.create_skill(name=skill_name, body="# V1")
        LLMSkillFile.objects.create(skill=skill, path="target.md", content="T")

        if endpoint == "create":
            response = self.client.post(
                self._url(f"name/{skill_name}/files"),
                data={"path": "new.md", "content": "N", "base_version": 99},
                format="json",
            )
        elif endpoint == "delete":
            response = self.client.delete(self._url(f"name/{skill_name}/files/target.md") + "?base_version=99")
        else:
            response = self.client.post(
                self._url(f"name/{skill_name}/files-rename"),
                data={"old_path": "target.md", "new_path": "renamed.md", "base_version": 99},
                format="json",
            )

        assert response.status_code == status.HTTP_409_CONFLICT
        assert response.json()["current_version"] == 1
        assert LLMSkillFile.objects.filter(skill__name=skill_name, path="target.md").exists()

    def test_file_crud_sequence_is_chainable_with_base_version(self):
        """Agents should be able to chain create/rename/delete via base_version."""
        self.create_skill(name="crud-chain", body="# V1")

        # v1 -> v2: create a.md with base_version 1
        r1 = self.client.post(
            self._url("name/crud-chain/files"),
            data={"path": "a.md", "content": "A", "base_version": 1},
            format="json",
        )
        assert r1.status_code == status.HTTP_201_CREATED
        assert r1.json()["version"] == 2

        # v2 -> v3: rename with base_version 2
        r2 = self.client.post(
            self._url("name/crud-chain/files-rename"),
            data={"old_path": "a.md", "new_path": "b.md", "base_version": 2},
            format="json",
        )
        assert r2.status_code == status.HTTP_200_OK
        assert r2.json()["version"] == 3

        # v3 -> v4: delete with base_version 3
        r3 = self.client.delete(self._url("name/crud-chain/files/b.md") + "?base_version=3")
        assert r3.status_code == status.HTTP_200_OK
        assert r3.json()["version"] == 4
        assert LLMSkillFile.objects.filter(skill__name="crud-chain", skill__is_latest=True).count() == 0

    # --- Resolve ---

    def test_resolve_returns_skill_with_version_history(self):
        self.create_skill(name="versioned", body="# V1", version=1, is_latest=False)
        self.create_skill(name="versioned", body="# V2", version=2, is_latest=True)

        response = self.client.get(self._url("resolve/name/versioned"))

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["skill"]["name"] == "versioned"
        assert len(data["versions"]) == 2
        assert data["versions"][0]["version"] == 2
        assert data["versions"][1]["version"] == 1

    # --- Publish to community ---

    @patch(COMMUNITY_FLAG, return_value=True)
    @patch("products.skills.backend.api.skill_view_community.publish_skill_to_community")
    def test_publish_to_community_succeeds(self, mock_publish, _mock_flag):
        mock_publish.return_value = {
            "pr_url": "https://github.com/PostHog/community-skills/pull/7",
            "pr_number": 7,
            "branch": "community-skill/make-pr",
        }
        skill = self.create_skill(
            name="make-pr",
            description="Open a PR.",
            body="# Make PR",
            allowed_tools=["query"],
            metadata={
                "tags": ["github"],
                "variables": [{"name": "repository", "prompt": "Repository to update"}],
            },
        )
        LLMSkillFile.objects.create(
            skill=skill, path="references/playbook.md", content="hints", content_type="text/markdown"
        )

        response = self.client.post(
            self._url("name/make-pr/publish-community"),
            data={"expected_skill_id": str(skill.id), "expected_version": 1, "author_handle": "andymaguire"},
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        assert response.json() == mock_publish.return_value
        _, kwargs = mock_publish.call_args
        assert kwargs["slug"] == "make-pr"
        assert kwargs["name"] == "Make Pr"  # default display name = title-cased slug
        assert kwargs["description"] == "Open a PR."
        assert kwargs["tags"] == ["github"]  # falls back to metadata tags
        assert kwargs["metadata"] == skill.metadata
        assert kwargs["allowed_tools"] == ["query"]
        assert kwargs["author_handle"] == "andymaguire"
        assert kwargs["files"] == [
            {"path": "references/playbook.md", "content": "hints", "content_type": "text/markdown"}
        ]
        # A second record of the publish inside the product, beside the analytics event.
        activity = ActivityLog.objects.get(team_id=self.team.id, scope="LLMSkill", activity="published_to_community")
        assert activity.user == self.user
        assert activity.detail is not None
        assert activity.detail["changes"][0]["after"] == "https://github.com/PostHog/community-skills/pull/7"

    @parameterized.expand(
        [
            ("posthog-owned", "own", True, True, True),
            ("external", "other", True, False, False),
            # Self-hosted lists no PostHog organizations, so it marks nothing either way.
            ("no organizations listed on self-hosted", "none", False, None, False),
            # A Cloud region missing the list must not leave an external publish unmarked.
            ("no organizations listed on cloud", "none", True, False, False),
        ]
    )
    @patch(SKILL_ANALYTICS_REPORT)
    @patch(COMMUNITY_FLAG, return_value=True)
    @patch("products.skills.backend.api.skill_view_community.publish_skill_to_community")
    def test_publish_to_community_records_its_origin(
        self,
        _label: str,
        internal_orgs: str,
        cloud: bool,
        expected_mark: bool | None,
        expected_first_party: bool,
        mock_publish,
        _mock_flag,
        mock_report,
    ):
        mock_publish.return_value = {
            "pr_url": "https://github.com/PostHog/community-skills/pull/7",
            "pr_number": 7,
            "branch": "community-skill/make-pr-abc123",
        }
        skill = self.create_skill(name="make-pr", description="Open a PR.", body="# Make PR")
        internal_org_ids = {"own": [str(self.organization.id)], "other": [str(uuid.uuid4())], "none": []}

        with (
            self.settings(POSTHOG_INTERNAL_ORG_IDS=internal_org_ids[internal_orgs]),
            patch("products.skills.backend.api.community_publish_services.is_cloud", return_value=cloud),
        ):
            response = self.client.post(
                self._url("name/make-pr/publish-community"),
                data={"expected_skill_id": str(skill.id), "expected_version": 1},
                format="json",
            )

        assert response.status_code == status.HTTP_201_CREATED, response.content
        assert mock_publish.call_args.kwargs["first_party"] is expected_mark
        published_events = [
            call for call in mock_report.call_args_list if call.args[1] == "llma skill published to community"
        ]
        assert len(published_events) == 1
        assert published_events[0].args[2]["first_party"] is expected_first_party
        assert published_events[0].args[2]["community_branch"] == "community-skill/make-pr-abc123"
        # Otherwise the event takes the user's selected organization, which can differ from the project's.
        assert published_events[0].kwargs["organization"] == self.team.organization

    @parameterized.expand(
        [
            ("reporting the event fails", "analytics"),
            # The activity row is keyed on the skill's first version, found by name.
            ("the skill is renamed while github is called", "rename"),
        ]
    )
    @patch(SKILL_ANALYTICS_REPORT)
    @patch(COMMUNITY_FLAG, return_value=True)
    @patch("products.skills.backend.api.skill_view_community.publish_skill_to_community")
    def test_publish_to_community_keeps_its_activity_row_when(
        self, _label: str, disruption: str, mock_publish, _mock_flag, mock_report
    ):
        skill = self.create_skill(name="make-pr", description="Open a PR.", body="# Make PR")
        result = {
            "pr_url": "https://github.com/PostHog/community-skills/pull/7",
            "pr_number": 7,
            "branch": "community-skill/make-pr-abc123",
        }

        def publish(**_kwargs):
            if disruption == "rename":
                rename_skill(self.team, skill_name="make-pr", new_name="renamed-pr", acting_user=self.user)
            return result

        mock_publish.side_effect = publish
        if disruption == "analytics":
            mock_report.side_effect = ValueError("Invalid IPv6 URL")
        self.client.raise_request_exception = False

        self.client.post(
            self._url("name/make-pr/publish-community"),
            data={"expected_skill_id": str(skill.id), "expected_version": 1},
            format="json",
        )

        activity = ActivityLog.objects.get(team_id=self.team.id, scope="LLMSkill", activity="published_to_community")
        assert activity.item_id == str(skill.pk)

    @parameterized.expand(
        [
            # An explicit empty list means "no tags" and must not fall back to the skill's own tags.
            ("explicit empty list", {"tags": []}, ["github"], []),
            # metadata is an arbitrary dict, and ingest drops an entry whose tags are not all strings.
            ("unusable metadata tags", {}, ["github", 123, {"name": "x"}, "  ", "y" * 65], ["github"]),
            # Sync only lowercases a tag and filtering matches it exactly, so an unstripped tag would
            # publish as one no catalog filter can select.
            ("padded metadata tags", {}, [" github "], ["github"]),
        ]
    )
    @patch(COMMUNITY_FLAG, return_value=True)
    @patch("products.skills.backend.api.skill_view_community.publish_skill_to_community")
    def test_publish_to_community_tags(
        self, _label: str, payload: dict, metadata_tags: list, expected: list, mock_publish, _mock_flag
    ):
        mock_publish.return_value = {"pr_url": "https://github.com/x/y/pull/1", "pr_number": 1, "branch": "b"}
        skill = self.create_skill(name="make-pr", metadata={"tags": metadata_tags})

        response = self.client.post(
            self._url("name/make-pr/publish-community"),
            data={"expected_skill_id": str(skill.id), "expected_version": 1, **payload},
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        assert mock_publish.call_args.kwargs["tags"] == expected

    @parameterized.expand(
        [
            ("unsupported setting", {"network_access": "full"}),
            ("too many tags", {"tags": [f"tag-{index}" for index in range(11)]}),
        ]
    )
    @patch(COMMUNITY_FLAG, return_value=True)
    @patch("products.skills.backend.api.skill_view_community.publish_skill_to_community")
    def test_publish_scout_rejects_an_invalid_config(self, _label: str, scout_config: dict, mock_publish, _mock_flag):
        skill = self.create_skill(name="signals-scout-feed", category="scout")

        response = self.client.post(
            self._url("name/signals-scout-feed/publish-community"),
            data={"expected_skill_id": str(skill.id), "expected_version": skill.version, "scout_config": scout_config},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        mock_publish.assert_not_called()

    @patch(COMMUNITY_FLAG, return_value=True)
    @patch("products.skills.backend.api.skill_view_community.publish_skill_to_community")
    def test_publish_to_community_unknown_skill_returns_404(self, mock_publish, _mock_flag):
        response = self.client.post(self._url("name/does-not-exist/publish-community"), data={}, format="json")

        assert response.status_code == status.HTTP_404_NOT_FOUND
        mock_publish.assert_not_called()

    @patch(COMMUNITY_FLAG, return_value=True)
    @patch("products.skills.backend.api.skill_view_community.publish_skill_to_community")
    def test_publish_to_community_rejects_a_version_that_the_publisher_did_not_review(self, mock_publish, _mock_flag):
        skill = self.create_skill(name="make-pr")

        response = self.client.post(
            self._url("name/make-pr/publish-community"),
            data={"expected_skill_id": str(skill.id), "expected_version": 2},
            format="json",
        )

        assert response.status_code == status.HTTP_409_CONFLICT
        assert response.json()["detail"] == (
            "This skill changed after you reviewed it. Reopen the dialog and review the latest version."
        )
        mock_publish.assert_not_called()

    @patch(COMMUNITY_FLAG, return_value=True)
    @patch("products.skills.backend.api.skill_view_community.publish_skill_to_community")
    def test_publish_to_community_rejects_a_skill_registered_as_a_scout_after_review(self, mock_publish, _mock_flag):
        # Registering a skill as a scout stamps `category` without raising the version, so version
        # alone would let a skill reviewed as an ordinary one publish as a scout on a schedule.
        skill = self.create_skill(name="make-pr")
        LLMSkill.objects.filter(pk=skill.pk).update(category=SCOUT_SKILL_CATEGORY)

        response = self.client.post(
            self._url("name/make-pr/publish-community"),
            data={
                "expected_skill_id": str(skill.id),
                "expected_version": skill.version,
                "expected_category": "",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_409_CONFLICT
        mock_publish.assert_not_called()

    @patch(COMMUNITY_FLAG, return_value=True)
    @patch("products.skills.backend.api.skill_view_community.publish_skill_to_community")
    def test_publish_to_community_accepts_the_category_the_publisher_reviewed(self, mock_publish, _mock_flag):
        mock_publish.return_value = {
            "pr_url": "https://github.com/PostHog/community-skills/pull/1",
            "pr_number": 1,
            "branch": "b",
        }
        skill = self.create_skill(name="make-pr")

        response = self.client.post(
            self._url("name/make-pr/publish-community"),
            data={
                "expected_skill_id": str(skill.id),
                "expected_version": skill.version,
                "expected_category": skill.category,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        mock_publish.assert_called_once()

    @patch(COMMUNITY_FLAG, return_value=True)
    @patch("products.skills.backend.api.skill_view_community.publish_skill_to_community")
    def test_publish_to_community_rejects_a_recreated_skill_with_the_same_version(self, mock_publish, _mock_flag):
        reviewed_skill = self.create_skill(name="make-pr")
        archive_skill(self.team, "make-pr", acting_user=None)
        replacement_skill = self.create_skill(name="make-pr")

        response = self.client.post(
            self._url("name/make-pr/publish-community"),
            data={"expected_skill_id": str(reviewed_skill.id), "expected_version": replacement_skill.version},
            format="json",
        )

        assert response.status_code == status.HTTP_409_CONFLICT
        mock_publish.assert_not_called()

    @parameterized.expand(
        [
            # Longer than CommunitySkill.name: the PR merges and ingest then drops the entry.
            ("over the catalog limit", "x" * 65),
            # The name becomes the commit message, where a trailer would reattribute the App's commit.
            ("spanning two lines", "Make PR\nCo-authored-by: someone <a@b.c>"),
        ]
    )
    @patch(COMMUNITY_FLAG, return_value=True)
    @patch("products.skills.backend.api.skill_view_community.publish_skill_to_community")
    def test_publish_to_community_rejects_display_name(self, _label: str, display_name: str, mock_publish, _mock_flag):
        skill = self.create_skill(name="make-pr")

        response = self.client.post(
            self._url("name/make-pr/publish-community"),
            data={"expected_skill_id": str(skill.id), "expected_version": 1, "display_name": display_name},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        mock_publish.assert_not_called()

    @parameterized.expand([("listed", False), ("removed from the catalog", True)])
    @patch(COMMUNITY_FLAG, return_value=True)
    @patch("products.skills.backend.api.skill_view_community.publish_skill_to_community")
    def test_publish_to_community_onto_an_existing_catalog_slug(
        self, _label: str, deleted: bool, mock_publish, _mock_flag
    ):
        CommunitySkill.objects.create(
            slug="make-pr", name="Make PR", description="Open a PR.", body="# Make PR", deleted=deleted
        )
        skill = self.create_skill(name="make-pr")

        response = self.client.post(
            self._url("name/make-pr/publish-community"),
            data={"expected_skill_id": str(skill.id), "expected_version": 1},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["detail"] == (
            "A community skill named 'make-pr' already exists. Rename your skill to publish it as a new one."
        )
        mock_publish.assert_not_called()

    @patch(COMMUNITY_FLAG, return_value=False)
    @patch("products.skills.backend.api.skill_view_community.publish_skill_to_community")
    def test_publish_to_community_is_gated_on_the_community_flag(self, mock_publish, _mock_flag):
        skill = self.create_skill(name="make-pr")

        response = self.client.post(
            self._url("name/make-pr/publish-community"),
            data={"expected_skill_id": str(skill.id), "expected_version": 1},
            format="json",
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        mock_publish.assert_not_called()

    @patch(COMMUNITY_FLAG, return_value=True)
    @patch("products.skills.backend.api.skill_view_community.publish_skill_to_community")
    def test_publish_to_community_not_configured_returns_503(self, mock_publish, _mock_flag):
        mock_publish.side_effect = CommunitySkillPublishNotConfiguredError("nope")
        skill = self.create_skill(name="make-pr")

        response = self.client.post(
            self._url("name/make-pr/publish-community"),
            data={"expected_skill_id": str(skill.id), "expected_version": 1},
            format="json",
        )

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE

    @patch(COMMUNITY_FLAG, return_value=True)
    @patch("products.skills.backend.api.skill_view_community.publish_skill_to_community")
    def test_publish_to_community_invalid_skill_returns_400(self, mock_publish, _mock_flag):
        # Nothing reached GitHub and republishing the same skill fails the same way, so a 502 would
        # tell the publisher to retry an upstream request that was never the problem.
        mock_publish.side_effect = CommunitySkillPublishValidationError("that slug is reserved")
        skill = self.create_skill(name="make-pr")

        response = self.client.post(
            self._url("name/make-pr/publish-community"),
            data={"expected_skill_id": str(skill.id), "expected_version": 1},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["detail"] == "that slug is reserved"

    @patch(COMMUNITY_FLAG, return_value=True)
    @patch("products.skills.backend.api.skill_view_community.publish_skill_to_community")
    def test_publish_to_community_github_error_returns_502(self, mock_publish, _mock_flag):
        mock_publish.side_effect = CommunitySkillPublishError("github exploded")
        skill = self.create_skill(name="make-pr")

        response = self.client.post(
            self._url("name/make-pr/publish-community"),
            data={"expected_skill_id": str(skill.id), "expected_version": 1},
            format="json",
        )

        assert response.status_code == status.HTTP_502_BAD_GATEWAY


# llm_skill is its own access-control resource (see ACCESS_CONTROL_RESOURCES in
# products/access_control/backend/facade/user_access_control.py) - same as TestSkillMarketplaceRBAC in
# test_marketplace_endpoints.py covers for the git clone endpoint, this covers the JSON skill API.
class TestSkillWriteAnalytics(APIBaseTest):
    # Every skill write reports one product event, and the properties on it power the internal
    # skills adoption dashboards — a renamed event or a dropped property breaks them silently.
    def _url(self, path: str = "") -> str:
        return f"/api/environments/{self.team.id}/llm_skills/{path}"

    def setUp(self) -> None:
        super().setUp()
        self.skill = LLMSkill.objects.create(
            team=self.team,
            name="tracked-skill",
            description="A tracked skill.",
            body="# V1",
            version=1,
            is_latest=True,
            created_by=self.user,
        )
        LLMSkillFile.objects.create(skill=self.skill, path="old.md", content="hi")
        set_skill_owners(self.team, "tracked-skill", [self.user], acting_user=None)

    @parameterized.expand(
        [
            (
                "create",
                "post",
                "",
                {"name": "new-skill", "description": "A new skill.", "body": "# New"},
                "llma skill created",
            ),
            (
                "publish",
                "patch",
                "name/tracked-skill",
                {"body": "# V2", "base_version": 1},
                "llma skill version published",
            ),
            ("archive", "post", "name/tracked-skill/archive", None, "llma skill archived"),
            (
                "duplicate",
                "post",
                "name/tracked-skill/duplicate",
                {"new_name": "copied-skill"},
                "llma skill duplicated",
            ),
            ("rename", "post", "name/tracked-skill/rename", {"new_name": "renamed-skill"}, "llma skill renamed"),
            (
                "create file",
                "post",
                "name/tracked-skill/files",
                {"path": "notes.md", "content": "hi"},
                "llma skill file created",
            ),
            (
                "rename file",
                "post",
                "name/tracked-skill/files-rename",
                {"old_path": "old.md", "new_path": "new.md"},
                "llma skill file renamed",
            ),
            (
                "delete file",
                "delete",
                "name/tracked-skill/files/old.md",
                None,
                "llma skill file deleted",
            ),
        ]
    )
    @patch(SKILL_ANALYTICS_REPORT)
    def test_each_write_reports_its_own_event(self, _label, method, path, data, expected_event, mock_report) -> None:
        response = getattr(self.client, method)(self._url(path), data=data or {}, format="json")

        assert response.status_code in (status.HTTP_200_OK, status.HTTP_201_CREATED, status.HTTP_204_NO_CONTENT), (
            response.content
        )
        assert mock_report.call_count == 1
        reported_user, reported_event, reported_props = mock_report.call_args.args
        assert reported_user == self.user
        assert reported_event == expected_event
        assert reported_props["skill_name"]
        if expected_event.startswith("llma skill file "):
            assert reported_props["version_description_set"] is False

    @parameterized.expand(
        [
            ("create", "post", "name/tracked-skill/files", {"path": "notes.md", "content": "hi"}),
            (
                "rename",
                "post",
                "name/tracked-skill/files-rename",
                {"old_path": "old.md", "new_path": "new.md"},
            ),
            ("delete", "delete", "name/tracked-skill/files/old.md", None),
        ]
    )
    @patch(SKILL_ANALYTICS_REPORT)
    def test_file_writes_report_whether_a_version_note_was_set(self, _label, method, path, data, mock_report) -> None:
        if method == "delete":
            url = self._url(f"{path}?version_description=Removed%20old.md.")
            payload = None
        else:
            url = self._url(path)
            payload = {**data, "version_description": "  Added notes.  "}

        response = getattr(self.client, method)(url, data=payload or {}, format="json")

        assert response.status_code in (status.HTTP_200_OK, status.HTTP_201_CREATED), response.content
        assert mock_report.call_count == 1
        assert mock_report.call_args.args[2]["version_description_set"] is True

    @patch(SKILL_ANALYTICS_REPORT)
    def test_publish_reports_which_parts_of_the_skill_the_caller_changed(self, mock_report) -> None:
        response = self.client.patch(
            self._url("name/tracked-skill"),
            data={"body": "# V2", "description": "Now described.", "base_version": 1},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        props = mock_report.call_args.args[2]
        assert props["base_version"] == 1
        assert props["skill_version"] == 2
        assert props["body_changed"] is True
        assert props["description_changed"] is True
        assert props["files_replaced"] is False
        assert props["owners_changed"] is False
        assert props["edits_used"] is False


class TestSkillActivityLog(APIBaseTest):
    def _url(self, path: str = "") -> str:
        return f"/api/environments/{self.team.id}/llm_skills/{path}"

    def setUp(self) -> None:
        super().setUp()
        self.skill = LLMSkill.objects.create(
            team=self.team,
            name="logged-skill",
            description="A logged skill.",
            body="# V1",
            version=1,
            is_latest=True,
            created_by=self.user,
        )
        LLMSkillFile.objects.create(skill=self.skill, path="old.md", content="hi")
        set_skill_owners(self.team, "logged-skill", [self.user], acting_user=None)
        ActivityLog.objects.filter(team_id=self.team.id).delete()

    def _skill_rows(self) -> list[ActivityLog]:
        return list(ActivityLog.objects.filter(team_id=self.team.id, scope="LLMSkill"))

    @parameterized.expand(
        [
            ("create", "post", "", {"name": "new-skill", "description": "New.", "body": "# New"}, "created", False),
            ("publish", "patch", "name/logged-skill", {"body": "# V2", "base_version": 1}, "updated", True),
            ("archive", "post", "name/logged-skill/archive", None, "deleted", True),
            ("duplicate", "post", "name/logged-skill/duplicate", {"new_name": "copied-skill"}, "created", False),
            ("rename", "post", "name/logged-skill/rename", {"new_name": "renamed-skill"}, "updated", True),
            ("create file", "post", "name/logged-skill/files", {"path": "notes.md", "content": "hi"}, "updated", True),
            (
                "rename file",
                "post",
                "name/logged-skill/files-rename",
                {"old_path": "old.md", "new_path": "new.md"},
                "updated",
                True,
            ),
            ("delete file", "delete", "name/logged-skill/files/old.md", None, "updated", True),
        ]
    )
    def test_each_write_logs_one_row_for_the_logical_skill(
        self, _label, method, path, data, expected_activity, keeps_item_id
    ) -> None:
        response = getattr(self.client, method)(self._url(path), data=data or {}, format="json")

        assert response.status_code in (status.HTTP_200_OK, status.HTTP_201_CREATED, status.HTTP_204_NO_CONTENT), (
            response.content
        )
        rows = self._skill_rows()
        assert [row.activity for row in rows] == [expected_activity]
        assert rows[0].user == self.user
        assert (rows[0].item_id == str(self.skill.pk)) is keeps_item_id

    def test_publish_records_the_version_note_and_what_changed(self) -> None:
        response = self.client.patch(
            self._url("name/logged-skill"),
            data={
                "body": "# V2",
                "description": "Now described.",
                "files": [{"path": "added.md", "content": "new"}],
                "base_version": 1,
                "version_description": "Tighten the instructions",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        rows = self._skill_rows()
        assert len(rows) == 1
        assert rows[0].detail is not None
        changes = {change["field"]: change for change in rows[0].detail["changes"]}
        assert changes["version"]["before"] == 1
        assert changes["version"]["after"] == 2
        assert changes["version_description"]["after"] == "Tighten the instructions"
        assert changes["body"]["before"] is None and changes["body"]["after"] is None
        assert changes["description"]["after"] == "Now described."
        assert changes["files"]["after"] == {"added": ["added.md"], "removed": ["old.md"], "edited": []}

    @parameterized.expand(
        [
            ("create", "post", "name/logged-skill/files", {"path": "notes.md", "content": "hi"}),
            (
                "rename",
                "post",
                "name/logged-skill/files-rename",
                {"old_path": "old.md", "new_path": "new.md"},
            ),
            ("delete", "delete", "name/logged-skill/files/old.md", None),
        ]
    )
    def test_file_writes_record_the_version_note(self, _label, method, path, data) -> None:
        if method == "delete":
            url = self._url(f"{path}?version_description=Tighten%20the%20instructions")
            payload = None
        else:
            url = self._url(path)
            payload = {**data, "version_description": "Tighten the instructions"}

        response = getattr(self.client, method)(url, data=payload or {}, format="json")

        assert response.status_code in (status.HTTP_200_OK, status.HTTP_201_CREATED), response.content
        rows = self._skill_rows()
        assert len(rows) == 1
        assert rows[0].detail is not None
        changes = {change["field"]: change for change in rows[0].detail["changes"]}
        assert changes["version"]["before"] == 1
        assert changes["version"]["after"] == 2
        assert changes["version_description"]["after"] == "Tighten the instructions"

    def test_owner_change_logs_the_owner_ids_without_publishing(self) -> None:
        member = self._create_user("owner2@example.com")

        response = self.client.patch(self._url("name/logged-skill"), data={"owners": [str(member.uuid)]}, format="json")

        assert response.status_code == status.HTTP_200_OK, response.content
        rows = self._skill_rows()
        assert len(rows) == 1
        assert rows[0].detail is not None
        assert rows[0].detail["changes"][0]["field"] == "owners"
        assert rows[0].detail["changes"][0]["before"] == [self.user.id]
        assert rows[0].detail["changes"][0]["after"] == [member.id]

    def test_system_archive_logs_a_system_row(self) -> None:
        archive_skill(self.team, "logged-skill", acting_user=None)

        rows = self._skill_rows()
        assert [(row.activity, row.is_system, row.item_id) for row in rows] == [("deleted", True, str(self.skill.pk))]


class TestSkillAccessControlRBAC(APIBaseTest):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
            {"key": AvailableFeature.ROLE_BASED_ACCESS, "name": AvailableFeature.ROLE_BASED_ACCESS},
        ]
        self.organization.save()
        AccessControl.objects.create(
            team=self.team, resource="project", resource_id=str(self.team.id), access_level="member"
        )
        # Default is "none" - a member only gets skill access via an explicit grant below.
        AccessControl.objects.create(team=self.team, resource="llm_skill", resource_id=None, access_level="none")
        self.skill = LLMSkill.objects.create(
            team=self.team,
            name="make-fractals",
            description="d",
            body="# x\n",
            version=1,
            is_latest=True,
            created_by=self.user,
        )
        self.member = User.objects.create_and_join(self.organization, "rbac-member@posthog.com", "pw")
        self.client.force_login(self.member)

    def _url(self, path: str = "") -> str:
        return f"/api/environments/{self.team.id}/llm_skills/{path}"

    def _grant_llm_skill_access(self, access_level: str) -> None:
        membership = OrganizationMembership.objects.get(user=self.member, organization=self.organization)
        AccessControl.objects.create(
            team=self.team,
            resource="llm_skill",
            resource_id=None,
            access_level=access_level,
            organization_member=membership,
        )

    @parameterized.expand([("none",), ("viewer",)])
    def test_search_filters_object_permissions_before_limiting_results(self, resource_access: str) -> None:
        self._grant_llm_skill_access(resource_access)
        membership = OrganizationMembership.objects.get(user=self.member, organization=self.organization)
        self.skill.body = "Follow search-marker instructions."
        self.skill.save(update_fields=["body"])
        AccessControl.objects.create(
            team=self.team,
            resource="llm_skill",
            resource_id=str(self.skill.id),
            access_level="viewer",
            organization_member=membership,
        )
        for index in range(10):
            restricted = LLMSkill.objects.create(
                team=self.team,
                name=f"search-marker-{index}",
                description="Restricted description.",
                body="Restricted search-marker instructions.",
                created_by=self.user,
            )
            AccessControl.objects.create(
                team=self.team,
                resource="llm_skill",
                resource_id=str(restricted.id),
                access_level="none",
                organization_member=membership,
            )

        response = self.client.get(self._url("search"), {"query": "search-marker"})

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {
            "count": 1,
            "results": [
                {
                    "name": self.skill.name,
                    "description": self.skill.description,
                    "score": 240,
                    "matches": [
                        {
                            "matched_field": "body",
                            "path": "SKILL.md",
                            "line": 1,
                            "excerpt": self.skill.body,
                        }
                    ],
                }
            ],
        }

        names = [self.skill.name, *(f"search-marker-{index}" for index in range(10))]
        response = self.client.post(self._url("by_names"), {"names": names}, format="json")

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {
            "count": 1,
            "results": [{"name": self.skill.name, "description": self.skill.description}],
        }

    def test_not_found_suggestions_omit_skills_the_member_cannot_read(self):
        LLMSkill.objects.create(
            team=self.team,
            name="make-fractals-restricted",
            description="d",
            body="# x\n",
            created_by=self.user,
        )
        AccessControl.objects.create(
            team=self.team,
            resource="llm_skill",
            resource_id=str(self.skill.id),
            access_level="viewer",
            organization_member=OrganizationMembership.objects.get(user=self.member, organization=self.organization),
        )

        response = self.client.get(self._url("name/make-fractal"))

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert response.json()["suggestions"] == ["make-fractals"]

    @parameterized.expand(
        [
            ("list", ""),
            ("get_by_name", "name/{name}"),
            ("skill_md", "name/{name}/skill-md"),
        ]
    )
    def test_member_without_skill_access_cannot_read(self, _action, path):
        path = path.format(name=self.skill.name)
        response = self.client.get(self._url(path))
        assert response.status_code == status.HTTP_403_FORBIDDEN

    @parameterized.expand(
        [
            ("create",),
            ("update_by_name",),
            ("rename",),
        ]
    )
    def test_member_without_skill_access_cannot_write(self, action):
        if action == "create":
            response = self.client.post(
                self._url(), data={"name": "new-skill", "description": "d", "body": "x"}, format="json"
            )
        elif action == "rename":
            response = self.client.post(
                self._url(f"name/{self.skill.name}/rename"),
                data={"new_name": "renamed-fractals"},
                format="json",
            )
        else:
            response = self.client.patch(
                self._url(f"name/{self.skill.name}"),
                data={"description": "d2", "base_version": 1},
                format="json",
            )
        assert response.status_code == status.HTTP_403_FORBIDDEN

    def test_viewer_can_read_but_not_write(self):
        self._grant_llm_skill_access("viewer")

        assert self.client.get(self._url()).status_code == status.HTTP_200_OK
        assert self.client.get(self._url(f"name/{self.skill.name}")).status_code == status.HTTP_200_OK

        create_response = self.client.post(
            self._url(), data={"name": "new-skill", "description": "d", "body": "x"}, format="json"
        )
        assert create_response.status_code == status.HTTP_403_FORBIDDEN

        update_response = self.client.patch(
            self._url(f"name/{self.skill.name}"),
            data={"description": "d2", "base_version": 1},
            format="json",
        )
        assert update_response.status_code == status.HTTP_403_FORBIDDEN

    def test_editor_can_create_and_update(self):
        self._grant_llm_skill_access("editor")

        create_response = self.client.post(
            self._url(), data={"name": "new-skill", "description": "d", "body": "x"}, format="json"
        )
        assert create_response.status_code == status.HTTP_201_CREATED

        update_response = self.client.patch(
            self._url(f"name/{self.skill.name}"),
            data={"description": "d2", "base_version": 1},
            format="json",
        )
        assert update_response.status_code == status.HTTP_200_OK

    @patch(COMMUNITY_FLAG, return_value=True)
    def test_an_object_level_grant_on_one_skill_does_not_allow_publishing_another(self, _mock_flag):
        # AccessControlPermission.has_permission passes anyone holding an object-level grant for the
        # resource, and the name/<slug> actions then load whichever skill the URL names. Ownership is
        # the per-skill claim that stops one grant reaching every skill in the project.
        theirs = LLMSkill.objects.create(
            team=self.team,
            name="theirs",
            description="d",
            body="# x\n",
            version=1,
            is_latest=True,
            created_by=self.user,
        )
        membership = OrganizationMembership.objects.get(user=self.member, organization=self.organization)
        AccessControl.objects.create(
            team=self.team,
            resource="llm_skill",
            resource_id=str(theirs.id),
            access_level="editor",
            organization_member=membership,
        )
        set_skill_owners(self.team, theirs.name, [self.member], acting_user=None)
        set_skill_owners(self.team, self.skill.name, [self.user], acting_user=None)

        response = self.client.post(
            self._url(f"name/{self.skill.name}/publish-community"),
            data={
                "expected_skill_id": str(self.skill.id),
                "expected_version": self.skill.version,
                "author_handle": "someone",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN

    @parameterized.expand(
        [
            ("a skill nobody owns", "make-fractals", status.HTTP_403_FORBIDDEN),
            ("a skill that does not exist", "no-such-skill", status.HTTP_404_NOT_FOUND),
        ]
    )
    @patch(COMMUNITY_FLAG, return_value=True)
    def test_publishing_without_ownership_is_refused(self, _label, skill_name, expected_status, _mock_flag):
        # Resource-level editor is not enough on its own. An ownerless skill is publishable by nobody,
        # because the alternative fallback to edit access reaches every skill in the project again.
        # An unknown slug still answers 404, the way the other name/<slug> actions answer it.
        self._grant_llm_skill_access("editor")

        response = self.client.post(
            self._url(f"name/{skill_name}/publish-community"),
            data={"author_handle": "someone"},
            format="json",
        )

        assert response.status_code == expected_status

    @patch(COMMUNITY_FLAG, return_value=True)
    @patch("products.skills.backend.api.skill_view_community.publish_skill_to_community")
    def test_an_owner_with_editor_access_can_publish(self, mock_publish, _mock_flag):
        mock_publish.return_value = {"pr_url": "https://example.com/pull/1", "pr_number": 1, "branch": "b"}
        self._grant_llm_skill_access("editor")
        set_skill_owners(self.team, self.skill.name, [self.member], acting_user=None)

        response = self.client.post(
            self._url(f"name/{self.skill.name}/publish-community"),
            data={
                "expected_skill_id": str(self.skill.id),
                "expected_version": self.skill.version,
                "author_handle": "someone",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED

    def _other_skill_with_object_grant(self) -> LLMSkill:
        other = LLMSkill.objects.create(
            team=self.team,
            name="theirs",
            description="d",
            body="# x\n",
            version=1,
            is_latest=True,
            created_by=self.user,
        )
        AccessControl.objects.create(
            team=self.team,
            resource="llm_skill",
            resource_id=str(other.id),
            access_level="editor",
            organization_member=OrganizationMembership.objects.get(user=self.member, organization=self.organization),
        )
        return other

    @parameterized.expand(
        [
            ("read by name", "get", "name/make-fractals", None),
            ("resolve by name", "get", "resolve/name/make-fractals", None),
            ("export", "get", "name/make-fractals/export", None),
            ("rendered skill.md", "get", "name/make-fractals/skill-md", None),
            ("update by name", "patch", "name/make-fractals", {"description": "d2", "base_version": 1}),
            ("archive", "post", "name/make-fractals/archive", {}),
            ("duplicate", "post", "name/make-fractals/duplicate", {"new_name": "copy"}),
            ("rename", "post", "name/make-fractals/rename", {"new_name": "renamed-fractals"}),
            ("create file", "post", "name/make-fractals/files", {"path": "notes.md", "content": "x"}),
            ("delete file", "delete", "name/make-fractals/files/SKILL.md", None),
            ("rename file", "post", "name/make-fractals/files-rename", {"old_path": "a.md", "new_path": "b.md"}),
        ]
    )
    def test_an_object_level_grant_on_one_skill_does_not_reach_another(self, _label, method, path, data):
        self._other_skill_with_object_grant()

        call = getattr(self.client, method)
        response = call(self._url(path)) if data is None else call(self._url(path), data=data, format="json")

        assert response.status_code == status.HTTP_403_FORBIDDEN

    def test_an_object_level_grant_reaches_the_skill_it_was_granted_on(self):
        other = self._other_skill_with_object_grant()

        response = self.client.patch(
            self._url(f"name/{other.name}"),
            data={"description": "d2", "base_version": 1},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()

    @parameterized.expand(
        [
            (access, endpoint)
            for access in ("none", "viewer")
            for endpoint in ("list", "manifests", "body", "file", "manifest", "id")
        ]
    )
    def test_list_and_reads_respect_individual_skill_grants(self, resource_access: str, endpoint: str) -> None:
        self._grant_llm_skill_access(resource_access)
        membership = OrganizationMembership.objects.get(user=self.member, organization=self.organization)
        restricted = LLMSkill.objects.create(
            team=self.team,
            name="aaa-restricted",
            description="Restricted description",
            body="Restricted instructions",
            created_by=self.user,
        )
        for skill, access in [(self.skill, "viewer"), (restricted, "none")]:
            AccessControl.objects.create(
                team=self.team,
                resource="llm_skill",
                resource_id=str(skill.id),
                access_level=access,
                organization_member=membership,
            )
            LLMSkillFile.objects.create(skill=skill, path="reference.md", content=f"Reference for {skill.name}")

        if endpoint in ("list", "manifests"):
            url = self._url() if endpoint == "list" else self._url("manifests")
            response = self.client.get(url, {"limit": "1", "order_by": "name"})
            assert response.status_code == status.HTTP_200_OK
            assert response.json()["count"] == 1
            assert [skill["name"] for skill in response.json()["results"]] == [self.skill.name]
            for access, expected_count in [("viewer", 2), ("none", 1)]:
                AccessControl.objects.filter(
                    team=self.team,
                    resource="llm_skill",
                    resource_id=str(restricted.id),
                    organization_member=membership,
                ).update(access_level=access)
                response = self.client.get(url, {"limit": "1", "order_by": "name"}, HTTP_IF_NONE_MATCH=response["ETag"])
                assert response.status_code == status.HTTP_200_OK
                assert response.json()["count"] == expected_count
            return

        allowed_status = status.HTTP_302_FOUND if endpoint == "id" else status.HTTP_200_OK
        for skill, expected_status in [(self.skill, allowed_status), (restricted, status.HTTP_403_FORBIDDEN)]:
            name = str(skill.id) if endpoint == "id" else skill.name
            suffix = {"file": "/files/reference.md", "manifest": "/manifest"}.get(endpoint, "")
            version_params: list[dict[str, int]] = [{}, {"version": 1}]
            for params in version_params:
                response = self.client.get(self._url(f"name/{name}{suffix}"), params)
                assert response.status_code == expected_status, (endpoint, skill.name, params, response.content)

    def test_org_admin_has_full_access_without_explicit_grant(self):
        membership = OrganizationMembership.objects.get(user=self.member, organization=self.organization)
        membership.level = OrganizationMembership.Level.ADMIN
        membership.save()

        response = self.client.post(
            self._url(), data={"name": "new-skill", "description": "d", "body": "x"}, format="json"
        )
        assert response.status_code == status.HTTP_201_CREATED


class TestScoutTrialSkillAPI(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.operator = User.objects.create_and_join(self.organization, "trial-reader@example.com", "pw")
        self.source = LLMSkill.objects.create(
            team=self.team, name="signals-scout-example", description="d", body="saved source", is_latest=False
        )
        self.current = LLMSkill.objects.create(
            team=self.team, name=self.source.name, description="d", body="current source", version=2
        )
        LLMSkillFile.objects.create(skill=self.source, path="guide.md", content="saved guide")
        LLMSkillFile.objects.create(skill=self.current, path="guide.md", content="current guide")
        self.launch = TrialLaunch(
            id=uuid.uuid4(),
            team_id=self.team.id,
            context_id=uuid.uuid4(),
            config_id=uuid.uuid4(),
            user_id=self.operator.id,
            created_at=timezone.now(),
            skill_name=self.source.name,
            skill_version=1,
            skill_body="candidate instructions",
            runtime_adapter="codex",
            model="gpt-5.6-sol",
            reasoning_effort="medium",
            request_hash="fixture",
        )
        marker = {
            "version": 1,
            "launch_id": str(self.launch.id),
            "context_id": str(self.launch.context_id),
            "variant": "",
        }
        self.task = Task.objects.create(
            team=self.team,
            title="scout",
            description="scout",
            origin_product=Task.OriginProduct.SIGNALS_SCOUT,
            origin_key=f"scout-trial:{self.launch.id}",
            created_by=self.operator,
        )
        self.task_run = TaskRun.objects.create(task=self.task, team=self.team, status=TaskRun.Status.IN_PROGRESS)
        SignalScoutRun.objects.for_team(self.team.id).create(
            team=self.team,
            task_run=self.task_run,
            skill_name=self.source.name,
            skill_version=1,
            metadata={"scout_trial": marker},
        )
        application = OAuthApplication.objects.create(
            name="Scout reader",
            client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            algorithm="RS256",
            redirect_uris="https://example.com/callback",
            organization=self.organization,
            user=self.operator,
        )
        self.token = OAuthAccessToken.objects.create(
            user=self.operator,
            application=application,
            token="pha_trial_skill_test",
            scope="llm_skill:read signal_scout_internal:write scout_experiment_internal:read",
            expires=timezone.now() + timedelta(hours=1),
            scoped_teams=[self.team.id],
            sandbox_task_id=self.task.id,
        )
        self.task_run.state = {"sandbox_oauth_token_ids": [str(self.token.pk)]}
        self.task_run.save(update_fields=["state"])
        self.client.logout()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {self.token.token}")

    def _url(self, suffix: str = "") -> str:
        return f"/api/environments/{self.team.id}/llm_skills/name/{self.source.name}{suffix}"

    @parameterized.expand([("latest", ""), ("explicit_current", "version=2&")])
    def test_bound_scout_reads_its_candidate_and_pinned_files(self, _label: str, query: str) -> None:
        LLMSkill.objects.create(team=self.team, name="another-skill", description="d", body="other instructions")
        with patch("posthog.storage.object_storage.read", return_value=self.launch.model_dump_json()):
            first = self.client.get(self._url(f"?{query}body_length=10"))
            rest = self.client.get(self._url("?body_offset=10"))
            guide = self.client.get(self._url(f"/files/guide.md?{query}"))
            markdown = self.client.get(self._url(f"/skill-md?{query}"))
            resolved = self.client.get(
                f"/api/projects/{self.team.id}/llm_skills/resolve/name/{self.source.name}?{query}"
            )
            exported = self.client.get(self._url(f"/export?{query}"))
            manifest = self.client.get(self._url(f"/manifest?{query}"))
            listed = self.client.get(f"/api/projects/{self.team.id}/llm_skills/")
            listed_manifests = self.client.get(f"/api/projects/{self.team.id}/llm_skills/manifests/")
            other = self.client.get(
                f"/api/environments/{self.team.id}/llm_skills/name/another-skill?launch_id={uuid.uuid4()}"
            )

        assert first.status_code == rest.status_code == guide.status_code == status.HTTP_200_OK
        assert first.json()["body"] + rest.json()["body"] == self.launch.skill_body
        assert first.json()["body_total_length"] == len(self.launch.skill_body)
        assert first.json()["body_next_offset"] == 10
        assert first.json()["version"] == 1
        assert guide.json()["content"] == "saved guide"
        assert markdown.status_code == resolved.status_code == status.HTTP_200_OK
        assert exported.status_code == status.HTTP_403_FORBIDDEN
        assert resolved.json()["skill"]["body"] == self.launch.skill_body
        assert resolved.json()["skill"]["version"] == 1
        rendered = markdown.json()["content"]
        assert parse_skill_md(rendered)["body"] == self.launch.skill_body
        assert markdown.json()["version"] == 1
        assert listed.status_code == status.HTTP_200_OK
        listed_skill = next(skill for skill in listed.json()["results"] if skill["name"] == self.source.name)
        assert listed_skill["version"] == 1
        rendered_sha256 = hashlib.sha256(rendered.encode("utf-8")).hexdigest()
        listed_manifest = next(m for m in listed_manifests.json()["results"] if m["name"] == self.source.name)
        for served in (manifest.json(), listed_manifest):
            assert served["version"] == 1
            skill_md = served["resources"][0]
            assert (skill_md["path"], skill_md["sha256"]) == ("SKILL.md", rendered_sha256)
        assert other.status_code == status.HTTP_200_OK
        assert other.json()["body"] == "other instructions"
        self.source.refresh_from_db()
        self.current.refresh_from_db()
        assert self.source.body == "saved source"
        assert self.current.body == "current source"

    @parameterized.expand([("trial", True), ("regular", False)])
    def test_full_bundle_cannot_bypass_candidate_instructions(self, _label: str, is_trial: bool) -> None:
        if not is_trial:
            self.token.scope = "llm_skill:read signal_scout_internal:write"
            self.token.save(update_fields=["scope"])
        url = f"/api/projects/{self.team.id}/llm_skills/bundle/"
        with patch("products.skills.backend.api.skill_view_transfer.posthog_feature_flag_value", return_value=True):
            full = self.client.get(url, {"content": "full"})
            stub = self.client.get(url)
        assert full.status_code == (status.HTTP_403_FORBIDDEN if is_trial else status.HTTP_200_OK)
        assert stub.status_code == status.HTTP_200_OK

    def test_regular_scout_reads_current_source(self) -> None:
        self.token.scope = "llm_skill:read signal_scout_internal:write"
        self.token.save(update_fields=["scope"])
        with patch("posthog.storage.object_storage.read") as storage_read:
            response = self.client.get(self._url())
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["body"] == "current source"
        storage_read.assert_not_called()

    @parameterized.expand([("current",), ("source",)])
    def test_private_prompt_keeps_object_access_checks(self, blocked: str) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
            {"key": AvailableFeature.ROLE_BASED_ACCESS, "name": AvailableFeature.ROLE_BASED_ACCESS},
        ]
        self.organization.save()
        AccessControl.objects.create(
            team=self.team, resource="project", resource_id=str(self.team.id), access_level="member"
        )
        AccessControl.objects.create(team=self.team, resource="llm_skill", resource_id=None, access_level="viewer")
        AccessControl.objects.create(
            team=self.team, resource="llm_skill", resource_id=str(getattr(self, blocked).id), access_level="none"
        )
        cache.clear()
        with patch("posthog.storage.object_storage.read", return_value=self.launch.model_dump_json()):
            response = self.client.get(self._url())
        assert response.status_code == status.HTTP_403_FORBIDDEN

    @parameterized.expand([("different_task",), ("unregistered_token",), ("different_run",), ("wrong_origin",)])
    def test_private_prompt_rejects_unbound_identity(self, mismatch: str) -> None:
        if mismatch == "different_task":
            self.token.sandbox_task_id = uuid.uuid4()
            self.token.save(update_fields=["sandbox_task_id"])
        elif mismatch == "wrong_origin":
            self.task.origin_key = "ordinary-task"
            self.task.save(update_fields=["origin_key"])
        else:
            if mismatch == "different_run":
                TaskRun.objects.create(
                    task=self.task,
                    team=self.team,
                    status=TaskRun.Status.IN_PROGRESS,
                    state={"sandbox_oauth_token_ids": [str(self.token.pk)]},
                )
            self.task_run.state = {}
            self.task_run.save(update_fields=["state"])
        with patch("posthog.storage.object_storage.read") as storage_read:
            response = self.client.get(self._url())
        assert response.status_code == status.HTTP_403_FORBIDDEN
        storage_read.assert_not_called()


_VARIANT_SCOUT = "signals-scout-example"
_VARIANT_FLAG = "scout-example-skill"


class TestScoutRunSkillVariantAPI(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.skill = LLMSkill.objects.create(
            team=self.team, name=_VARIANT_SCOUT, description="d", body="canonical body"
        )
        LLMSkillFile.objects.create(skill=self.skill, path="references/guide.md", content="canonical guide")
        self.task = Task.objects.create(
            team=self.team,
            title="scout",
            description="scout",
            origin_product=Task.OriginProduct.SIGNALS_SCOUT,
            created_by=self.user,
        )
        self.task_run = TaskRun.objects.create(task=self.task, team=self.team, status=TaskRun.Status.IN_PROGRESS)
        self.scout_run = SignalScoutRun.objects.for_team(self.team.id).create(
            team=self.team,
            task_run=self.task_run,
            skill_name=_VARIANT_SCOUT,
            skill_version=1,
            metadata={"skill_origin": "canonical", "experiments": {_VARIANT_FLAG: "lean"}},
        )
        application = OAuthApplication.objects.create(
            name="Scout reader",
            client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            algorithm="RS256",
            redirect_uris="https://example.com/callback",
            organization=self.organization,
            user=self.user,
        )
        self.token = OAuthAccessToken.objects.create(
            user=self.user,
            application=application,
            token="pha_skill_variant_test",
            scope="llm_skill:read signal_scout_internal:write",
            expires=timezone.now() + timedelta(hours=1),
            scoped_teams=[self.team.id],
            sandbox_task_id=self.task.id,
        )
        self.task_run.state = {"sandbox_oauth_token_ids": [str(self.token.pk)]}
        self.task_run.save(update_fields=["state"])
        self.client.logout()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {self.token.token}")

        experiment = ScoutExperiment(
            flag_key=_VARIANT_FLAG,
            variants=("control", "lean"),
            unit=ExperimentUnit.PROJECT,
            varies=ExperimentVaries.SKILL_BODY,
            description="Leaner example scout",
            scouts=frozenset({_VARIANT_SCOUT}),
        )
        variant = SkillVariant(
            skill_name=_VARIANT_SCOUT,
            flag_key=_VARIANT_FLAG,
            variant="lean",
            body="lean body",
            files=(
                SkillVariantFile.from_content(path="references/guide.md", content="lean guide"),
                SkillVariantFile.from_content(path="references/added.md", content="added\nfile"),
            ),
        )
        self.enterContext(patch("products.signals.backend.scout_experiments.SCOUT_EXPERIMENTS", (experiment,)))
        self.enterContext(patch("products.signals.backend.scout_experiments.load_skill_variant", return_value=variant))

    def _read(self) -> tuple[dict, dict, dict, int]:
        base = f"/api/environments/{self.team.id}/llm_skills/name/{_VARIANT_SCOUT}"
        skill = self.client.get(f"{base}?version=1")
        guide = self.client.get(f"{base}/files/references/guide.md?version=1")
        added = self.client.get(f"{base}/files/references/added.md?version=1")
        assert skill.status_code == guide.status_code == status.HTTP_200_OK
        return skill.json(), {f["path"]: f for f in skill.json()["files"]}, guide.json(), added.status_code

    def test_treatment_run_reads_the_variant_body_and_files(self) -> None:
        skill, files, guide, added_status = self._read()

        assert skill["body"] == "lean body"
        assert guide["content"] == "lean guide"
        assert added_status == status.HTTP_200_OK
        assert files["references/added.md"]["sha256"] == hashlib.sha256(b"added\nfile").hexdigest()
        assert (files["references/added.md"]["line_count"], files["references/guide.md"]["size"]) == (2, 10)
        self.skill.refresh_from_db()
        assert self.skill.body == "canonical body"
        assert LLMSkillFile.objects.get(skill=self.skill, path="references/guide.md").content == "canonical guide"
        assert not LLMSkillFile.objects.filter(path="references/added.md").exists()

    @parameterized.expand(
        [
            ("control_arm",),
            ("not_exposed",),
            ("edited_row",),
            ("private_trial",),
            ("other_pinned_version",),
            ("unregistered_token",),
            ("token_for_another_task",),
            ("finished_run",),
            ("deleted_task",),
            ("session_user",),
        ]
    )
    def test_every_other_caller_reads_the_stored_row(self, caller: str) -> None:
        metadata = dict(self.scout_run.metadata or {})
        if caller == "control_arm":
            metadata["experiments"] = {_VARIANT_FLAG: "control"}
        elif caller == "not_exposed":
            metadata.pop("experiments")
        elif caller == "edited_row":
            metadata["skill_origin"] = "custom"
        elif caller == "private_trial":
            metadata["scout_trial"] = {"version": 1, "launch_id": str(uuid.uuid4())}
        elif caller == "other_pinned_version":
            self.scout_run.skill_version = 2
        elif caller == "unregistered_token":
            self.task_run.state = {"sandbox_oauth_token_ids": [str(uuid.uuid4())]}
            self.task_run.save(update_fields=["state"])
        elif caller == "token_for_another_task":
            other_task = Task.objects.create(
                team=self.team, title="other", description="other", origin_product=Task.OriginProduct.SIGNALS_SCOUT
            )
            self.token.sandbox_task_id = other_task.id
            self.token.save(update_fields=["sandbox_task_id"])
        elif caller == "finished_run":
            self.task_run.status = TaskRun.Status.COMPLETED
            self.task_run.save(update_fields=["status"])
        elif caller == "deleted_task":
            self.task.deleted = True
            self.task.save(update_fields=["deleted"])
        elif caller == "session_user":
            self.client.credentials()
            self.client.force_login(self.user)
        self.scout_run.metadata = metadata
        self.scout_run.save(update_fields=["metadata", "skill_version"])

        skill, files, guide, added_status = self._read()

        assert skill["body"] == "canonical body"
        assert guide["content"] == "canonical guide"
        assert added_status == status.HTTP_404_NOT_FOUND
        assert list(files) == ["references/guide.md"]


class TestLLMSkillOwners(APIBaseTest):
    """The owners primitive: a durable, version-independent set of owner users on a skill.

    The point of the primitive is that ownership can't drift when the body is edited (the misroute
    that motivated it), so the load-bearing test is `test_owners_survive_version_publish_by_another_user`.
    """

    def _url(self, path: str = "") -> str:
        return f"/api/environments/{self.team.id}/llm_skills/{path}"

    def _member(self, email: str) -> User:
        return User.objects.create_and_join(self.organization, email, None)

    def test_create_seeds_creator_as_owner(self) -> None:
        response = self.client.post(
            self._url(),
            data={"name": "seeded", "description": "d", "body": "# b"},
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        assert [o["email"] for o in response.json()["owners"]] == [self.user.email]

    def test_create_with_explicit_owners_does_not_add_creator(self) -> None:
        member = self._member("owner1@example.com")
        response = self.client.post(
            self._url(),
            data={"name": "explicit", "description": "d", "body": "# b", "owners": [str(member.uuid)]},
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        assert [o["email"] for o in response.json()["owners"]] == [member.email]

    def test_create_with_non_member_owner_is_rejected(self) -> None:
        response = self.client.post(
            self._url(),
            data={"name": "bad-owner", "description": "d", "body": "# b", "owners": [str(uuid.uuid4())]},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not LLMSkill.objects.filter(name="bad-owner").exists()

    def test_update_replaces_then_clears_owners(self) -> None:
        member = self._member("owner2@example.com")
        # Seeded via ORM helper (no owner row) so this exercises setting from empty, then replacing.
        LLMSkill.objects.create(team=self.team, name="editable", description="d", body="# b", created_by=self.user)

        set_resp = self.client.patch(
            self._url("name/editable"),
            data={"owners": [str(member.uuid)], "base_version": 1},
            format="json",
        )
        assert set_resp.status_code == status.HTTP_200_OK, set_resp.json()
        assert [o["email"] for o in set_resp.json()["owners"]] == [member.email]

        # Owner-only PATCHes don't publish a version, so the skill is still at version 1.
        clear_resp = self.client.patch(
            self._url("name/editable"),
            data={"owners": [], "base_version": 1},
            format="json",
        )
        assert clear_resp.status_code == status.HTTP_200_OK, clear_resp.json()
        assert clear_resp.json()["owners"] == []

    def test_update_without_owners_leaves_them_untouched(self) -> None:
        create_skill(self.team, user=self.user, name="untouched", description="d", body="# v1")
        response = self.client.patch(
            self._url("name/untouched"),
            data={"body": "# v2", "base_version": 1},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        assert [o["email"] for o in response.json()["owners"]] == [self.user.email]

    def test_owner_only_update_replaces_owners_without_publishing_a_version(self) -> None:
        # Owners live on the logical skill, so an owner-only PATCH must not mint an identical version
        # (rewriting version-history authorship and burning toward the version limit for a no-op body).
        member = self._member("newowner@example.com")
        create_skill(self.team, user=self.user, name="ownersonly", description="d", body="# b")

        response = self.client.patch(
            self._url("name/ownersonly"),
            data={"owners": [str(member.uuid)], "base_version": 1},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        assert [o["email"] for o in response.json()["owners"]] == [member.email]
        assert response.json()["version"] == 1
        assert LLMSkill.objects.filter(team=self.team, name="ownersonly").count() == 1

    def test_owner_only_update_without_base_version_succeeds(self) -> None:
        # The generated PATCH contract marks every body field optional, so an MCP client can send
        # `{owners: [...]}` alone — that shape must replace owners (skipping the version check), not
        # 400 on a runtime-only base_version requirement the schema doesn't advertise.
        member = self._member("schemaowner@example.com")
        create_skill(self.team, user=self.user, name="noversion", description="d", body="# b")

        response = self.client.patch(
            self._url("name/noversion"),
            data={"owners": [str(member.uuid)]},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        assert [o["email"] for o in response.json()["owners"]] == [member.email]
        assert LLMSkill.objects.filter(team=self.team, name="noversion").count() == 1

    def test_publish_without_base_version_is_rejected(self) -> None:
        # base_version became an optional field for the owner-only shape; any payload that publishes
        # a version must still be forced to carry the optimistic-concurrency anchor.
        create_skill(self.team, user=self.user, name="anchored", description="d", body="# v1")
        response = self.client.patch(
            self._url("name/anchored"),
            data={"body": "# v2"},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "base_version" in str(response.json())

    def test_owner_only_update_with_stale_base_version_conflicts(self) -> None:
        # The optimistic-concurrency contract holds even when no version is published: a stale
        # base_version 409s and leaves ownership untouched.
        member = self._member("wouldbe@example.com")
        create_skill(self.team, user=self.user, name="staleowners", description="d", body="# b")

        response = self.client.patch(
            self._url("name/staleowners"),
            data={"owners": [str(member.uuid)], "base_version": 2},
            format="json",
        )
        assert response.status_code == status.HTTP_409_CONFLICT, response.json()
        assert [o.email for o in resolve_skill_owners(self.team, "staleowners")] == [self.user.email]

    def test_owners_survive_version_publish_by_another_user(self) -> None:
        # The whole reason the primitive exists: editing a shared skill must not transfer ownership to
        # the editor. Reconstructing from version-row `created_by` would return the editor here.
        editor = self._member("editor@example.com")
        create_skill(self.team, user=self.user, name="durable", description="d", body="# v1")
        publish_skill_version(self.team, user=editor, skill_name="durable", body="# v2", base_version=1)

        owners = resolve_skill_owners(self.team, "durable")
        assert [o.email for o in owners] == [self.user.email]

    def test_create_with_empty_owners_creates_with_no_owners(self) -> None:
        # An explicit empty list must mean "no owners", not fall through to the creator-owns default
        # (a truthiness check on the list would silently seed the creator, unlike the update path).
        response = self.client.post(
            self._url(),
            data={"name": "ownerless", "description": "d", "body": "# b", "owners": []},
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        assert response.json()["owners"] == []

    def test_recreated_skill_does_not_inherit_archived_owners(self) -> None:
        # Owners are keyed on the logical `(team, name)`. Archiving must retire them, or a later skill
        # reusing the name inherits the archived skill's owners and routes reports to unrelated people.
        old_owner = self._member("oldowner@example.com")
        create_skill(self.team, user=old_owner, name="reused", description="d", body="# v1")
        assert [o.email for o in resolve_skill_owners(self.team, "reused")] == [old_owner.email]

        archive_skill(self.team, "reused", acting_user=None)
        create_skill(self.team, user=self.user, name="reused", description="d", body="# fresh")

        assert [o.email for o in resolve_skill_owners(self.team, "reused")] == [self.user.email]

    def test_list_filters_to_skills_owned_by_one_user(self) -> None:
        # The owner filter has to match through LLMSkillOwner. created_by_id answers a different
        # question (who published the latest version), so it can't stand in for this.
        member = self._member("filterowner@example.com")
        create_skill(self.team, user=self.user, name="theirs", description="d", body="# b")
        create_skill(self.team, user=self.user, name="mine", description="d", body="# b")
        set_skill_owners(self.team, "theirs", [member], acting_user=None)

        response = self.client.get(self._url() + f"?owner_id={member.id}")

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert [r["name"] for r in response.json()["results"]] == ["theirs"]

    def test_list_owner_filter_excludes_owner_who_lost_access(self) -> None:
        # Owner rows survive a member losing access, so filtering by that member must return nothing
        # rather than surfacing the skills through a stale row.
        member = self._member("goneowner@example.com")
        create_skill(self.team, user=self.user, name="orphaned", description="d", body="# b")
        set_skill_owners(self.team, "orphaned", [member], acting_user=None)

        url = self._url() + f"?owner_id={member.id}"
        etag = self.client.get(url)["ETag"]
        member.organization_memberships.filter(organization=self.organization).delete()

        response = self.client.get(url, HTTP_IF_NONE_MATCH=etag)

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["results"] == []

    def test_skill_get_excludes_owner_who_lost_access(self) -> None:
        # An owner row survives the member losing access; the read path serializes UserBasic, so a
        # former member's profile must not keep leaking through skill-get.
        member = self._member("leaving@example.com")
        create_skill(self.team, user=self.user, name="leaky", description="d", body="# b")
        set_skill_owners(self.team, "leaky", [self.user, member], acting_user=None)

        member.organization_memberships.filter(organization=self.organization).delete()

        response = self.client.get(self._url("name/leaky"))
        assert response.status_code == status.HTTP_200_OK, response.json()
        assert [o["email"] for o in response.json()["owners"]] == [self.user.email]

    def test_owners_are_scoped_to_the_exact_environment(self) -> None:
        # Skills are environment-scoped (LLMSkill filters team=<env>); owners must match. If owners
        # canonicalized to the parent project, two sibling environments' same-named skills would share
        # one owner set — a routing/profile collision. Set distinct owners per env, assert isolation.
        parent = Team.objects.create(organization=self.organization, name="proj")
        env_a = Team.objects.create(organization=self.organization, parent_team=parent, name="env-a")
        env_b = Team.objects.create(organization=self.organization, parent_team=parent, name="env-b")
        alice = self._member("alice@example.com")
        bob = self._member("bob@example.com")

        set_skill_owners(env_a, "shared-name", [alice], acting_user=None)
        set_skill_owners(env_b, "shared-name", [bob], acting_user=None)

        assert [o.email for o in resolve_skill_owners(env_a, "shared-name")] == [alice.email]
        assert [o.email for o in resolve_skill_owners(env_b, "shared-name")] == [bob.email]


class TestLLMSkillDescriptionCapSplit(SimpleTestCase):
    def test_write_serializers_cap_at_spec_limit_while_reads_reflect_storage(self) -> None:
        # The 1024 spec cap gates writes only. Reads expose the 4096 column limit so legacy rows above
        # the cap serialize out; a read schema capped at 1024 would misdescribe those rows.
        create_description = LLMSkillCreateSerializer().fields["description"]
        detail_description = LLMSkillSerializer().fields["description"]
        list_description = LLMSkillListSerializer().fields["description"]

        assert isinstance(create_description, serializers.CharField)
        assert isinstance(detail_description, serializers.CharField)
        assert isinstance(list_description, serializers.CharField)
        assert create_description.max_length == SPEC_DESCRIPTION_MAX_LENGTH
        assert detail_description.max_length == 4096
        assert list_description.max_length == 4096


# Digests must land on every write path: a host that speaks the MCP Skills extension rejects
# content whose bytes disagree with the manifest.
class TestSkillContentDigests(APIBaseTest):
    def _digest_of(self, content: str) -> str:
        return hashlib.sha256(content.encode()).hexdigest()

    def test_create_and_publish_stamp_digests_on_the_skill_and_its_files(self):
        created = create_skill(
            self.team,
            user=self.user,
            name="digested",
            description="A skill",
            body="# Guía ✅",
            # A jsonb column keeps object keys sorted by length and then bytewise, so these come
            # back in neither the written order nor alphabetical order. The digest is stamped
            # before the insert, so it has to describe bytes that do not depend on that order.
            metadata={
                "seeded_by": "example-harness",
                "canonical_hash": "example-hash",
                "source": "example-source",
                "nested": {"z": "1", "a": "2"},
            },
            files=[{"path": "references/guide.md", "content": "# Guía ✅"}],
        )

        # `create_skill` returns the stored row, which is what the store renders its SKILL.md from.
        assert created.skill_md_sha256 == self._digest_of(created.rendered_skill_md())
        assert created.metadata == {"nested": {"z": "1", "a": "2"}}
        assert created.skill_md_size == len(created.rendered_skill_md().encode())
        created_file = LLMSkillFile.objects.get(skill=created)
        assert created_file.content_sha256 == self._digest_of("# Guía ✅")
        assert created_file.content_size == 11

        # The publish path carries files forward with `bulk_create`, which never calls `save()`.
        published = publish_skill_version(
            self.team,
            user=self.user,
            skill_name="digested",
            body="# Changed ✅",
            base_version=1,
        )

        assert published.skill_md_sha256 == self._digest_of(published.rendered_skill_md())
        assert published.skill_md_sha256 != created.skill_md_sha256
        carried = LLMSkillFile.objects.get(skill=published)
        assert carried.content_sha256 == created_file.content_sha256
        assert carried.content_size == 11

    def test_backfill_stamps_legacy_rows_and_is_repeatable(self):
        skill = create_skill(self.team, user=self.user, name="legacy", description="A skill", body="# Body")
        LLMSkillFile.objects.create(skill=skill, path="notes.md", content="# Notes ✅")
        LLMSkill.objects.filter(pk=skill.pk).update(skill_md_sha256=None, skill_md_size=None)
        LLMSkillFile.objects.filter(skill=skill).update(content_sha256=None, content_size=None)

        first = backfill_skill_digests(batch_size=1)

        assert (first.skills, first.files) == (1, 1)
        skill.refresh_from_db()
        stamped_file = LLMSkillFile.objects.get(skill=skill)
        assert skill.skill_md_sha256 == self._digest_of(skill.rendered_skill_md())
        assert stamped_file.content_sha256 == self._digest_of("# Notes ✅")
        assert stamped_file.content_size == 11

        # A second run has nothing left to do, and forcing a recompute leaves the same values.
        assert backfill_skill_digests() == SkillDigestBackfillCounts(skills=0, files=0)
        assert backfill_skill_digests(batch_size=1, recompute=True) == SkillDigestBackfillCounts(skills=1, files=1)
        stamped_file.refresh_from_db()
        assert stamped_file.content_sha256 == self._digest_of("# Notes ✅")


class TestSpecProblems(SimpleTestCase):
    @parameterized.expand(
        [
            ("clean", "my-skill", "Does things.", ["references/guide.md"], []),
            # The exact sidecar path replaces the generated entry rather than colliding with it.
            ("sidecar_exact_path", "my-skill", "Does things.", ["agents/openai.yaml"], []),
            ("malformed_name", "Bad/Name", "Does things.", [], ["name_malformed"]),
            ("empty_description", "my-skill", "   ", [], ["description_empty"]),
            ("overlong_description", "my-skill", "x" * 1025, [], ["description_too_long"]),
            ("invalid_path", "my-skill", "Does things.", ["../escape.md"], ["file_path_invalid"]),
            ("not_canonical_path", "my-skill", "Does things.", ["refs\\guide.md"], ["file_path_not_canonical"]),
            ("case_collision", "my-skill", "Does things.", ["a.md", "A.md"], ["file_path_collides"]),
            ("sidecar_case_variant", "my-skill", "Does things.", ["Agents/OpenAI.yaml"], ["file_path_collides"]),
            (
                "file_where_a_directory_is_needed",
                "my-skill",
                "Does things.",
                ["assets", "assets/logo.png"],
                ["file_path_shadows_directory"],
            ),
        ]
    )
    def test_reports_a_stable_code_per_problem(
        self, _label: str, name: str, description: str, paths: list[str], expected_codes: list[str]
    ) -> None:
        # The codes are the contract the bundle walk, the marketplace walk and the API field share.
        problems = compute_spec_problems(name, description, paths)

        assert [problem.code for problem in problems] == expected_codes

    @parameterized.expand(
        [
            ("case_variant", ["a.md", "A.md"], "Rename this file."),
            # A zip can hold one member twice, and the backslash swap on import can collapse two
            # members onto one path, so a collision is not always a case variant.
            ("exact_duplicate", ["a.md", "a.md"], "Remove this duplicate."),
        ]
    )
    def test_collision_problem_tells_the_author_what_to_change(
        self, _label: str, paths: list[str], expected_instruction: str
    ) -> None:
        problems = compute_spec_problems("my-skill", "Does things.", paths)

        assert [problem.code for problem in problems] == ["file_path_collides"]
        assert problems[0].message.startswith(expected_instruction)

    @parameterized.expand(
        [
            ("bundled_pair", ["assets", "assets/logo.png"], "assets", "Rename 'assets'."),
            # The skill generates `agents/openai.yaml`, so a bundled file named `agents` blocks it.
            ("generated_child", ["agents"], "agents", "Rename 'agents'."),
            (
                "generated_parent",
                ["SKILL.md/notes.txt"],
                "SKILL.md/notes.txt",
                "Move this file out of 'SKILL.md/'.",
            ),
        ]
    )
    def test_shadow_problem_reports_a_file_the_author_can_change(
        self, _label: str, paths: list[str], expected_file_path: str, expected_instruction: str
    ) -> None:
        # SKILL.md and the Codex sidecar are generated for every skill, so the author has no row to
        # rename for either one.
        problems = compute_spec_problems("my-skill", "Does things.", paths)

        assert [problem.file_path for problem in problems] == [expected_file_path]
        assert problems[0].message.startswith(expected_instruction)
