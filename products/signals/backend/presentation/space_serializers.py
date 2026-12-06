from __future__ import annotations

from collections.abc import Hashable
from typing import TYPE_CHECKING, Any, TypeVar

from django.db import models

from rest_framework import serializers

from posthog.api.shared import UserBasicSerializer

from products.signals.backend.facade.spaces import (
    MAX_CONTEXT_BYTES,
    MAX_GOAL_TEXT_LENGTH,
    MAX_GOALS_PER_SPACE,
    MAX_REPORTS_PER_REQUEST,
    MAX_SETUP_GOALS,
    MAX_SETUP_NEW_SCOUTS,
    MAX_SETUP_REPORTS,
    MAX_SPACE_DESCRIPTION_LENGTH,
    MAX_SPEC_EVIDENCE,
    MAX_SPEC_TITLE_LENGTH,
    REPORT_STATUS_CHOICES,
    SPEC_STATE_CHOICES,
    FirstSpaceSetup,
    GoalDraft,
    ScoutDraft,
    SpecChanges,
    validate_space_name,
)

if TYPE_CHECKING:
    from uuid import UUID

_T = TypeVar("_T", bound=Hashable)

MAX_SPACE_NAME_LENGTH = 100
MAX_SCOUTS_PER_REQUEST = 50


class SpaceMemoryKind(models.TextChoices):
    LEARNED = "learned", "Learned"
    OTHER = "other", "Other"


class SpaceSpecProposerKind(models.TextChoices):
    PERSON = "person", "Person"
    SCOUT = "scout", "Scout"


class SpaceSetupStatus(models.TextChoices):
    NONE = "none", "None"
    RUNNING = "running", "Running"
    DONE = "done", "Done"
    FAILED = "failed", "Failed"


def _validate_markdown_size(value: str) -> str:
    if len(value.encode("utf-8")) > MAX_CONTEXT_BYTES:
        raise serializers.ValidationError(f"The markdown is larger than {MAX_CONTEXT_BYTES} bytes.")
    return value


def _unique(values: list[_T]) -> list[_T]:
    return list(dict.fromkeys(values))


# ── Spaces ──────────────────────────────────────────────────────────────────────


class SpaceGoalInsightSerializer(serializers.Serializer):
    short_id = serializers.CharField(read_only=True, help_text="Short ID of the saved insight.")
    name = serializers.CharField(read_only=True, help_text="Name of the insight.")
    url = serializers.CharField(read_only=True, help_text="Link to the insight in PostHog.")


class SpaceGoalSerializer(serializers.Serializer):
    id = serializers.UUIDField(read_only=True, help_text="Identifier of the goal.")
    text = serializers.CharField(read_only=True, help_text="What the space is trying to achieve.")
    position = serializers.IntegerField(read_only=True, help_text="Place in the space's list of goals, from 0.")
    insight = SpaceGoalInsightSerializer(
        read_only=True,
        allow_null=True,
        help_text="The saved insight that shows the goal. Null when the goal has none, or when you cannot view it.",
    )


class SpaceCountsSerializer(serializers.Serializer):
    open_reports = serializers.IntegerField(
        read_only=True, help_text="Reports in the space that are not resolved, closed, failed or dismissed."
    )
    scouts = serializers.IntegerField(read_only=True, help_text="Scouts that run in the space.")
    open_specs = serializers.IntegerField(
        read_only=True, help_text="Specs in the space that are proposed, draft, ready or building."
    )


class SpaceSerializer(serializers.Serializer):
    id = serializers.UUIDField(read_only=True, help_text="Identifier of the space.")
    name = serializers.CharField(read_only=True, help_text="Name of the space, which is the name of its collection.")
    description = serializers.CharField(
        read_only=True, help_text="What Self-driving handles in the space. Scouts that run in the space read it."
    )
    collection_id = serializers.UUIDField(
        read_only=True, help_text="Identifier of the collection, a top-level folder of the file system."
    )
    collection_path = serializers.CharField(read_only=True, help_text="File system path of the collection.")
    context_notebook_short_id = serializers.CharField(
        read_only=True,
        allow_null=True,
        help_text="Short ID of the notebook that holds the space's context document. Null when it was deleted.",
    )
    goals = SpaceGoalSerializer(many=True, read_only=True, help_text="The space's goals, in order.")
    counts = SpaceCountsSerializer(read_only=True, help_text="How much the space holds.")
    created_by = UserBasicSerializer(read_only=True, allow_null=True, help_text="Who created the space.")
    created_at = serializers.DateTimeField(read_only=True, help_text="When the space was created.")
    updated_at = serializers.DateTimeField(read_only=True, help_text="When the space's name or description changed.")


class SpaceCreateSerializer(serializers.Serializer):
    name = serializers.CharField(
        required=False,
        max_length=MAX_SPACE_NAME_LENGTH,
        help_text=(
            "Name of the space. Creates a new collection with this name. Give either `name` or `collection_id`."
        ),
    )
    collection_id = serializers.UUIDField(
        required=False,
        help_text="An existing collection to make into a space. It must be a top-level folder with no space yet.",
    )
    description = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=MAX_SPACE_DESCRIPTION_LENGTH,
        help_text="What Self-driving should handle in the space.",
    )

    def validate_name(self, value: str) -> str:
        return validate_space_name(value)

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if ("name" in attrs) == ("collection_id" in attrs):
            raise serializers.ValidationError("Give a name for a new collection, or the ID of an existing one.")
        return attrs


class SpaceUpdateSerializer(serializers.Serializer):
    name = serializers.CharField(
        required=False,
        max_length=MAX_SPACE_NAME_LENGTH,
        help_text="New name of the space. Renames the collection and moves every file in it.",
    )
    description = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=MAX_SPACE_DESCRIPTION_LENGTH,
        help_text="What Self-driving should handle in the space.",
    )

    def validate_name(self, value: str) -> str:
        return validate_space_name(value)


# ── Goals ───────────────────────────────────────────────────────────────────────


class SpaceGoalCreateSerializer(serializers.Serializer):
    text = serializers.CharField(
        max_length=MAX_GOAL_TEXT_LENGTH, help_text="What the space is trying to achieve, in a sentence."
    )
    insight_short_id = serializers.CharField(
        required=False,
        allow_null=True,
        max_length=12,
        help_text="Short ID of a saved insight that shows the goal.",
    )
    position = serializers.IntegerField(
        required=False,
        min_value=0,
        help_text="Place in the list, from 0. The goals after it move down. Omit to add the goal at the end.",
    )


class SpaceGoalUpdateSerializer(serializers.Serializer):
    text = serializers.CharField(required=False, max_length=MAX_GOAL_TEXT_LENGTH, help_text="New text of the goal.")
    insight_short_id = serializers.CharField(
        required=False,
        allow_null=True,
        max_length=12,
        help_text="Short ID of a saved insight that shows the goal. Send null to remove the insight.",
    )
    position = serializers.IntegerField(
        required=False, min_value=0, help_text="New place in the list, from 0. The other goals move to make room."
    )


# ── Reports and scouts ──────────────────────────────────────────────────────────


class SpaceReportsAddSerializer(serializers.Serializer):
    report_ids = serializers.ListField(
        child=serializers.UUIDField(),
        min_length=1,
        max_length=MAX_REPORTS_PER_REQUEST,
        help_text="Reports to put in the space. A report that is already in the space stays as it is.",
    )

    def validate_report_ids(self, value: list[UUID]) -> list[UUID]:
        return _unique(value)


class SpaceScoutsAddSerializer(serializers.Serializer):
    scout_ids = serializers.ListField(
        child=serializers.UUIDField(),
        min_length=1,
        max_length=MAX_SCOUTS_PER_REQUEST,
        help_text="Scouts to put in the space. A scout runs in one space, so a scout in another space moves here.",
    )

    def validate_scout_ids(self, value: list[UUID]) -> list[UUID]:
        return _unique(value)


# ── Context and memory ──────────────────────────────────────────────────────────


class SpaceContextSerializer(serializers.Serializer):
    notebook_short_id = serializers.CharField(
        read_only=True, help_text="Short ID of the notebook that holds the context document."
    )
    markdown = serializers.CharField(read_only=True, help_text="The whole context document, as markdown.")
    version = serializers.IntegerField(
        read_only=True, help_text="Version of the document. Send it as `base_version` when you write."
    )
    updated_at = serializers.DateTimeField(read_only=True, help_text="When the document last changed.")
    updated_by = UserBasicSerializer(
        read_only=True, allow_null=True, help_text="Who last changed the document. Null when a scout did."
    )


class SpaceContextUpdateSerializer(serializers.Serializer):
    markdown = serializers.CharField(
        allow_blank=True,
        trim_whitespace=False,
        help_text=f"The whole new document, as markdown. At most {MAX_CONTEXT_BYTES} bytes.",
    )
    base_version = serializers.IntegerField(
        min_value=0, help_text="The `version` you read. The write is refused when the document changed after it."
    )

    def validate_markdown(self, value: str) -> str:
        return _validate_markdown_size(value)


class SpaceMemoryEntrySerializer(serializers.Serializer):
    key = serializers.CharField(read_only=True, help_text="Key of the scratchpad entry.")
    content = serializers.CharField(read_only=True, help_text="What the scout wrote.")
    kind = serializers.ChoiceField(
        choices=SpaceMemoryKind.choices,
        read_only=True,
        help_text="`learned` for an entry whose key starts with `learned:`. `other` for every other entry.",
    )
    scout_name = serializers.CharField(
        read_only=True, allow_null=True, help_text="Skill name of the scout whose run wrote the entry."
    )
    updated_at = serializers.DateTimeField(read_only=True, help_text="When the entry last changed.")


# ── Specs ───────────────────────────────────────────────────────────────────────


class SpaceSpecProposerSerializer(serializers.Serializer):
    kind = serializers.ChoiceField(
        choices=SpaceSpecProposerKind.choices, read_only=True, help_text="Whether a person or a scout wrote the spec."
    )
    name = serializers.CharField(read_only=True, help_text="The person's name, or the scout's skill name.")


class SpaceSpecEvidenceSerializer(serializers.Serializer):
    report_id = serializers.UUIDField(read_only=True, help_text="Identifier of the cited report.")
    title = serializers.CharField(read_only=True, allow_null=True, help_text="Title of the cited report.")
    status = serializers.ChoiceField(
        choices=REPORT_STATUS_CHOICES, read_only=True, help_text="Status of the cited report."
    )


class SpaceSpecSerializer(serializers.Serializer):
    id = serializers.UUIDField(read_only=True, help_text="Identifier of the spec.")
    title = serializers.CharField(read_only=True, help_text="Title of the spec.")
    state = serializers.ChoiceField(
        choices=SPEC_STATE_CHOICES,
        read_only=True,
        help_text=(
            "`proposed` when a scout wrote it and no person accepted it yet. `draft` while a person works on it. "
            "`ready` when an agent can build it. Then `building` and `done`. `dismissed` when a person turned it down."
        ),
    )
    owner = UserBasicSerializer(read_only=True, allow_null=True, help_text="The person who owns the spec.")
    proposed_by = SpaceSpecProposerSerializer(read_only=True, help_text="Who wrote the spec.")
    evidence = SpaceSpecEvidenceSerializer(
        many=True, read_only=True, help_text="The reports that the spec cites as evidence."
    )
    evidence_count = serializers.IntegerField(read_only=True, help_text="Number of reports the spec cites.")
    notebook_short_id = serializers.CharField(
        read_only=True, help_text="Short ID of the notebook that holds the spec's body."
    )
    body_version = serializers.IntegerField(
        read_only=True, help_text="Version of the body. Send it as `base_version` when you write the body."
    )
    created_at = serializers.DateTimeField(read_only=True, help_text="When the spec was created.")
    updated_at = serializers.DateTimeField(read_only=True, help_text="When the spec's state or evidence changed.")


class SpaceSpecDetailSerializer(SpaceSpecSerializer):
    body_markdown = serializers.CharField(
        read_only=True,
        help_text=(
            "The body of the spec, as markdown. It cites insights, flags and other entities as markdown links "
            "to their pages in PostHog."
        ),
    )


class _SpecEvidenceField(serializers.ListField):
    def __init__(self, **kwargs: Any) -> None:
        super().__init__(child=serializers.UUIDField(), max_length=MAX_SPEC_EVIDENCE, **kwargs)

    def run_validation(self, data: Any = serializers.empty) -> Any:
        value = super().run_validation(data)
        return _unique(value) if isinstance(value, list) else value


class SpaceSpecCreateSerializer(serializers.Serializer):
    title = serializers.CharField(max_length=MAX_SPEC_TITLE_LENGTH, help_text="Title of the spec.")
    body_markdown = serializers.CharField(
        allow_blank=True,
        trim_whitespace=False,
        help_text=(
            "The body of the spec, as markdown. Cite insights, flags and other entities as markdown links to "
            f"their pages in PostHog. At most {MAX_CONTEXT_BYTES} bytes."
        ),
    )
    evidence_report_ids = _SpecEvidenceField(
        required=False, help_text="Reports that the spec cites as evidence. They need not be in the space."
    )
    owner_id = serializers.IntegerField(
        required=False, allow_null=True, help_text="ID of the organization member who owns the spec."
    )

    def validate_body_markdown(self, value: str) -> str:
        return _validate_markdown_size(value)


class SpaceSpecUpdateSerializer(serializers.Serializer):
    title = serializers.CharField(required=False, max_length=MAX_SPEC_TITLE_LENGTH, help_text="New title of the spec.")
    body_markdown = serializers.CharField(
        required=False,
        allow_blank=True,
        trim_whitespace=False,
        help_text=f"The whole new body, as markdown. Needs `base_version`. At most {MAX_CONTEXT_BYTES} bytes.",
    )
    base_version = serializers.IntegerField(
        required=False,
        min_value=0,
        help_text="The `body_version` you read. A body write is refused when the body changed after it.",
    )
    state = serializers.ChoiceField(
        required=False,
        choices=SPEC_STATE_CHOICES,
        help_text=(
            "New state. The allowed moves are `proposed` to `draft` or `dismissed`, `draft` to `ready` or "
            "`dismissed`, `ready` to `draft`, `building` or `done`, `building` to `ready` or `done`, and "
            "`dismissed` to `draft`."
        ),
    )
    evidence_report_ids = _SpecEvidenceField(
        required=False, help_text="The reports that the spec cites as evidence. Replaces the current list."
    )
    owner_id = serializers.IntegerField(
        required=False,
        allow_null=True,
        help_text="ID of the organization member who owns the spec. Send null to remove the owner.",
    )

    def validate_body_markdown(self, value: str) -> str:
        return _validate_markdown_size(value)

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if "body_markdown" in attrs and "base_version" not in attrs:
            raise serializers.ValidationError({"base_version": "Send the body version you read with a new body."})
        return attrs


class SpaceSpecListQuerySerializer(serializers.Serializer):
    state = serializers.ChoiceField(
        required=False, choices=SPEC_STATE_CHOICES, help_text="Only list the specs in this state."
    )


# ── First-space setup ───────────────────────────────────────────────────────────


class SpaceSetupStatusSerializer(serializers.Serializer):
    status = serializers.ChoiceField(
        choices=SpaceSetupStatus.choices,
        read_only=True,
        help_text=(
            "`none` when you asked for no setup. `running` while the scout works. `done` when the space exists. "
            "`failed` when the run ended without a space."
        ),
    )
    run_id = serializers.UUIDField(
        read_only=True, allow_null=True, help_text="Identifier of the scout run that does the setup."
    )
    space_id = serializers.UUIDField(
        read_only=True, allow_null=True, help_text="Identifier of the space the setup created. Set when `done`."
    )


# ── Scout endpoints ─────────────────────────────────────────────────────────────


class ScoutRunQuerySerializer(serializers.Serializer):
    run_id = serializers.UUIDField(help_text="Identifier of your scout run. The space is the one your scout runs in.")


class ScoutSpaceOpenSpecSerializer(serializers.Serializer):
    id = serializers.UUIDField(read_only=True, help_text="Identifier of the spec.")
    title = serializers.CharField(read_only=True, help_text="Title of the spec.")
    state = serializers.ChoiceField(choices=SPEC_STATE_CHOICES, read_only=True, help_text="State of the spec.")


class ScoutSpaceSerializer(serializers.Serializer):
    id = serializers.UUIDField(read_only=True, help_text="Identifier of the space.")
    name = serializers.CharField(read_only=True, help_text="Name of the space.")
    description = serializers.CharField(read_only=True, help_text="What Self-driving handles in the space.")
    goals = SpaceGoalSerializer(many=True, read_only=True, help_text="The space's goals, in order.")
    context_markdown = serializers.CharField(read_only=True, help_text="The whole context document, as markdown.")
    context_version = serializers.IntegerField(
        read_only=True, help_text="Version of the context document. Send it as `base_version` when you write."
    )
    open_specs = ScoutSpaceOpenSpecSerializer(
        many=True, read_only=True, help_text="The space's specs that are proposed, draft, ready or building."
    )


class ScoutSpaceGoalDraftSerializer(serializers.Serializer):
    text = serializers.CharField(
        max_length=MAX_GOAL_TEXT_LENGTH, help_text="What the space is trying to achieve, in a sentence."
    )
    insight_short_id = serializers.CharField(
        required=False,
        allow_null=True,
        max_length=12,
        help_text="Short ID of a saved insight that shows the goal. Give one only when you confirmed it exists.",
    )


def goal_draft(data: dict[str, Any]) -> GoalDraft:
    """The goal that a validated goal body describes."""
    return GoalDraft(text=data["text"], insight_short_id=data.get("insight_short_id") or None)


def spec_changes(data: dict[str, Any]) -> SpecChanges:
    """The changes that a validated spec update body asks for."""
    return SpecChanges(
        title=data.get("title"),
        body_markdown=data.get("body_markdown"),
        base_version=data.get("base_version"),
        state=data.get("state"),
        evidence_report_ids=data.get("evidence_report_ids"),
        owner_id=data.get("owner_id"),
        clear_owner="owner_id" in data and data["owner_id"] is None,
    )


def first_space_setup(data: dict[str, Any]) -> FirstSpaceSetup:
    """The setup that a validated first-space setup body describes."""
    return FirstSpaceSetup(
        name=data["name"],
        description=data["description"],
        goals=[goal_draft(goal) for goal in data["goals"]],
        context_markdown=data["context_markdown"],
        attach_scouts=_unique(data.get("attach_scouts", [])),
        create_scouts=[
            ScoutDraft(
                display_name=scout["display_name"], instructions=scout["instructions"], tags=scout.get("tags", [])
            )
            for scout in data.get("create_scouts", [])
        ],
        report_ids=_unique(data.get("report_ids", [])),
    )


class ScoutSpaceUpdateSerializer(serializers.Serializer):
    description = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=MAX_SPACE_DESCRIPTION_LENGTH,
        help_text="What Self-driving should handle in the space.",
    )
    goals = serializers.ListField(
        child=ScoutSpaceGoalDraftSerializer(),
        required=False,
        max_length=MAX_GOALS_PER_SPACE,
        help_text="The space's goals, in order. Replaces the whole list.",
    )


class ScoutSpaceSpecProposeSerializer(serializers.Serializer):
    title = serializers.CharField(max_length=MAX_SPEC_TITLE_LENGTH, help_text="Title of the spec.")
    body_markdown = serializers.CharField(
        allow_blank=True,
        trim_whitespace=False,
        help_text=(
            "The body of the spec, as markdown. Cite insights, flags and other entities as markdown links to "
            f"their pages in PostHog. At most {MAX_CONTEXT_BYTES} bytes."
        ),
    )
    evidence_report_ids = _SpecEvidenceField(
        required=False, help_text="The reports that point at the same missing capability or the same cause."
    )

    def validate_body_markdown(self, value: str) -> str:
        return _validate_markdown_size(value)


class ScoutSpaceSpecUpdateSerializer(serializers.Serializer):
    body_markdown = serializers.CharField(
        required=False,
        allow_blank=True,
        trim_whitespace=False,
        help_text=f"The whole new body, as markdown. Needs `base_version`. At most {MAX_CONTEXT_BYTES} bytes.",
    )
    base_version = serializers.IntegerField(
        required=False,
        min_value=0,
        help_text="The `body_version` you read. A body write is refused when the body changed after it.",
    )
    evidence_report_ids = _SpecEvidenceField(
        required=False, help_text="The reports that the spec cites as evidence. Replaces the current list."
    )

    def validate_body_markdown(self, value: str) -> str:
        return _validate_markdown_size(value)

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if "body_markdown" in attrs and "base_version" not in attrs:
            raise serializers.ValidationError({"base_version": "Send the body version you read with a new body."})
        return attrs


class ScoutSpaceScoutDraftSerializer(serializers.Serializer):
    display_name = serializers.CharField(max_length=200, help_text="Name of the new scout.")
    instructions = serializers.CharField(
        max_length=20_000, help_text="What the scout looks at and what it reports, limited to the space's area."
    )
    tags = serializers.ListField(
        child=serializers.CharField(max_length=50),
        required=False,
        max_length=10,
        help_text="Tags for the new scout.",
    )


class ScoutSpaceSetupSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=MAX_SPACE_NAME_LENGTH, help_text="Name of the space to create.")
    description = serializers.CharField(
        allow_blank=True,
        max_length=MAX_SPACE_DESCRIPTION_LENGTH,
        help_text="What Self-driving should handle in the space.",
    )
    goals = serializers.ListField(
        child=ScoutSpaceGoalDraftSerializer(),
        min_length=1,
        max_length=MAX_SETUP_GOALS,
        help_text="One to three goals for the space, in order.",
    )
    context_markdown = serializers.CharField(
        trim_whitespace=False,
        help_text=(
            "The context document, as markdown. State only what you verified. Put what you could not determine "
            "under “Open questions”."
        ),
    )
    attach_scouts = serializers.ListField(
        child=serializers.CharField(max_length=200),
        required=False,
        max_length=MAX_SCOUTS_PER_REQUEST,
        help_text="Skill names of existing scouts to put in the space.",
    )
    create_scouts = serializers.ListField(
        child=ScoutSpaceScoutDraftSerializer(),
        required=False,
        max_length=MAX_SETUP_NEW_SCOUTS,
        help_text="Up to three new scouts to create in the space.",
    )
    report_ids = serializers.ListField(
        child=serializers.UUIDField(),
        required=False,
        max_length=MAX_SETUP_REPORTS,
        help_text="Recent reports whose content clearly belongs in the space.",
    )

    def validate_name(self, value: str) -> str:
        return validate_space_name(value)

    def validate_context_markdown(self, value: str) -> str:
        return _validate_markdown_size(value)
