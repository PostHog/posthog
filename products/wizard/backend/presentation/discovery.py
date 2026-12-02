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
    WIZARD_APP_DISCOVERY_MAX_APPS,
    WIZARD_APP_DISCOVERY_MAX_BYTES,
    WIZARD_APP_PATH_MAX_LENGTH,
    WIZARD_REASON_MAX_LENGTH,
    WIZARD_REASON_PATTERN,
)
from products.wizard.backend.facade.contracts import (
    WizardAppDiscovery,
    WizardAppDiscoverySelection,
    WizardAppOption,
    WizardAppTraitSourceAnswer,
    WizardDiscoveredApp,
)
from products.wizard.backend.facade.enums import WizardAppPickedBy, WizardAppTraitSource, WizardRepoType

MAX_TRAITS_PER_APP = 64
MAX_TRAIT_NAME_LENGTH = 64
MAX_SOURCE_ANSWERS_PER_TRAIT = 8
# Far above any real count: the wizard's file walk stops at 4,000 files. A JSON number past 64 bits reads back as a float.
MAX_APP_COUNT = 100_000
PROGRAM_ID_PATTERN = r"^[a-z0-9]+(?:-[a-z0-9]+)*$"


@extend_schema_field(OpenApiTypes.ANY)
class WizardAppTraitValueField(serializers.JSONField):
    """Any JSON value. The setup agent owns the trait names and the type of each trait."""


class WizardAppOptionSerializer(serializers.Serializer):
    path = serializers.CharField(
        max_length=WIZARD_APP_PATH_MAX_LENGTH,
        help_text="Path of the app, a directory that could be an app, from the repository root. `.` is that root.",
    )
    framework = serializers.CharField(
        max_length=64,
        required=False,
        allow_null=True,
        default=None,
        help_text="The framework the setup agent detected in the app, such as `nextjs`. Null when it found none.",
    )
    framework_name = serializers.CharField(
        max_length=128,
        required=False,
        allow_null=True,
        default=None,
        help_text="Display name of the framework, such as `Next.js`.",
    )
    eligible = serializers.BooleanField(help_text="Whether the program can run in this app.")
    exclusion_reason = serializers.RegexField(
        rf"^{WIZARD_REASON_PATTERN}$",
        max_length=WIZARD_REASON_MAX_LENGTH,
        required=False,
        allow_null=True,
        default=None,
        help_text=(
            "Why the program cannot run in this app, such as `has-posthog` or `library`. Null for an eligible app."
        ),
    )
    is_main_app = serializers.BooleanField(help_text="Whether a source named this app the repository's main app.")


def app_options_to_contract(options: list[Mapping[str, object]]) -> tuple[WizardAppOption, ...]:
    return tuple(
        WizardAppOption(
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
    if len(body) > WIZARD_APP_DISCOVERY_MAX_BYTES:
        raise serializers.ValidationError(
            {api_settings.NON_FIELD_ERRORS_KEY: [f"Send at most {WIZARD_APP_DISCOVERY_MAX_BYTES // 1024} KB of data."]}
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


class WizardAppTraitSourceAnswerSerializer(serializers.Serializer):
    source = serializers.ChoiceField(  # type: ignore[assignment]  # field named `source` shadows DRF Field.source
        choices=WizardAppTraitSource.choices,
        help_text="The trait source: static rules, the Decisions model, an agent, or a person.",
    )
    value = WizardAppTraitValueField(allow_null=True, help_text="The value this source gave the trait.")
    confidence = serializers.FloatField(
        min_value=0,
        max_value=1,
        required=False,
        allow_null=True,
        default=None,
        help_text="How sure a model source is of its answer, from 0 to 1. Null for the other sources.",
    )


class WizardDiscoveredAppSerializer(serializers.Serializer):
    path = serializers.CharField(
        max_length=WIZARD_APP_PATH_MAX_LENGTH,
        help_text="Path of the app, a directory that could be an app, from the repository root. `.` is that root.",
    )
    traits = serializers.DictField(
        child=WizardAppTraitValueField(allow_null=True),
        help_text="The settled value of each trait, an attribute of the app such as `framework`, keyed by trait name.",
    )
    sources = serializers.DictField(
        child=serializers.ListField(
            child=WizardAppTraitSourceAnswerSerializer(), max_length=MAX_SOURCE_ANSWERS_PER_TRAIT
        ),
        help_text="The value each trait source gave, keyed by trait name.",
    )
    unsettled = serializers.ListField(
        child=serializers.CharField(max_length=MAX_TRAIT_NAME_LENGTH),
        max_length=MAX_TRAITS_PER_APP,
        help_text="Names of the traits whose sources disagree.",
    )

    def validate_traits(self, value: dict[str, object]) -> dict[str, object]:
        _validate_trait_names(value)
        return value

    def validate_sources(self, value: dict[str, object]) -> dict[str, object]:
        _validate_trait_names(value)
        return value


def _validate_trait_names(traits: Mapping[str, object]) -> None:
    if len(traits) > MAX_TRAITS_PER_APP:
        raise serializers.ValidationError(f"Send at most {MAX_TRAITS_PER_APP} traits for an app.")
    if any(len(name) > MAX_TRAIT_NAME_LENGTH for name in traits):
        raise serializers.ValidationError(f"Use trait names of at most {MAX_TRAIT_NAME_LENGTH} characters.")


class WizardAppDiscoverySelectionSerializer(serializers.Serializer):
    program_id = serializers.RegexField(
        PROGRAM_ID_PATTERN,
        max_length=50,
        help_text="The program whose app selection this is, such as `posthog-integration`.",
    )
    apps = serializers.ListField(
        child=WizardAppOptionSerializer(),
        max_length=WIZARD_APP_DISCOVERY_MAX_APPS,
        help_text="The options: each app as this program sees it, eligible or not.",
    )
    default_app = serializers.CharField(
        max_length=WIZARD_APP_PATH_MAX_LENGTH,
        help_text="Path of the app the run takes when nobody picks another.",
    )
    selected_app = serializers.CharField(
        max_length=WIZARD_APP_PATH_MAX_LENGTH,
        help_text="Path of the app the run works in.",
    )
    picked_by = serializers.ChoiceField(
        choices=WizardAppPickedBy.choices,
        help_text=(
            "Who picked the app: `person` in the terminal, `caller` with a flag, or `default` when nobody picked."
        ),
    )


class WizardAppDiscoverySerializer(serializers.Serializer):
    repo_type = serializers.ChoiceField(
        choices=WizardRepoType.choices,
        help_text="Whether the repository holds several apps or one.",
    )
    workspace_tool = serializers.CharField(
        max_length=64,
        required=False,
        allow_null=True,
        default=None,
        help_text="The workspace tool of a monorepo, such as `turbo` or `pnpm`. Null when there is none.",
    )
    complete = serializers.BooleanField(
        help_text="False when the setup agent could not look at the whole repository, so apps can be missing."
    )
    app_count = serializers.IntegerField(
        min_value=0,
        max_value=MAX_APP_COUNT,
        help_text="How many apps the setup agent found. This can be more than the number of apps listed.",
    )
    apps = serializers.ListField(
        child=WizardDiscoveredAppSerializer(),
        max_length=WIZARD_APP_DISCOVERY_MAX_APPS,
        help_text="The apps the setup agent found, with their traits.",
    )
    selection = WizardAppDiscoverySelectionSerializer(
        required=False,
        allow_null=True,
        default=None,
        help_text="The selection: the options, the default and the app picked. Null for a program that picks no app.",
    )

    def to_internal_value(self, data: object) -> dict[str, object]:
        check_body_before_validation(data)
        return super().to_internal_value(data)


def discovery_to_contract(data: Mapping[str, object]) -> WizardAppDiscovery:
    selection = cast(Mapping[str, object] | None, data["selection"])
    return WizardAppDiscovery(
        repo_type=WizardRepoType(cast(str, data["repo_type"])),
        workspace_tool=cast(str | None, data["workspace_tool"]),
        complete=cast(bool, data["complete"]),
        app_count=cast(int, data["app_count"]),
        apps=tuple(_app_to_contract(app) for app in cast(list[Mapping[str, object]], data["apps"])),
        selection=_selection_to_contract(selection) if selection is not None else None,
    )


def _app_to_contract(app: Mapping[str, object]) -> WizardDiscoveredApp:
    sources = cast(Mapping[str, list[Mapping[str, object]]], app["sources"])
    return WizardDiscoveredApp(
        path=cast(str, app["path"]),
        traits=dict(cast(Mapping[str, JsonValue], app["traits"])),
        sources={
            trait: tuple(
                WizardAppTraitSourceAnswer(
                    source=WizardAppTraitSource(cast(str, answer["source"])),
                    value=cast(JsonValue, answer["value"]),
                    confidence=cast(float | None, answer["confidence"]),
                )
                for answer in answers
            )
            for trait, answers in sources.items()
        },
        unsettled=tuple(cast(list[str], app["unsettled"])),
    )


def _selection_to_contract(selection: Mapping[str, object]) -> WizardAppDiscoverySelection:
    return WizardAppDiscoverySelection(
        program_id=cast(str, selection["program_id"]),
        apps=app_options_to_contract(cast(list[Mapping[str, object]], selection["apps"])),
        default_app=cast(str, selection["default_app"]),
        selected_app=cast(str, selection["selected_app"]),
        picked_by=WizardAppPickedBy(cast(str, selection["picked_by"])),
    )
