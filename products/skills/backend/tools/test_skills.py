from posthog.test.base import BaseTest
from unittest import TestCase

from asgiref.sync import async_to_sync
from parameterized import parameterized
from pydantic import ValidationError

from posthog.constants import AvailableFeature
from posthog.models import Team, User
from posthog.models.organization import OrganizationMembership

from products.access_control.backend.models.access_control import AccessControl
from products.skills.backend.api.skill_serializers import SPEC_DESCRIPTION_MAX_LENGTH
from products.skills.backend.api.skill_services import publish_skill_version
from products.skills.backend.models.skills import LLMSkill, LLMSkillFile
from products.skills.backend.tools.skills import (
    ArchiveLLMSkillTool,
    CreateLLMSkillTool,
    CreateSkillArgs,
    GetLLMSkillFileTool,
    GetLLMSkillTool,
    ListLLMSkillsTool,
    UpdateLLMSkillTool,
    UpdateSkillArgs,
)

from ee.hogai.tool_errors import MaxToolFatalError, MaxToolRetryableError


def _run(tool, **kwargs):
    return async_to_sync(tool._arun_impl)(**kwargs)


class TestListLLMSkillsTool(BaseTest):
    def _create_skill(self, name: str, description: str, body: str = "body") -> LLMSkill:
        return LLMSkill.objects.create(
            team=self.team,
            name=name,
            description=description,
            body=body,
            created_by=self.user,
        )

    def test_empty_team_returns_friendly_message(self):
        tool = ListLLMSkillsTool(team=self.team, user=self.user)
        result, artifact = _run(tool)
        assert "No shared skills" in result
        assert artifact is None

    def test_lists_skills_with_descriptions(self):
        self._create_skill("audit-error-tracking", "Audit recent error tracking issues.")
        self._create_skill("make-fractals", "Render fractal images.")
        tool = ListLLMSkillsTool(team=self.team, user=self.user)

        result, artifact = _run(tool)

        assert "audit-error-tracking" in result
        assert "Audit recent error tracking issues." in result
        assert "make-fractals" in result
        assert artifact is None

    def test_search_filters_by_name_and_description(self):
        self._create_skill("audit-error-tracking", "Audit recent error tracking issues.")
        self._create_skill("make-fractals", "Render fractal images.")

        tool = ListLLMSkillsTool(team=self.team, user=self.user)
        result, _ = _run(tool, search="fractal")

        assert "make-fractals" in result
        assert "audit-error-tracking" not in result

    def test_search_with_no_matches(self):
        self._create_skill("make-fractals", "Render fractal images.")
        tool = ListLLMSkillsTool(team=self.team, user=self.user)

        result, _ = _run(tool, search="nonexistent")

        assert "No shared skills matched" in result
        assert "nonexistent" in result

    def test_does_not_list_other_teams_skills(self):
        other_team = Team.objects.create(organization=self.organization, name="Other team")
        other_team_skill = self._create_skill("private-skill", "Other team's skill.")
        other_team_skill.team = other_team
        other_team_skill.save()

        tool = ListLLMSkillsTool(team=self.team, user=self.user)
        result, _ = _run(tool)

        assert "private-skill" not in result


class TestGetLLMSkillTool(BaseTest):
    def _create_skill_with_file(self) -> LLMSkill:
        skill = LLMSkill.objects.create(
            team=self.team,
            name="make-fractals",
            description="Render fractals.",
            body="# make-fractals\n\nFollow these steps:",
            license="MIT",
            compatibility="Python 3.10+",
            allowed_tools=["Bash", "Write"],
            metadata={"author": "posthog"},
            created_by=self.user,
        )
        LLMSkillFile.objects.create(
            skill=skill,
            path="scripts/mandelbrot.py",
            content="print('mandelbrot')",
            content_type="text/x-python",
        )
        return skill

    def test_returns_full_skill_with_file_manifest(self):
        self._create_skill_with_file()
        tool = GetLLMSkillTool(team=self.team, user=self.user)

        result, artifact = _run(tool, skill_name="make-fractals")

        assert artifact is None
        assert "make-fractals" in result
        assert "Render fractals." in result
        assert "License: MIT" in result
        assert "Compatibility: Python 3.10+" in result
        assert "Allowed tools: Bash, Write" in result
        assert "scripts/mandelbrot.py (text/x-python)" in result
        assert "Follow these steps:" in result
        # Body content is loaded but the file content is NOT — manifest only.
        assert "print('mandelbrot')" not in result

    def test_unknown_skill_returns_message_not_error(self):
        tool = GetLLMSkillTool(team=self.team, user=self.user)

        result, _ = _run(tool, skill_name="missing")

        assert "not found" in result
        assert "missing" in result


class TestGetLLMSkillFileTool(BaseTest):
    def _create_skill_with_file(self) -> LLMSkill:
        skill = LLMSkill.objects.create(
            team=self.team,
            name="make-fractals",
            description="Render fractals.",
            body="body",
            created_by=self.user,
        )
        LLMSkillFile.objects.create(
            skill=skill,
            path="scripts/mandelbrot.py",
            content="print('mandelbrot')",
            content_type="text/x-python",
        )
        return skill

    def test_returns_file_content(self):
        self._create_skill_with_file()
        tool = GetLLMSkillFileTool(team=self.team, user=self.user)

        result, _ = _run(tool, skill_name="make-fractals", file_path="scripts/mandelbrot.py")

        assert "scripts/mandelbrot.py" in result
        assert "text/x-python" in result
        assert "print('mandelbrot')" in result

    def test_unknown_file_returns_message(self):
        self._create_skill_with_file()
        tool = GetLLMSkillFileTool(team=self.team, user=self.user)

        result, _ = _run(tool, skill_name="make-fractals", file_path="scripts/missing.py")

        assert "not found" in result
        assert "scripts/missing.py" in result

    def test_rejects_path_traversal(self):
        tool = GetLLMSkillFileTool(team=self.team, user=self.user)

        result, _ = _run(tool, skill_name="any", file_path="../etc/passwd")

        assert "Invalid file path" in result


class TestCreateLLMSkillTool(BaseTest):
    def test_creates_skill_with_files(self):
        tool = CreateLLMSkillTool(team=self.team, user=self.user)

        result, _ = _run(
            tool,
            name="make-fractals",
            description="Render fractals.",
            body="# make-fractals\n\nFollow these steps.",
            files=[
                {"path": "scripts/mandelbrot.py", "content": "print('m')", "content_type": "text/x-python"},
            ],
            version_description="  Written from scratch.  ",
        )

        assert "make-fractals" in result
        assert "v1" in result
        skill = LLMSkill.objects.get(team=self.team, name="make-fractals", is_latest=True)
        assert skill.description == "Render fractals."
        assert skill.version_description == "Written from scratch."
        assert skill.files.count() == 1
        first_file = skill.files.first()
        assert first_file is not None
        assert first_file.path == "scripts/mandelbrot.py"

    @parameterized.expand(
        [
            ("route_name", "community", "reserved name"),
            # A name PostHog bundles: the tool writes through create_skill, which runs no name
            # validation of its own, so the check has to sit on the tool.
            ("bundled_skill_name", "signals-scout-logs", "already ships a skill"),
        ]
    )
    def test_unusable_name_raises_fatal(self, _label, name, expected_error):
        tool = CreateLLMSkillTool(team=self.team, user=self.user)

        with self.assertRaisesRegex(MaxToolFatalError, expected_error):
            _run(tool, name=name, description="d", body="b")

        assert not LLMSkill.objects.filter(team=self.team, name=name).exists()

    def test_duplicate_name_raises_fatal(self):
        LLMSkill.objects.create(team=self.team, name="dup", description="d", body="b")

        tool = CreateLLMSkillTool(team=self.team, user=self.user)

        with self.assertRaisesRegex(MaxToolFatalError, "already exists"):
            _run(tool, name="dup", description="d2", body="b2")


class TestUpdateLLMSkillTool(BaseTest):
    def _create_skill(self) -> LLMSkill:
        return LLMSkill.objects.create(
            team=self.team,
            name="make-fractals",
            description="Render fractals.",
            body="# Step 1\nDo a thing.\n# Step 2\nDo another.",
            created_by=self.user,
        )

    def test_full_body_replacement(self):
        existing = self._create_skill()
        tool = UpdateLLMSkillTool(team=self.team, user=self.user)

        result, _ = _run(
            tool,
            skill_name="make-fractals",
            base_version=existing.version,
            body="# brand new\nbody",
        )

        assert "v2" in result
        latest = LLMSkill.objects.get(team=self.team, name="make-fractals", is_latest=True)
        assert latest.body == "# brand new\nbody"
        assert latest.version == 2

    def test_incremental_edits(self):
        existing = self._create_skill()
        tool = UpdateLLMSkillTool(team=self.team, user=self.user)

        result, _ = _run(
            tool,
            skill_name="make-fractals",
            base_version=existing.version,
            edits=[{"old": "Do a thing.", "new": "Do the better thing."}],
        )

        assert "v2" in result
        latest = LLMSkill.objects.get(team=self.team, name="make-fractals", is_latest=True)
        assert "Do the better thing." in latest.body
        assert "Do a thing." not in latest.body

    @parameterized.expand(
        [
            ("version_conflict", 5, {"body": "new body"}, "modified"),
            ("edit_not_found", 0, {"edits": [{"old": "Missing text.", "new": "x"}]}, "not found"),
        ]
    )
    def test_input_errors_are_retryable(self, _name, version_offset, update_kwargs, expected_error):
        existing = self._create_skill()
        tool = UpdateLLMSkillTool(team=self.team, user=self.user)

        with self.assertRaisesRegex(MaxToolRetryableError, expected_error):
            _run(
                tool,
                skill_name="make-fractals",
                base_version=existing.version + version_offset,
                **update_kwargs,
            )

    def test_body_and_edits_are_mutually_exclusive(self):
        existing = self._create_skill()
        tool = UpdateLLMSkillTool(team=self.team, user=self.user)

        with self.assertRaisesRegex(MaxToolFatalError, r"either `body` or `edits`"):
            _run(
                tool,
                skill_name="make-fractals",
                base_version=existing.version,
                body="full",
                edits=[{"old": "a", "new": "b"}],
            )


class TestArchiveLLMSkillTool(BaseTest):
    def test_archives_all_versions(self):
        LLMSkill.objects.create(
            team=self.team, name="make-fractals", description="d", body="b1", version=1, is_latest=False
        )
        LLMSkill.objects.create(
            team=self.team, name="make-fractals", description="d", body="b2", version=2, is_latest=True
        )
        tool = ArchiveLLMSkillTool(team=self.team, user=self.user)

        result, _ = _run(tool, skill_name="make-fractals")

        assert "Archived skill 'make-fractals'" in result
        assert "2 version(s) hidden" in result
        assert LLMSkill.objects.filter(team=self.team, name="make-fractals", deleted=False).count() == 0

    def test_unknown_skill_raises_fatal(self):
        tool = ArchiveLLMSkillTool(team=self.team, user=self.user)

        with self.assertRaisesRegex(MaxToolFatalError, "missing"):
            _run(tool, skill_name="missing")


class TestSkillToolsObjectAccess(BaseTest):
    def setUp(self):
        super().setUp()
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
            {"key": AvailableFeature.ROLE_BASED_ACCESS, "name": AvailableFeature.ROLE_BASED_ACCESS},
        ]
        self.organization.save()
        self.member = User.objects.create_and_join(self.organization, "member@posthog.com", None)
        self.restricted = LLMSkill.objects.create(
            team=self.team, name="restricted-skill", description="d", body="restricted body", created_by=self.user
        )
        LLMSkillFile.objects.create(skill=self.restricted, path="notes.md", content="restricted file")
        AccessControl.objects.create(
            team=self.team,
            resource="llm_skill",
            resource_id=str(self.restricted.id),
            access_level="none",
            organization_member=OrganizationMembership.objects.get(user=self.member, organization=self.organization),
        )

    def test_list_leaves_out_a_denied_skill(self):
        LLMSkill.objects.create(team=self.team, name="open-skill", description="d", body="b", created_by=self.user)

        result, _ = _run(ListLLMSkillsTool(team=self.team, user=self.member))

        assert "open-skill" in result
        assert "restricted-skill" not in result

    @parameterized.expand(
        [
            ("get", GetLLMSkillTool, {}, None),
            ("get_file", GetLLMSkillFileTool, {"file_path": "notes.md"}, None),
            ("update", UpdateLLMSkillTool, {"base_version": 1, "body": "overwritten"}, MaxToolFatalError),
            ("archive", ArchiveLLMSkillTool, {}, MaxToolFatalError),
        ]
    )
    def test_denied_skill_is_neither_read_nor_changed(self, _name, tool_class, kwargs, raised):
        tool = tool_class(team=self.team, user=self.member)
        if raised is None:
            result, _ = _run(tool, skill_name="restricted-skill", **kwargs)
        else:
            with self.assertRaises(raised) as caught:
                _run(tool, skill_name="restricted-skill", **kwargs)
            result = str(caught.exception)

        # A denied skill answers exactly like a missing one, so its existence is not confirmed.
        assert "was not found" in result
        assert "restricted" not in result.replace("restricted-skill", "")
        live = LLMSkill.objects.get(team=self.team, name="restricted-skill", deleted=False)
        assert (live.id, live.body) == (self.restricted.id, "restricted body")

    def test_denied_skill_stays_denied_after_a_new_version_is_published(self):
        publish_skill_version(self.team, user=self.user, skill_name="restricted-skill", body="v2 body", base_version=1)

        listed, _ = _run(ListLLMSkillsTool(team=self.team, user=self.member))
        assert "restricted-skill" not in listed
        result, _ = _run(GetLLMSkillTool(team=self.team, user=self.member), skill_name="restricted-skill")
        assert "was not found" in result

    @parameterized.expand(
        [
            ("get", GetLLMSkillTool, {}),
            ("get_file", GetLLMSkillFileTool, {"file_path": "notes.md"}),
        ]
    )
    def test_denied_skill_older_version_is_not_read(self, _name, tool_class, kwargs):
        LLMSkill.objects.filter(pk=self.restricted.pk).update(version=2)
        older = LLMSkill.objects.create(
            team=self.team,
            name="restricted-skill",
            description="d",
            body="older body",
            version=1,
            is_latest=False,
            created_by=self.user,
        )
        LLMSkillFile.objects.create(skill=older, path="notes.md", content="older file")

        result, _ = _run(
            tool_class(team=self.team, user=self.member), skill_name="restricted-skill", version=1, **kwargs
        )
        assert "was not found" in result
        assert "older" not in result


class TestSkillToolDescriptionCap(TestCase):
    def _create(self, description: str) -> CreateSkillArgs:
        return CreateSkillArgs(name="my-skill", description=description, body="# Body")

    def _update(self, description: str) -> UpdateSkillArgs:
        return UpdateSkillArgs(skill_name="my-skill", base_version=1, description=description)

    @parameterized.expand(["_create", "_update"])
    def test_description_capped_at_spec_limit(self, builder_name: str) -> None:
        # These tools call create_skill / publish_skill_version directly, so the args schema is the only
        # guard against persisting a description that export and community publish later reject.
        build = getattr(self, builder_name)
        with self.assertRaises(ValidationError):
            build("x" * (SPEC_DESCRIPTION_MAX_LENGTH + 1))
        build("x" * SPEC_DESCRIPTION_MAX_LENGTH)

    def test_create_version_description_capped_at_column_limit(self) -> None:
        # create_skill writes the note straight to a 400-char column, so an over-long note must
        # fail here rather than as a database error mid-tool-call.
        with self.assertRaises(ValidationError):
            CreateSkillArgs(name="my-skill", description="d", body="# Body", version_description="x" * 401)
        CreateSkillArgs(name="my-skill", description="d", body="# Body", version_description="x" * 400)
