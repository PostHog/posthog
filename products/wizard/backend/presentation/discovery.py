import re
import json
from collections.abc import Mapping
from typing import cast

from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema_field
from pydantic import JsonValue
from rest_framework import serializers
from rest_framework.settings import api_settings

from products.wizard.backend.facade.config import (
    WIZARD_DISCOVERY_MAX_BYTES,
    WIZARD_DISCOVERY_MAX_PROJECTS,
    WIZARD_PROJECT_PATH_MAX_LENGTH,
    WIZARD_REASON_MAX_LENGTH,
    WIZARD_REASON_PATTERN,
)
from products.wizard.backend.facade.contracts import (
    WizardDiscoveredProject,
    WizardDiscoverySelection,
    WizardProjectDiscovery,
    WizardProjectOption,
    WizardTraitSourceAnswer,
)
from products.wizard.backend.facade.enums import WizardProjectPickedBy, WizardRepoType, WizardTraitSource

MAX_TRAITS_PER_PROJECT = 64
MAX_TRAIT_NAME_LENGTH = 64
MAX_SOURCE_ANSWERS_PER_TRAIT = 8
# Far above any real count: the wizard's file walk stops at 4,000 files. A JSON number past 64 bits reads back as a float.
MAX_PROJECT_COUNT = 100_000
PROGRAM_ID_PATTERN = r"^[a-z0-9]+(?:-[a-z0-9]+)*$"


@extend_schema_field(OpenApiTypes.ANY)
class WizardTraitValueField(serializers.JSONField):
    """Any JSON value. The setup agent owns the trait names and the type of each trait."""


class WizardProjectOptionSerializer(serializers.Serializer):
    path = serializers.CharField(
        max_length=WIZARD_PROJECT_PATH_MAX_LENGTH,
        help_text="Path of the project from the workspace root. `.` is that root.",
    )
    framework = serializers.CharField(
        max_length=64,
        required=False,
        allow_null=True,
        default=None,
        help_text="The framework the setup agent detected in the project, such as `nextjs`. Null when it found none.",
    )
    framework_name = serializers.CharField(
        max_length=128,
        required=False,
        allow_null=True,
        default=None,
        help_text="Display name of the framework, such as `Next.js`.",
    )
    eligible = serializers.BooleanField(help_text="Whether the program can run in this project.")
    exclusion_reason = serializers.RegexField(
        rf"^{WIZARD_REASON_PATTERN}$",
        max_length=WIZARD_REASON_MAX_LENGTH,
        required=False,
        allow_null=True,
        default=None,
        help_text=(
            "Why the program cannot run in this project, such as `has-posthog` or `library`. "
            "Null for an eligible project."
        ),
    )
    is_main_app = serializers.BooleanField(help_text="Whether a source named this project the repository's main app.")


def project_options_to_contract(options: list[Mapping[str, object]]) -> tuple[WizardProjectOption, ...]:
    return tuple(
        WizardProjectOption(
            path=cast(str, option["path"]),
            framework=cast(str | None, option["framework"]),
            framework_name=cast(str | None, option["framework_name"]),
            eligible=cast(bool, option["eligible"]),
            exclusion_reason=cast(str | None, option["exclusion_reason"]),
            is_main_app=cast(bool, option["is_main_app"]),
        )
        for option in options
    )


# A null character escaped in JSON text: `\u0000` after an even number of backslashes.
_NULL_CHARACTER = re.compile(r"(?<!\\)(?:\\\\)*\\u0000")


def check_body_before_validation(data: object) -> None:
    # Field validation costs far more for each byte than this pass, so an oversized body must stop here.
    body = json.dumps(data, default=str)
    if len(body) > WIZARD_DISCOVERY_MAX_BYTES:
        raise serializers.ValidationError(
            {api_settings.NON_FIELD_ERRORS_KEY: [f"Send at most {WIZARD_DISCOVERY_MAX_BYTES // 1024} KB of data."]}
        )
    # Postgres refuses a null character inside JSON, so the write would fail after validation passed.
    if _NULL_CHARACTER.search(body):
        raise serializers.ValidationError({api_settings.NON_FIELD_ERRORS_KEY: ["Remove the null characters."]})
    # It refuses half of a surrogate pair too, which is text that cannot be encoded.
    try:
        json.dumps(data, default=str, ensure_ascii=False).encode("utf-8")
    except UnicodeEncodeError:
        raise serializers.ValidationError(
            {api_settings.NON_FIELD_ERRORS_KEY: ["Remove the unpaired surrogate characters."]}
        )


class WizardTraitSourceAnswerSerializer(serializers.Serializer):
    source = serializers.ChoiceField(  # type: ignore[assignment]  # field named `source` shadows DRF Field.source
        choices=WizardTraitSource.choices,
        help_text="Where the answer came from: static detection, a model source, or the person.",
    )
    value = WizardTraitValueField(allow_null=True, help_text="The value this source gave the trait.")
    confidence = serializers.FloatField(
        min_value=0,
        max_value=1,
        required=False,
        allow_null=True,
        default=None,
        help_text="How sure a model source is of its answer, from 0 to 1. Null for the other sources.",
    )


class WizardDiscoveredProjectSerializer(serializers.Serializer):
    path = serializers.CharField(
        max_length=WIZARD_PROJECT_PATH_MAX_LENGTH,
        help_text="Path of the project from the workspace root. `.` is that root.",
    )
    traits = serializers.DictField(
        child=WizardTraitValueField(allow_null=True),
        help_text="The settled value of each trait, keyed by trait name, such as `framework` or `posthogInstalled`.",
    )
    sources = serializers.DictField(
        child=serializers.ListField(child=WizardTraitSourceAnswerSerializer(), max_length=MAX_SOURCE_ANSWERS_PER_TRAIT),
        help_text="The answer each source gave for a trait, keyed by trait name.",
    )
    unsettled = serializers.ListField(
        child=serializers.CharField(max_length=MAX_TRAIT_NAME_LENGTH),
        max_length=MAX_TRAITS_PER_PROJECT,
        help_text="Names of the traits whose sources disagree.",
    )

    def validate_traits(self, value: dict[str, object]) -> dict[str, object]:
        _validate_trait_names(value)
        return value

    def validate_sources(self, value: dict[str, object]) -> dict[str, object]:
        _validate_trait_names(value)
        return value


def _validate_trait_names(traits: Mapping[str, object]) -> None:
    if len(traits) > MAX_TRAITS_PER_PROJECT:
        raise serializers.ValidationError(f"Send at most {MAX_TRAITS_PER_PROJECT} traits for a project.")
    if any(len(name) > MAX_TRAIT_NAME_LENGTH for name in traits):
        raise serializers.ValidationError(f"Use trait names of at most {MAX_TRAIT_NAME_LENGTH} characters.")


class WizardDiscoverySelectionSerializer(serializers.Serializer):
    program_id = serializers.RegexField(
        PROGRAM_ID_PATTERN,
        max_length=50,
        help_text="The program whose project selection this is, such as `posthog-integration`.",
    )
    projects = serializers.ListField(
        child=WizardProjectOptionSerializer(),
        max_length=WIZARD_DISCOVERY_MAX_PROJECTS,
        help_text="The projects the program was offered, eligible or not.",
    )
    default_project = serializers.CharField(
        max_length=WIZARD_PROJECT_PATH_MAX_LENGTH,
        help_text="Path of the project the run takes when nobody picks another.",
    )
    selected_project = serializers.CharField(
        max_length=WIZARD_PROJECT_PATH_MAX_LENGTH,
        help_text="Path of the project the run works in.",
    )
    picked_by = serializers.ChoiceField(
        choices=WizardProjectPickedBy.choices,
        help_text=(
            "Who picked the project: `person` in the terminal, `caller` with a flag, or `default` when nobody picked."
        ),
    )


class WizardProjectDiscoverySerializer(serializers.Serializer):
    repo_type = serializers.ChoiceField(
        choices=WizardRepoType.choices,
        help_text="Whether the workspace holds several projects or one.",
    )
    workspace_tool = serializers.CharField(
        max_length=64,
        required=False,
        allow_null=True,
        default=None,
        help_text="The workspace tool of a monorepo, such as `turbo` or `pnpm`. Null when there is none.",
    )
    complete = serializers.BooleanField(
        help_text="False when the setup agent could not look at the whole workspace, so projects can be missing."
    )
    project_count = serializers.IntegerField(
        min_value=0,
        max_value=MAX_PROJECT_COUNT,
        help_text="How many projects the setup agent found. This can be more than the number of projects listed.",
    )
    projects = serializers.ListField(
        child=WizardDiscoveredProjectSerializer(),
        max_length=WIZARD_DISCOVERY_MAX_PROJECTS,
        help_text="The projects the setup agent found, with their traits.",
    )
    selection = WizardDiscoverySelectionSerializer(
        required=False,
        allow_null=True,
        default=None,
        help_text="The program's project selection and its result. Null for a program that picks no project.",
    )

    def to_internal_value(self, data: object) -> dict[str, object]:
        check_body_before_validation(data)
        return super().to_internal_value(data)


def discovery_to_contract(data: Mapping[str, object]) -> WizardProjectDiscovery:
    selection = cast(Mapping[str, object] | None, data["selection"])
    return WizardProjectDiscovery(
        repo_type=WizardRepoType(cast(str, data["repo_type"])),
        workspace_tool=cast(str | None, data["workspace_tool"]),
        complete=cast(bool, data["complete"]),
        project_count=cast(int, data["project_count"]),
        projects=tuple(_project_to_contract(project) for project in cast(list[Mapping[str, object]], data["projects"])),
        selection=_selection_to_contract(selection) if selection is not None else None,
    )


def _project_to_contract(project: Mapping[str, object]) -> WizardDiscoveredProject:
    sources = cast(Mapping[str, list[Mapping[str, object]]], project["sources"])
    return WizardDiscoveredProject(
        path=cast(str, project["path"]),
        traits=dict(cast(Mapping[str, JsonValue], project["traits"])),
        sources={
            trait: tuple(
                WizardTraitSourceAnswer(
                    source=WizardTraitSource(cast(str, answer["source"])),
                    value=cast(JsonValue, answer["value"]),
                    confidence=cast(float | None, answer["confidence"]),
                )
                for answer in answers
            )
            for trait, answers in sources.items()
        },
        unsettled=tuple(cast(list[str], project["unsettled"])),
    )


def _selection_to_contract(selection: Mapping[str, object]) -> WizardDiscoverySelection:
    return WizardDiscoverySelection(
        program_id=cast(str, selection["program_id"]),
        projects=project_options_to_contract(cast(list[Mapping[str, object]], selection["projects"])),
        default_project=cast(str, selection["default_project"]),
        selected_project=cast(str, selection["selected_project"]),
        picked_by=WizardProjectPickedBy(cast(str, selection["picked_by"])),
    )
