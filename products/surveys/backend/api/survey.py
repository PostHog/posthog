import re
import builtins
import itertools
from collections import Counter, defaultdict
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any, Optional, cast
from urllib.parse import urlparse
from uuid import UUID

from django.conf import settings
from django.core.cache import cache
from django.db import models, router, transaction
from django.db.models import QuerySet
from django.http import HttpRequest, HttpResponse, HttpResponseRedirect
from django.http.request import split_domain_port
from django.shortcuts import render
from django.utils.text import slugify
from django.views.decorators.csrf import csrf_exempt

import nh3
import structlog
import django_filters
import posthoganalytics
from axes.decorators import axes_dispatch
from django_filters.rest_framework import DjangoFilterBackend, FilterSet
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import (
    OpenApiParameter,
    OpenApiResponse,
    PolymorphicProxySerializer,
    extend_schema,
    extend_schema_field,
    extend_schema_view,
    inline_serializer,
)
from nanoid import generate
from opentelemetry import trace
from posthoganalytics import capture_exception
from rest_framework import exceptions, request, serializers, status, viewsets
from rest_framework.request import Request
from rest_framework.response import Response

from posthog.schema import ProductKey

from posthog.api.documentation import FeatureFlagFiltersSchemaSerializer
from posthog.api.mixins import ValidatedRequest, validated_request
from posthog.api.pagination import PageLinksSerializer, offset_page_links
from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.api.shared import SearchMatchTypeSerializerMixin, UserBasicSerializer
from posthog.api.utils import action
from posthog.clickhouse.query_tagging import Feature, tag_queries
from posthog.cloud_utils import is_cloud
from posthog.constants import DEFAULT_SURVEY_APPEARANCE, SURVEY_TARGETING_FLAG_PREFIX, AvailableFeature
from posthog.dataclasses import frozen
from posthog.event_usage import report_user_action
from posthog.helpers.impersonation import is_impersonated
from posthog.helpers.trigram_search import (
    DESCRIPTION_FIELD,
    MAX_SEARCH_LENGTH,
    NAME_FIELD,
    apply_trigram_search,
    drop_similar_when_exact_exists,
)
from posthog.ip_restrictions import ip_restrictions_exempt
from posthog.models.activity_logging.activity_log import Change, Detail, changes_between, load_activity, log_activity
from posthog.models.activity_logging.activity_page import (
    ActivityLogPaginatedResponseSerializer,
    ActivityQueryParamsSerializer,
    activity_page_response,
    parse_activity_page_params,
)
from posthog.models.proxy_record import ProxyRecord
from posthog.models.team.team import Team
from posthog.models.user import User
from posthog.models.utils import UUIDT
from posthog.permissions import get_authenticator_scoped_team_ids
from posthog.utils_cors import cors_response

from products.access_control.backend.facade.user_access_control import UserAccessControl
from products.access_control.backend.presentation.access_control import (
    AccessControlViewSetMixin,
    UserAccessControlSerializerMixin,
)
from products.actions.backend.facade.api import existing_action_ids, get_action_details, get_actions
from products.actions.backend.presentation.views.action import ActionSerializer, ActionStepJSONSerializer
from products.approvals.backend.exceptions import ApprovalRequired
from products.approvals.backend.presentation.mixins import ApprovalHandlingMixin
from products.approvals.backend.transactions import gated_atomic
from products.feature_flags.backend.api.feature_flag import (
    BEHAVIOURAL_COHORT_FOUND_ERROR_CODE,
    REALTIME_COHORT_NOT_READY_ERROR_CODE,
    MinimalFeatureFlagSerializer,
    assert_feature_flag_write_scope,
)
from products.feature_flags.backend.facade.api import (
    create_flag,
    flag_disable_requires_approval,
    flag_enable_requires_approval,
    lock_and_check_flag_activation,
    lock_flags_with_dependencies,
    update_flag,
    user_can_edit_flag,
)
from products.feature_flags.backend.facade.config import ConfigFormatError
from products.feature_flags.backend.models.feature_flag import FeatureFlag
from products.feature_flags.backend.ownership import FLAG_OWNER_SURVEY, assert_flag_available_for
from products.product_analytics.backend.facade.models import Insight
from products.surveys.backend.api.site_snapshot_serializers import (
    SiteSnapshotQuerySerializer,
    SiteSnapshotSerializer,
    url_target_of_query,
)
from products.surveys.backend.internal_targeting import (
    WAIT_PERIOD_DAYS_CONDITION,
    build_internal_targeting_groups,
    is_valid_wait_period,
)
from products.surveys.backend.llm import gemini_configured
from products.surveys.backend.models import (
    ITERATION_SCHEDULE_FIELDS,
    MAX_ITERATION_COUNT,
    MAX_ITERATION_FREQUENCY_DAYS,
    Survey,
    SurveyMatchType,
    SurveyResponseArchive,
    ensure_question_ids,
)
from products.surveys.backend.responses import (
    StatsWindow,
    SurveyRates,
    SurveyStats,
    build_choice_translation_map,
    calculate_rates,
    fetch_per_question_stats,
    fetch_response_rows,
    get_survey_responses_count,
    get_survey_stats,
    process_survey_results,
    validate_and_parse_dates,
)
from products.surveys.backend.site_snapshot import SnapshotDevice, get_site_snapshot
from products.surveys.backend.summarization import fetch_responses, format_as_markdown, summarize_responses
from products.surveys.backend.translation import generate_survey_translation
from products.surveys.backend.util import get_archived_response_uuids

from ee.surveys.summaries.headline_summary import generate_survey_headline

# Constants for better maintainability
logger = structlog.get_logger(__name__)
tracer = trace.get_tracer(__name__)
CACHE_TIMEOUT_SECONDS = 300
DISPLAY_LANGUAGE_QUERY_PARAM = "display_language"
DISPLAY_LANGUAGE_RE = re.compile(r"^[A-Za-z]{2,3}(-[A-Za-z0-9]{2,8}){0,3}$")

ALLOWED_LINK_URL_SCHEMES = ["https", "mailto"]
EMAIL_REGEX = r"^mailto:[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$"

# Translation language codes must be BCP-47-ish (lang[-subtag...]). This is the same shape
# the JS SDK matches against navigator.language. Aliases like "english" or sentinel values
# like "default" are rejected because they never match a real browser locale.
BCP47_LANGUAGE_CODE_RE = re.compile(r"^[a-z]{2,3}(-[a-z0-9]{2,8}){0,3}$")
DEFAULT_BASE_LANGUAGE = "en"
# Sentinel keys we explicitly reject — these used to appear in customer data and never
# resolved to anything in the SDK. Block them at the API so they don't keep accumulating.
REJECTED_TRANSLATION_KEYS = frozenset({"default", "original", "base"})
SURVEY_APPEARANCE_HTML_FIELDS = (
    "thankYouMessageHeader",
    "thankYouMessageDescription",
    "thankYouMessageCloseButtonText",
    "introScreenHeader",
    "introScreenDescription",
    "introScreenButtonText",
    "submitButtonText",
    "backButtonText",
    "skipButtonText",
)
SURVEY_QUESTION_HTML_FIELDS = (
    "question",
    "description",
    "buttonText",
    "lowerBoundLabel",
    "upperBoundLabel",
)
SURVEY_TRANSLATION_HTML_FIELDS = (
    "name",
    "description",
    *SURVEY_APPEARANCE_HTML_FIELDS,
    *SURVEY_QUESTION_HTML_FIELDS,
)


def _normalize_language_code(raw: str) -> str:
    """Lowercase + underscore-to-hyphen. Matches what the SDK does before lookup."""
    return raw.strip().lower().replace("_", "-")


def sanitize_survey_appearance(appearance: dict[str, Any]) -> dict[str, Any]:
    sanitized_appearance = dict(appearance)
    for field in SURVEY_APPEARANCE_HTML_FIELDS:
        field_value = sanitized_appearance.get(field)
        if isinstance(field_value, str) and nh3.is_html(field_value):
            sanitized_appearance[field] = nh3_clean_with_allow_list(field_value)
    return sanitized_appearance


def _sanitize_survey_html(value: str) -> str:
    return nh3_clean_with_allow_list(value) if nh3.is_html(value) else value


def _sanitize_survey_link(link: str) -> str | None:
    parsed_url = urlparse(link)
    if parsed_url.scheme == "https" and parsed_url.netloc:
        return _sanitize_survey_html(link)
    if parsed_url.scheme == "mailto" and re.match(EMAIL_REGEX, link):
        return _sanitize_survey_html(link)
    return None


def sanitize_survey_translations(translations: dict[str, Any]) -> dict[str, Any]:
    sanitized_translations = dict(translations)
    for language, translation in translations.items():
        if not isinstance(translation, dict):
            continue
        sanitized_translation = dict(translation)
        for field in SURVEY_TRANSLATION_HTML_FIELDS:
            value = sanitized_translation.get(field)
            if isinstance(value, str):
                sanitized_translation[field] = _sanitize_survey_html(value)
        choices = sanitized_translation.get("choices")
        if isinstance(choices, list):
            sanitized_translation["choices"] = [
                _sanitize_survey_html(choice) if isinstance(choice, str) else choice for choice in choices
            ]
        if "link" in sanitized_translation:
            link = sanitized_translation["link"]
            sanitized_link = _sanitize_survey_link(link) if isinstance(link, str) else None
            if sanitized_link is None:
                sanitized_translation.pop("link")
            else:
                sanitized_translation["link"] = sanitized_link
        sanitized_translations[language] = sanitized_translation
    return sanitized_translations


def sanitize_survey_question(question: dict[str, Any]) -> dict[str, Any]:
    sanitized_question = dict(question)
    for field in SURVEY_QUESTION_HTML_FIELDS:
        value = sanitized_question.get(field)
        if isinstance(value, str):
            sanitized_question[field] = _sanitize_survey_html(value)
    choices = sanitized_question.get("choices")
    if isinstance(choices, list):
        sanitized_question["choices"] = [
            _sanitize_survey_html(choice) if isinstance(choice, str) else choice for choice in choices
        ]
    if "link" in sanitized_question:
        link = sanitized_question["link"]
        sanitized_link = _sanitize_survey_link(link) if isinstance(link, str) else None
        if sanitized_link is None:
            sanitized_question.pop("link")
        else:
            sanitized_question["link"] = sanitized_link
    translations = sanitized_question.get("translations")
    if isinstance(translations, dict):
        sanitized_question["translations"] = sanitize_survey_translations(translations)
    return sanitized_question


@frozen
class _QuestionContent:
    type: str
    text: str

    @classmethod
    def of(cls, question: dict[str, Any]) -> "_QuestionContent":
        # repr keeps the key hashable whatever a stored question holds
        return cls(type=repr(question.get("type")), text=repr(question.get("question")))


def _carry_over_question_ids(questions: list[dict[str, Any]], existing_questions: list[dict[str, Any]]) -> None:
    """Give an id-less question the id of the one stored question with the same type and text.

    Responses are keyed by question id, so a fresh id hides every earlier answer to that question.
    A reworded question is not matched, and neither is a type and text shared by several stored or
    sent questions: either way the old answers could land under a different question.
    Ids compare as strings because response keys are built from str(id).
    """
    sent_ids = {str(question["id"]) for question in questions if question.get("id")}
    unclaimed = [
        existing
        for existing in existing_questions
        if isinstance(existing.get("id"), str) and existing["id"] not in sent_ids
    ]
    id_less = [question for question in questions if not question.get("id")]
    stored_by_content: dict[_QuestionContent, list[dict[str, Any]]] = defaultdict(list)
    for existing in unclaimed:
        stored_by_content[_QuestionContent.of(existing)].append(existing)
    sent_counts = Counter(_QuestionContent.of(question) for question in id_less)
    for question in id_less:
        content = _QuestionContent.of(question)
        matches = stored_by_content.get(content, [])
        if len(matches) == 1 and sent_counts[content] == 1:
            question["id"] = matches[0]["id"]


# Keep this in sync with SurveyAPISerializer's public runtime contract.
# Root survey description is intentionally excluded because customers have used it for internal notes.
SURVEY_API_TRANSLATION_FIELDS = frozenset(
    [
        "name",
        *SURVEY_APPEARANCE_HTML_FIELDS,
    ]
)
FIELDS_NOT_APPLICABLE_TO_EXTERNAL_SURVEYS = [
    "linked_flag_id",
    "targeting_flag_filters",
]
SURVEY_TRANSLATION_DRAFT_FIELDS = ("name", "description", "type", "appearance", "questions", "translations")
SURVEY_TRANSLATION_DRAFT_QUESTION_FIELDS = (
    "id",
    "type",
    "question",
    "description",
    "buttonText",
    "choices",
    "lowerBoundLabel",
    "upperBoundLabel",
    "link",
    "translations",
)


class GenerateSurveyTranslationsRequestSerializer(serializers.Serializer):
    target_language = serializers.CharField(help_text="Language code to generate translations for, for example pt-BR.")
    source_language = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text=(
            "Optional override for the source language code. Defaults to the survey's `base_language` "
            "(or 'en' if unset)."
        ),
    )
    overwrite = serializers.BooleanField(
        required=False, default=False, help_text="Whether to overwrite existing translations for this language."
    )
    survey = serializers.DictField(
        child=serializers.JSONField(allow_null=True, help_text="Draft survey field value."),
        required=False,
        help_text="Optional translation-only draft survey payload to translate instead of the last saved survey.",
    )

    def validate_survey(self, survey: dict[str, Any]) -> dict[str, Any]:
        draft = {field: survey[field] for field in SURVEY_TRANSLATION_DRAFT_FIELDS if field in survey}

        appearance = draft.get("appearance")
        if isinstance(appearance, dict):
            draft["appearance"] = {
                field: appearance[field] for field in SURVEY_APPEARANCE_HTML_FIELDS if field in appearance
            }

        questions = draft.get("questions")
        if isinstance(questions, list):
            draft["questions"] = [
                {field: question[field] for field in SURVEY_TRANSLATION_DRAFT_QUESTION_FIELDS if field in question}
                for question in questions
                if isinstance(question, dict)
            ]

        return draft


class GeneratedSurveyRootTranslationSerializer(serializers.Serializer):
    name = serializers.CharField(required=False, allow_blank=True, help_text="Translated survey name.")
    thankYouMessageHeader = serializers.CharField(
        required=False, allow_blank=True, help_text="Translated thank-you header."
    )
    thankYouMessageDescription = serializers.CharField(
        required=False, allow_blank=True, help_text="Translated thank-you description."
    )
    thankYouMessageCloseButtonText = serializers.CharField(
        required=False, allow_blank=True, help_text="Translated thank-you close button text."
    )
    introScreenHeader = serializers.CharField(
        required=False, allow_blank=True, help_text="Translated intro screen header."
    )
    introScreenDescription = serializers.CharField(
        required=False, allow_blank=True, help_text="Translated intro screen description."
    )
    introScreenButtonText = serializers.CharField(
        required=False, allow_blank=True, help_text="Translated intro screen button text."
    )
    submitButtonText = serializers.CharField(
        required=False, allow_blank=True, help_text="Translated default submit button text."
    )
    backButtonText = serializers.CharField(required=False, allow_blank=True, help_text="Translated back button text.")
    skipButtonText = serializers.CharField(
        required=False, allow_blank=True, help_text="Translated skip button text for optional questions."
    )


class GeneratedSurveyQuestionTranslationSerializer(serializers.Serializer):
    question = serializers.CharField(required=False, allow_blank=True, help_text="Translated question text.")
    description = serializers.CharField(required=False, allow_blank=True, help_text="Translated question description.")
    buttonText = serializers.CharField(required=False, allow_blank=True, help_text="Translated submit button text.")
    choices = serializers.ListField(
        child=serializers.CharField(allow_blank=True),
        required=False,
        help_text="Translated choices in the same order as the source choices.",
    )
    lowerBoundLabel = serializers.CharField(
        required=False, allow_blank=True, help_text="Translated lower rating bound label."
    )
    upperBoundLabel = serializers.CharField(
        required=False, allow_blank=True, help_text="Translated upper rating bound label."
    )
    link = serializers.CharField(required=False, allow_blank=True, help_text="Translated link text or localized URL.")


class GeneratedSurveyQuestionTranslationPatchSerializer(serializers.Serializer):
    id = serializers.CharField(help_text="Survey question id this patch applies to.")
    translations = serializers.DictField(
        child=GeneratedSurveyQuestionTranslationSerializer(),
        help_text="Question translation patch keyed by target language.",
    )


class GenerateSurveyTranslationsResponseSerializer(serializers.Serializer):
    translations = serializers.DictField(
        child=GeneratedSurveyRootTranslationSerializer(),
        help_text="Survey-level translation patch keyed by language.",
    )
    questions = serializers.ListField(
        child=GeneratedSurveyQuestionTranslationPatchSerializer(),
        help_text="Question-level translation patches keyed by question id and language.",
    )
    generated_field_paths = serializers.ListField(
        child=serializers.CharField(),
        help_text="Editor field paths generated by AI and safe to highlight as draft content.",
    )
    trace_id = serializers.CharField(help_text="LLM trace id for debugging and feedback.")


def get_hosted_survey_display_language(request: HttpRequest) -> str | None:
    display_language = request.GET.get(DISPLAY_LANGUAGE_QUERY_PARAM)
    if not display_language:
        return None

    display_language = display_language.strip()
    if not display_language or len(display_language) > 35 or not DISPLAY_LANGUAGE_RE.fullmatch(display_language):
        return None

    return display_language


# Does not include actions or events, as those are objects and thus are evaluated differently
CONDITION_FIELDS_NOT_APPLICABLE_TO_EXTERNAL_SURVEYS = [
    "url",
    "urlMatchType",
    "selector",
    "seenSurveyWaitPeriodInDays",
    "linkedFlagVariant",
    "deviceTypes",
    "deviceTypesMatchType",
]

if "replica" in settings.DATABASES:
    READ_DB_FOR_SURVEYS = "replica"
else:
    READ_DB_FOR_SURVEYS = "default"


# EventStats / SurveyRates / SurveyStats and the stats-computation helpers now live in
# products.surveys.backend.responses.stats so the survey widget shares one query path. They are
# re-imported above and re-exported here for existing importers.


def get_survey_conditions_with_actions(
    survey: "Survey", action_serializer_class: type[serializers.Serializer] | None = None
) -> dict | None:
    conditions = survey.conditions
    actions = survey.actions.all()
    if len(actions) > 0:
        if conditions is None:
            conditions = {}
        else:
            conditions = dict(conditions)
        if action_serializer_class is None:
            details = get_action_details(team_id=survey.team_id, action_ids=[action.id for action in actions])
            conditions["actions"] = {"values": ActionSerializer(details, many=True).data}
        else:
            conditions["actions"] = {"values": action_serializer_class(actions, many=True).data}
    elif isinstance(conditions, dict) and isinstance(conditions.get("actions"), dict):
        # The actions M2M didn't resolve (e.g. the referenced actions were deleted) but a stale
        # actions blob still lives in `conditions`. That stored blob can carry fields this caller's
        # serializer would never expose — notably `created_by` on the public /surveys and /decide
        # payload — so project each value down to the serializer's own fields. Never surface more
        # than the serializer itself would.
        meta = getattr(action_serializer_class or ActionSerializer, "Meta", None)
        allowed_fields = getattr(meta, "fields", None)
        if isinstance(allowed_fields, list | tuple):
            allowed = set(allowed_fields)
            values = conditions["actions"].get("values") or []
            conditions = dict(conditions)
            conditions["actions"] = {
                "values": [
                    {k: v for k, v in value.items() if k in allowed} for value in values if isinstance(value, dict)
                ]
            }
    return conditions


def survey_flags_should_be_active(survey: "Survey") -> bool:
    return bool(survey.start_date) and not survey.end_date and not survey.archived


def assert_can_write_flag(flag: FeatureFlag, user: object) -> None:
    """Refuse a survey write to a flag that the caller cannot edit through the feature flag API.

    The flag facade does no access control, so this check applies the flag's own edit rules to survey writes.
    Access control applies to a `User`, so any other principal passes, as it does in the experiments check.
    """
    if isinstance(user, User) and not user_can_edit_flag(flag, team=flag.team, user=user):
        raise exceptions.PermissionDenied(
            "This change writes to a feature flag you don't have editor access to. "
            "Use a different flag, or ask someone with flag access."
        )


def survey_minted_targeting_flag(survey: "Survey") -> bool:
    """Whether the survey made its `targeting_flag` for itself, which puts the flag under survey access.

    A survey saved before `targeting_flag_minted` existed holds no answer, so it falls back to the key
    that surveys give the flags they mint.
    """
    if survey.targeting_flag_minted is not None:
        return survey.targeting_flag_minted
    return survey.targeting_flag is not None and survey.targeting_flag.key.startswith(SURVEY_TARGETING_FLAG_PREFIX)


def assert_can_write_targeting_flag(survey: "Survey", user: object) -> None:
    """Check a write to the flag that a survey already uses as its `targeting_flag`.

    A flag the survey minted is governed by survey access, so only an attached flag is checked.
    """
    if survey.targeting_flag and not survey_minted_targeting_flag(survey):
        assert_can_write_flag(survey.targeting_flag, user)


def assert_toggle_needs_no_approval(flag: FeatureFlag, *, turn_on: bool) -> None:
    """Refuse to turn an attached flag on or off when an approval policy gates that change.

    The lifecycle sync writes `active` inside the survey's transaction, where a change request cannot survive.
    """
    requires_approval = flag_enable_requires_approval if turn_on else flag_disable_requires_approval
    if requires_approval(flag.id, team=flag.team):
        raise exceptions.PermissionDenied(
            f"Turning this survey's feature flag {'on' if turn_on else 'off'} requires approval. "
            "Change it from the feature flag page to go through the approval flow, then try again."
        )


def delete_survey_flags(survey: "Survey", *, request: Request | None, user: object, action: str, scope: str) -> None:
    targeting_flag = survey.targeting_flag
    # Only the user-defined targeting flag is gated; the internal targeting flag is a
    # PostHog-managed implementation detail, so deleting a survey that only has one
    # must not require `feature_flag:write`.
    if targeting_flag:
        assert_feature_flag_write_scope(
            request,
            action=action,
            resource_scope=scope,
            team_id=survey.team_id,
            feature_flag_id=targeting_flag.id,
        )
        assert_can_write_targeting_flag(survey, user)
        targeting_flag.delete()
    if survey.internal_targeting_flag:
        survey.internal_targeting_flag.delete()


def lock_survey_flags(survey: "Survey", user: User) -> None:
    """Lock the survey's flags with their dependencies and dependents in id order, as the flag serializer does.

    Call it inside the transaction before any write to the survey row. A flag edit that holds a flag lock can
    wait for the survey row, so a writer that holds the survey row first and then waits for a flag can deadlock with it.
    """
    flag_ids = [flag_id for flag_id in (survey.targeting_flag_id, survey.internal_targeting_flag_id) if flag_id]
    if flag_ids:
        lock_flags_with_dependencies(flag_ids, team=survey.team, user=user)


def sync_survey_flags_active_state(survey: "Survey", user: User, *, request: Request | None) -> None:
    flag_ids = {
        flag_field: getattr(survey, f"{flag_field}_id") for flag_field in ("targeting_flag", "internal_targeting_flag")
    }
    with transaction.atomic():
        lock_survey_flags(survey, user)
        # Lock the flags before reading the survey's lifecycle fields. The sync that takes the locks last then sees
        # every start, end or archive write committed before it, so racing lifecycle changes converge on the
        # survey's latest state. Fresh rows also keep the activity log, which diffs against the stored row, from
        # logging a rollback of a concurrent targeting edit.
        locked_flags = {
            flag_field: FeatureFlag._base_manager.select_for_update().get(id=flag_id)
            for flag_field, flag_id in flag_ids.items()
            if flag_id is not None
        }
        # The router can send an opted-in Survey read to a replica, which can't see this transaction's writes.
        stored_survey = (
            Survey._base_manager.using(router.db_for_write(Survey))
            .only("start_date", "end_date", "archived")
            .get(id=survey.id)
        )
        should_be_active = survey_flags_should_be_active(stored_survey)
        for flag_field, flag in locked_flags.items():
            setattr(survey, flag_field, flag)
            # A database constraint keeps an archived flag disabled, and a person archived it on purpose.
            if flag.archived or flag.active == should_be_active:
                continue
            # Internal flags are always survey-made, so only `targeting_flag` can name an existing flag.
            if flag_field == "targeting_flag" and not survey_minted_targeting_flag(survey):
                assert_feature_flag_write_scope(
                    request,
                    action="survey.sync_flag_active_state",
                    resource_scope="survey:write",
                    team_id=survey.team_id,
                    feature_flag_id=flag.id,
                )
                assert_can_write_flag(flag, user)
                assert_toggle_needs_no_approval(flag, turn_on=should_be_active)
            if should_be_active:
                # This write skips the flag serializer, so the dependency runtime check runs here.
                lock_and_check_flag_activation(flag.id, team=survey.team, user=user)
            flag.active = should_be_active
            # The flag's activity log names last_modified_by as the person who changed it.
            flag.last_modified_by = user
            flag.save(update_fields=["active", "last_modified_by", "updated_at"])


@extend_schema_field(
    {
        "oneOf": [
            {"type": "integer", "minimum": 0},
            {"type": "string", "enum": ["end"]},
        ]
    }
)
class SurveyBranchTargetField(serializers.Field):
    def to_internal_value(self, data):
        return data

    def to_representation(self, value):
        return value


class SurveyNextQuestionBranchingSerializer(serializers.Serializer):
    type = serializers.ChoiceField(
        choices=["next_question"],
        required=True,
        help_text="Continue to the next question in sequence.",
    )


class SurveyEndBranchingSerializer(serializers.Serializer):
    type = serializers.ChoiceField(choices=["end"], required=True, help_text="End the survey.")


class SurveySpecificQuestionBranchingSerializer(serializers.Serializer):
    type = serializers.ChoiceField(
        choices=["specific_question"],
        required=True,
        help_text="Jump to a specific question index.",
    )
    index = serializers.IntegerField(required=True, min_value=0, help_text="0-based index of the next question.")


class SurveyResponseBasedBranchingSerializer(serializers.Serializer):
    type = serializers.ChoiceField(
        choices=["response_based"],
        required=True,
        help_text="Branch based on the selected or entered response.",
    )
    responseValues = serializers.DictField(
        required=True,
        child=SurveyBranchTargetField(),
        help_text="Response-based branching map. Values can be a question index or 'end'.",
    )


_SurveyBranchingUnion = PolymorphicProxySerializer(
    component_name="SurveyBranchingSchema",
    serializers=[
        SurveyNextQuestionBranchingSerializer,
        SurveyEndBranchingSerializer,
        SurveySpecificQuestionBranchingSerializer,
        SurveyResponseBasedBranchingSerializer,
    ],
    resource_type_field_name=None,
)


@extend_schema_field(_SurveyBranchingUnion)
class SurveyBranchingSchemaField(serializers.Field):
    def to_internal_value(self, data):
        return data

    def to_representation(self, value):
        return value


class SurveyQuestionValidationRuleSerializer(serializers.Serializer):
    type = serializers.ChoiceField(
        choices=["min_length", "max_length", "email"],
        required=True,
        help_text="Validation rule type for open-text questions.",
    )
    value = serializers.IntegerField(
        required=False,
        min_value=1,
        allow_null=True,
        help_text="Rule value for min_length or max_length validations.",
    )


class SurveyQuestionTranslationSchemaSerializer(serializers.Serializer):
    question = serializers.CharField(required=False, allow_blank=True, help_text="Translated question text.")
    description = serializers.CharField(required=False, allow_blank=True, help_text="Translated helper text.")
    buttonText = serializers.CharField(required=False, allow_blank=True, help_text="Translated button label.")
    lowerBoundLabel = serializers.CharField(
        required=False, allow_blank=True, help_text="Translated lowest rating label. Rating questions only."
    )
    upperBoundLabel = serializers.CharField(
        required=False, allow_blank=True, help_text="Translated highest rating label. Rating questions only."
    )
    choices = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text="Translated choices. Must have the same length as the question choices. Choice questions only.",
    )
    link = serializers.CharField(required=False, allow_blank=True, help_text="Translated URL. Link questions only.")


class DescriptionContentType(models.TextChoices):
    TEXT = "text", "text"
    HTML = "html", "html"


class SurveyBaseQuestionSchemaSerializer(serializers.Serializer):
    id = serializers.CharField(
        required=False,
        help_text=(
            "Stable question identifier (UUID). When editing an existing question, send back its current id so "
            "its responses (keyed by $survey_response_<id>) stay attached; omit it for new questions and the "
            "server generates one."
        ),
    )
    type = serializers.ChoiceField(
        choices=["open", "link", "rating", "single_choice", "multiple_choice"],
        required=True,
        help_text="Question type.",
    )
    question = serializers.CharField(required=True, help_text="Question text shown to respondents.")
    description = serializers.CharField(required=False, allow_blank=True, help_text="Optional helper text.")
    descriptionContentType = serializers.ChoiceField(
        choices=DescriptionContentType.choices,
        required=False,
        help_text="Format for the description field.",
    )
    optional = serializers.BooleanField(required=False, help_text="Whether respondents may skip this question.")
    buttonText = serializers.CharField(required=False, allow_blank=True, help_text="Custom button label.")
    translations = serializers.DictField(
        child=SurveyQuestionTranslationSchemaSerializer(),
        required=False,
        help_text=(
            "Inline translations keyed by language code (for example 'es' or 'pt-BR'). "
            "Send back the current value when editing other question fields, or the translations are lost."
        ),
    )


class SurveyOpenQuestionSchemaSerializer(SurveyBaseQuestionSchemaSerializer):
    type = serializers.ChoiceField(choices=["open"], required=True)
    validation = SurveyQuestionValidationRuleSerializer(
        many=True,
        required=False,
        allow_null=True,
        help_text="Validation rules for the response text, for example a minimum length.",
    )
    branching = SurveyBranchingSchemaField(required=False, allow_null=True)


class SurveyLinkQuestionSchemaSerializer(SurveyBaseQuestionSchemaSerializer):
    type = serializers.ChoiceField(choices=["link"], required=True)
    link = serializers.CharField(required=True, help_text="HTTPS or mailto URL for link questions.")
    branching = SurveyBranchingSchemaField(required=False, allow_null=True)


class SurveyRatingQuestionSchemaSerializer(SurveyBaseQuestionSchemaSerializer):
    type = serializers.ChoiceField(choices=["rating"], required=True)
    display = serializers.ChoiceField(
        choices=["number", "emoji"],
        required=False,
        help_text="Display format: 'number' shows numeric scale, 'emoji' shows emoji scale.",
    )
    scale = serializers.IntegerField(
        required=False,
        min_value=1,
        help_text="Rating scale can be one of 3, 5, or 7",
    )
    lowerBoundLabel = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text="Label for the lowest rating (e.g., 'Very Poor')",
    )
    upperBoundLabel = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text="Label for the highest rating (e.g., 'Excellent')",
    )
    isNpsQuestion = serializers.BooleanField(
        required=False,
        help_text="Whether a rating question with a scale of 10 shows NPS scoring. A missing value counts as true.",
    )
    branching = SurveyBranchingSchemaField(required=False, allow_null=True)


class SurveySingleChoiceQuestionSchemaSerializer(SurveyBaseQuestionSchemaSerializer):
    type = serializers.ChoiceField(choices=["single_choice"], required=True)
    choices = serializers.ListField(
        child=serializers.CharField(),
        required=True,
        min_length=2,
        max_length=20,
        help_text="Array of choice options. Choice indices (0, 1, 2, ...) are used for branching logic.",
    )
    shuffleOptions = serializers.BooleanField(
        required=False,
        help_text="Whether to randomize the order of choices for each respondent.",
    )
    hasOpenChoice = serializers.BooleanField(
        required=False,
        help_text="Whether the final option should be an open-text choice (for example, 'Other').",
    )
    branching = SurveyBranchingSchemaField(required=False, allow_null=True)


class SurveyMultipleChoiceQuestionSchemaSerializer(SurveyBaseQuestionSchemaSerializer):
    type = serializers.ChoiceField(choices=["multiple_choice"], required=True)
    choices = serializers.ListField(
        child=serializers.CharField(),
        required=True,
        min_length=2,
        max_length=20,
        help_text="Array of choice options. Multiple selections allowed. No branching logic supported.",
    )
    shuffleOptions = serializers.BooleanField(
        required=False,
        help_text="Whether to randomize the order of choices for each respondent.",
    )
    hasOpenChoice = serializers.BooleanField(
        required=False,
        help_text="Whether the final option should be an open-text choice (for example, 'Other').",
    )


_SurveyQuestionUnion = PolymorphicProxySerializer(
    component_name="SurveyQuestionInputSchema",
    serializers=[
        SurveyOpenQuestionSchemaSerializer,
        SurveyLinkQuestionSchemaSerializer,
        SurveyRatingQuestionSchemaSerializer,
        SurveySingleChoiceQuestionSchemaSerializer,
        SurveyMultipleChoiceQuestionSchemaSerializer,
    ],
    resource_type_field_name=None,
)


@extend_schema_field(serializers.ListSerializer(child=_SurveyQuestionUnion))
class SurveyQuestionsSchemaField(serializers.ListField):
    pass


SURVEY_MATCH_TYPE_CHOICES = list(SurveyMatchType.values)


class SurveyPosition(models.TextChoices):
    TOP_LEFT = "top_left", "top_left"
    TOP_CENTER = "top_center", "top_center"
    TOP_RIGHT = "top_right", "top_right"
    MIDDLE_LEFT = "middle_left", "middle_left"
    MIDDLE_CENTER = "middle_center", "middle_center"
    MIDDLE_RIGHT = "middle_right", "middle_right"
    LEFT = "left", "left"
    CENTER = "center", "center"
    RIGHT = "right", "right"
    NEXT_TO_TRIGGER = "next_to_trigger", "next_to_trigger"


class SurveyTabPosition(models.TextChoices):
    TOP = "top", "top"
    LEFT = "left", "left"
    RIGHT = "right", "right"
    BOTTOM = "bottom", "bottom"


# `bottom-right` is an old name for `right` that the create-survey tool wrote on every survey it
# made, because it was the default appearance position. Both the web and the React Native SDK
# render it as `right`. The API replaces it so a response always validates against the position
# enum the API documents, which generated clients turn into a strict validator.
LEGACY_SURVEY_POSITIONS = {"bottom-right": SurveyPosition.RIGHT.value}


def thank_you_screen_defaults(team: Team) -> dict[str, Any]:
    survey_config = team.survey_config if isinstance(team.survey_config, dict) else {}
    team_appearance = survey_config.get("appearance")
    if not isinstance(team_appearance, dict):
        team_appearance = {}
    defaults = {}
    for field in ("displayThankYouMessage", "thankYouMessageHeader"):
        team_value = team_appearance.get(field)
        defaults[field] = DEFAULT_SURVEY_APPEARANCE[field] if team_value is None else team_value
    return sanitize_survey_appearance(defaults)


def normalize_survey_appearance(appearance: dict[str, Any]) -> dict[str, Any]:
    position = appearance.get("position")
    replacement = LEGACY_SURVEY_POSITIONS.get(position) if isinstance(position, str) else None
    if replacement is None:
        return appearance
    return {**appearance, "position": replacement}


class SurveyAppearanceSchemaSerializer(serializers.Serializer):
    backgroundColor = serializers.CharField(required=False)
    submitButtonColor = serializers.CharField(required=False)
    textColor = serializers.CharField(required=False)
    submitButtonText = serializers.CharField(required=False)
    submitButtonTextColor = serializers.CharField(required=False)
    descriptionTextColor = serializers.CharField(required=False)
    ratingButtonColor = serializers.CharField(required=False)
    ratingButtonActiveColor = serializers.CharField(required=False)
    ratingButtonHoverColor = serializers.CharField(required=False)
    textSubtleColor = serializers.CharField(
        required=False,
        help_text="Color of secondary text, such as question descriptions.",
    )
    inputBackground = serializers.CharField(
        required=False,
        help_text="Background color of open text inputs and rating buttons.",
    )
    inputTextColor = serializers.CharField(
        required=False,
        help_text="Text color of open text inputs and rating buttons. Calculated from inputBackground when not set.",
    )
    whiteLabel = serializers.BooleanField(required=False)
    autoDisappear = serializers.BooleanField(required=False)
    displayThankYouMessage = serializers.BooleanField(required=False)
    thankYouMessageHeader = serializers.CharField(required=False)
    thankYouMessageDescription = serializers.CharField(required=False)
    thankYouMessageDescriptionContentType = serializers.ChoiceField(
        choices=["html", "text"],
        required=False,
    )
    thankYouMessageCloseButtonText = serializers.CharField(required=False)
    displayIntroScreen = serializers.BooleanField(
        required=False,
        help_text="Whether to show an intro screen before the first question. The intro screen shows only when introScreenHeader or introScreenDescription is set.",
    )
    introScreenHeader = serializers.CharField(
        required=False,
        help_text="Heading of the intro screen.",
    )
    introScreenDescription = serializers.CharField(
        required=False,
        help_text="Body text of the intro screen.",
    )
    introScreenDescriptionContentType = serializers.ChoiceField(
        choices=DescriptionContentType.choices,
        required=False,
        help_text="Content type of introScreenDescription.",
    )
    introScreenButtonText = serializers.CharField(
        required=False,
        help_text="Label of the button that closes the intro screen and starts the survey.",
    )
    borderColor = serializers.CharField(required=False)
    placeholder = serializers.CharField(required=False)
    position = serializers.ChoiceField(
        choices=SurveyPosition.choices,
        required=False,
        help_text="Where a popover survey appears on the page. Defaults to 'right'.",
    )
    shuffleQuestions = serializers.BooleanField(required=False)
    surveyPopupDelaySeconds = serializers.IntegerField(
        required=False,
        allow_null=True,
        help_text="Seconds to wait before a popover survey appears. Null shows it without a delay.",
    )
    allowGoBack = serializers.BooleanField(
        required=False,
        help_text="Whether to show a 'Back' button on web surveys after the first question, letting respondents return to a previously visited question. Defaults to false.",
    )
    backButtonText = serializers.CharField(
        required=False,
        help_text="Optional override for the back button label. Defaults to 'Back'.",
    )
    skipButtonText = serializers.CharField(
        required=False,
        help_text="Optional override for the label of the button that skips an optional question. Defaults to 'Skip'.",
    )
    widgetType = serializers.ChoiceField(choices=["button", "tab", "selector"], required=False)
    widgetSelector = serializers.CharField(required=False)
    widgetLabel = serializers.CharField(required=False)
    widgetColor = serializers.CharField(required=False)
    tabPosition = serializers.ChoiceField(
        choices=SurveyTabPosition.choices,
        required=False,
        help_text="Which edge of the page holds the tab of a widget survey with widgetType 'tab'.",
    )
    fontFamily = serializers.CharField(required=False)
    maxWidth = serializers.CharField(required=False)
    zIndex = serializers.CharField(required=False)
    disabledButtonOpacity = serializers.CharField(required=False)
    boxPadding = serializers.CharField(required=False)
    boxShadow = serializers.CharField(
        required=False,
        help_text="CSS box-shadow value of the survey box.",
    )
    borderRadius = serializers.CharField(
        required=False,
        help_text="CSS border-radius value of the survey box.",
    )


SURVEY_DEVICE_TYPE_CHOICES = ["Desktop", "Mobile", "Tablet"]
SURVEY_MATCH_TYPE_HELP_TEXT = (
    "URL/device matching types: 'regex' (matches regex pattern), 'not_regex' (does not match regex pattern), "
    "'exact' (exact string match), 'is_not' (not exact match), 'icontains' (case-insensitive contains), "
    "'not_icontains' (case-insensitive does not contain)."
)


class SurveyConditionEventValueSchemaSerializer(serializers.Serializer):
    name = serializers.CharField(help_text="Event name that triggers the survey.")


class SurveyEventsConditionSchemaSerializer(serializers.Serializer):
    repeatedActivation = serializers.BooleanField(
        required=False,
        help_text="Whether to show the survey every time one of the events is triggered (true), or just once (false).",
    )
    values = SurveyConditionEventValueSchemaSerializer(
        many=True,
        required=False,
        help_text="Array of event names that trigger the survey.",
    )


class SurveyConditionsSchemaSerializer(serializers.Serializer):
    url = serializers.CharField(required=False, allow_blank=True)
    selector = serializers.CharField(required=False, allow_blank=True)
    seenSurveyWaitPeriodInDays = serializers.IntegerField(
        required=False,
        min_value=0,
        help_text="Don't show this survey to users who saw any survey in the last x days.",
    )
    urlMatchType = serializers.ChoiceField(
        required=False,
        choices=SURVEY_MATCH_TYPE_CHOICES,
        help_text=SURVEY_MATCH_TYPE_HELP_TEXT,
    )
    events = SurveyEventsConditionSchemaSerializer(required=False)
    deviceTypes = serializers.ListField(
        required=False,
        child=serializers.ChoiceField(choices=SURVEY_DEVICE_TYPE_CHOICES),
        help_text="Device types that should match for this survey to be shown.",
    )
    deviceTypesMatchType = serializers.ChoiceField(
        required=False,
        choices=SURVEY_MATCH_TYPE_CHOICES,
        help_text=SURVEY_MATCH_TYPE_HELP_TEXT,
    )
    linkedFlagVariant = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text="The variant of the feature flag linked to this survey.",
    )


class SurveySummarizeRequestSerializer(serializers.Serializer):
    force_refresh = serializers.BooleanField(
        required=False,
        default=False,
        help_text="When true, bypass cached summaries and regenerate. Defaults to false.",
    )


class SurveyResponseAnswerSerializer(serializers.Serializer):
    question_id = serializers.CharField(help_text="UUID of the survey question this answer belongs to.")
    question_index = serializers.IntegerField(help_text="Zero-based index of the question within the survey.")
    question_text = serializers.CharField(
        allow_blank=True, help_text="Untranslated question text as configured by the survey author."
    )
    question_type = serializers.CharField(
        help_text=(
            "Question type: open, rating, single_choice, multiple_choice, or link. "
            "Determines the shape of the answer field."
        ),
    )
    answer = serializers.JSONField(
        help_text=(
            "Resolved answer. String for open/rating/single_choice/link questions, "
            "list of strings for multiple_choice questions. Already decoded from the "
            "raw $survey_response_<id> property so callers don't need to parse it."
        )
    )


class SurveyResponseExtraSerializer(serializers.Serializer):
    device_type = serializers.CharField(
        allow_null=True, allow_blank=True, required=False, help_text="$device_type at the time the response was sent."
    )
    browser = serializers.CharField(
        allow_null=True, allow_blank=True, required=False, help_text="$browser at the time the response was sent."
    )
    os = serializers.CharField(
        allow_null=True,
        allow_blank=True,
        required=False,
        help_text="$os (operating system) at the time the response was sent.",
    )
    geoip_country_code = serializers.CharField(
        allow_null=True, allow_blank=True, required=False, help_text="$geoip_country_code at submission time."
    )
    geoip_country_name = serializers.CharField(
        allow_null=True, allow_blank=True, required=False, help_text="$geoip_country_name at submission time."
    )
    geoip_city_name = serializers.CharField(
        allow_null=True, allow_blank=True, required=False, help_text="$geoip_city_name at submission time."
    )
    current_url = serializers.CharField(
        allow_null=True, allow_blank=True, required=False, help_text="$current_url where the survey was submitted."
    )
    iteration = serializers.CharField(
        allow_null=True,
        allow_blank=True,
        required=False,
        help_text="Survey iteration number when the response was sent. Only set for recurring surveys.",
    )


class SurveyResponseRowSerializer(serializers.Serializer):
    uuid = serializers.CharField(
        help_text="UUID of the underlying `survey sent` event. Use as the response identifier for archive operations."
    )
    distinct_id = serializers.CharField(
        help_text="distinct_id of the respondent. Cross-pivot to the persons API or session recordings."
    )
    session_id = serializers.CharField(
        allow_null=True,
        help_text="$session_id of the respondent when available. Use to pull the session recording for this response.",
    )
    submitted_at = serializers.DateTimeField(help_text="Event timestamp when the response was sent (ISO 8601, UTC).")
    answers = SurveyResponseAnswerSerializer(
        many=True,
        help_text=(
            "One entry per survey question that received a non-empty answer. Question text is already resolved — "
            "callers do not need to look up `$survey_response_<id>` keys."
        ),
    )
    extra = SurveyResponseExtraSerializer(
        help_text="Convenience fields extracted from the event properties (device, browser, geoip, iteration)."
    )


class SurveyResponsesQuerySerializer(serializers.Serializer):
    since = serializers.DateTimeField(
        required=False,
        help_text="Only return responses submitted on or after this ISO 8601 timestamp.",
    )
    until = serializers.DateTimeField(
        required=False,
        help_text="Only return responses submitted on or before this ISO 8601 timestamp.",
    )
    question_id = serializers.CharField(
        required=False,
        help_text=(
            "If set, only return rows where this question has a non-empty answer, and only include that question's "
            "answer in each row. Required when using score_lte or score_gte."
        ),
    )
    score_lte = serializers.FloatField(
        required=False,
        help_text=(
            "Filter to rows where the rating answer for `question_id` is <= this value. "
            "Common use: NPS detractors with score_lte=6. Requires question_id."
        ),
    )
    score_gte = serializers.FloatField(
        required=False,
        help_text=(
            "Filter to rows where the rating answer for `question_id` is >= this value. "
            "Common use: NPS promoters with score_gte=9. Requires question_id."
        ),
    )
    exclude_archived = serializers.BooleanField(
        required=False,
        default=False,
        help_text="When true, exclude responses that have been archived via the archive_response endpoint.",
    )
    limit = serializers.IntegerField(
        required=False,
        default=100,
        min_value=1,
        max_value=500,
        help_text="Maximum number of rows to return (1-500). Defaults to 100.",
    )
    offset = serializers.IntegerField(
        required=False,
        default=0,
        min_value=0,
        help_text="Number of rows to skip for pagination. Combine with `limit` and the `has_more` field to paginate.",
    )


class SurveyResponsesListSerializer(PageLinksSerializer):
    results = SurveyResponseRowSerializer(many=True, help_text="Survey response rows for the requested page.")
    has_more = serializers.BooleanField(
        help_text="True if more rows exist beyond the current page — fetch the next page with offset + limit."
    )
    limit = serializers.IntegerField(help_text="The limit applied to this query (echoed back for pagination).")
    offset = serializers.IntegerField(help_text="The offset applied to this query (echoed back for pagination).")


class SurveySerializer(SearchMatchTypeSerializerMixin, UserAccessControlSerializerMixin, serializers.ModelSerializer):
    linked_flag_id = serializers.IntegerField(required=False, allow_null=True, source="linked_flag.id")
    linked_flag = MinimalFeatureFlagSerializer(read_only=True)
    linked_insight_id = serializers.IntegerField(required=False, allow_null=True, source="linked_insight.id")
    targeting_flag = MinimalFeatureFlagSerializer(read_only=True)
    internal_targeting_flag = MinimalFeatureFlagSerializer(read_only=True)
    created_by = UserBasicSerializer(read_only=True)
    conditions = serializers.SerializerMethodField(method_name="get_conditions", read_only=True)
    feature_flag_keys = serializers.SerializerMethodField()
    # NB this is enforced in the UI too
    iteration_count = serializers.IntegerField(
        required=False, allow_null=True, max_value=MAX_ITERATION_COUNT, min_value=0
    )
    schedule = serializers.CharField(required=False, allow_null=True)
    enable_partial_responses = serializers.BooleanField(required=False, allow_null=True)
    enable_iframe_embedding = serializers.BooleanField(required=False, allow_null=True)
    base_language = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=20,
        help_text=(
            "BCP-47 language code (e.g. 'en', 'es', 'es-MX') describing the language of the survey's "
            "untranslated text. Defaults to 'en'. Cannot also appear as a key in `translations`."
        ),
    )

    @extend_schema_field(
        serializers.ListField(
            child=serializers.DictField(child=serializers.CharField(allow_null=True)),
        )
    )
    def get_feature_flag_keys(self, survey: Survey) -> list:
        return [
            {"key": "linked_flag_key", "value": survey.linked_flag.key if survey.linked_flag else None},
            {"key": "targeting_flag_key", "value": survey.targeting_flag.key if survey.targeting_flag else None},
            {
                "key": "internal_targeting_flag_key",
                "value": survey.internal_targeting_flag.key if survey.internal_targeting_flag else None,
            },
            {
                "key": "internal_response_sampling_flag_key",
                "value": survey.internal_response_sampling_flag.key if survey.internal_response_sampling_flag else None,
            },
        ]

    class Meta:
        model = Survey
        fields = [
            "id",
            "name",
            "description",
            "type",
            "schedule",
            "linked_flag",
            "linked_flag_id",
            "linked_insight_id",
            "targeting_flag",
            "internal_targeting_flag",
            "questions",
            "conditions",
            "appearance",
            "created_at",
            "created_by",
            "start_date",
            "end_date",
            "archived",
            "responses_limit",
            "feature_flag_keys",
            "iteration_count",
            "iteration_frequency_days",
            "repeat_until_stopped",
            "iteration_start_dates",
            "current_iteration",
            "current_iteration_start_date",
            "response_sampling_start_date",
            "response_sampling_interval_type",
            "response_sampling_interval",
            "response_sampling_limit",
            "response_sampling_daily_limits",
            "enable_partial_responses",
            "enable_iframe_embedding",
            "base_language",
            "translations",
            "user_access_level",
            "form_content",
            "search_match_type",
        ]
        read_only_fields = ["id", "created_at", "created_by"]

    @extend_schema_field(serializers.DictField(allow_null=True))
    def get_conditions(self, survey: Survey):
        return get_survey_conditions_with_actions(survey)

    def validate_appearance(self, value: dict[str, Any] | None) -> dict[str, Any] | None:
        if value is None:
            return value
        if not isinstance(value, dict):
            raise serializers.ValidationError("Appearance must be an object")
        return sanitize_survey_appearance(normalize_survey_appearance(value))

    def to_representation(self, instance: Survey) -> dict[str, Any]:
        data = super().to_representation(instance)
        appearance = data.get("appearance")
        if isinstance(appearance, dict):
            data["appearance"] = sanitize_survey_appearance(normalize_survey_appearance(appearance))
        questions = data.get("questions")
        if isinstance(questions, list):
            data["questions"] = [
                sanitize_survey_question(question) if isinstance(question, dict) else question for question in questions
            ]
        translations = data.get("translations")
        if isinstance(translations, dict):
            data["translations"] = sanitize_survey_translations(translations)
        return data


def _free_name_hint(name: str, project_id: int) -> str:
    taken = set(
        Survey.objects.filter(team__project_id=project_id, name__startswith=name).values_list("name", flat=True)
    )
    free_name = next(candidate for n in itertools.count(2) if (candidate := f"{name} ({n})") not in taken)
    max_length = Survey._meta.get_field("name").max_length
    if max_length is not None and len(free_name) > max_length:
        return "Use a different name."
    return f'Use a different name, such as "{free_name}".'


class SurveySerializerCreateUpdateOnly(serializers.ModelSerializer):
    linked_flag = MinimalFeatureFlagSerializer(read_only=True)
    linked_flag_id = serializers.IntegerField(required=False, write_only=True, allow_null=True)
    linked_insight_id = serializers.IntegerField(required=False, write_only=True, allow_null=True)
    targeting_flag_id = serializers.IntegerField(required=False, write_only=True)
    targeting_flag_filters = serializers.JSONField(required=False, write_only=True, allow_null=True)

    def _validate_and_sanitize_link(self, link: str) -> str:
        """Validate URL scheme and format, then sanitize HTML. Returns cleaned link."""
        parsed_url = urlparse(link)

        # Check for unsupported schemes
        if parsed_url.scheme not in ALLOWED_LINK_URL_SCHEMES:
            raise serializers.ValidationError(
                f"Link must be a URL with one of these schemes: [{', '.join(ALLOWED_LINK_URL_SCHEMES)}]"
            )

        # Validate mailto links
        if parsed_url.scheme == "mailto":
            if not re.match(EMAIL_REGEX, link):
                raise serializers.ValidationError(
                    "Invalid mailto link. Please enter a valid mailto link (e.g., mailto:example@domain.com)."
                )
        # Validate HTTPS URLs
        elif parsed_url.scheme == "https":
            if not parsed_url.netloc:
                raise serializers.ValidationError("Invalid HTTPS URL. Please enter a valid HTTPS link.")

        # Sanitize HTML if present
        if nh3.is_html(link):
            return nh3_clean_with_allow_list(link)
        return link

    def _validate_and_sanitize_choices(self, choices: list) -> list:
        """Validate choices are non-empty strings and sanitize HTML. Returns cleaned choices."""
        cleaned_choices = []
        for choice in choices:
            if not isinstance(choice, str):
                raise serializers.ValidationError("Question choices must be strings")
            if not choice.strip():
                raise serializers.ValidationError("Question choices cannot be empty")

            if nh3.is_html(choice):
                cleaned_choices.append(nh3_clean_with_allow_list(choice))
            else:
                cleaned_choices.append(choice)
        return cleaned_choices

    remove_targeting_flag = serializers.BooleanField(required=False, write_only=True, allow_null=True)
    targeting_flag = MinimalFeatureFlagSerializer(read_only=True)
    internal_targeting_flag = MinimalFeatureFlagSerializer(read_only=True)
    created_by = UserBasicSerializer(read_only=True)
    # NB this is enforced in the UI too
    iteration_count = serializers.IntegerField(
        required=False, allow_null=True, max_value=MAX_ITERATION_COUNT, min_value=0
    )
    schedule = serializers.CharField(required=False, allow_null=True)
    enable_partial_responses = serializers.BooleanField(required=False, allow_null=True)
    enable_iframe_embedding = serializers.BooleanField(required=False, allow_null=True)
    base_language = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=20,
        help_text=(
            "BCP-47 language code (e.g. 'en', 'es', 'es-MX') describing the language of the survey's "
            "untranslated text. Defaults to 'en'. Cannot also appear as a key in `translations`."
        ),
    )
    _create_in_folder = serializers.CharField(required=False, allow_blank=True, write_only=True)

    class Meta:
        model = Survey
        fields = [
            "id",
            "name",
            "description",
            "type",
            "schedule",
            "linked_flag",
            "linked_flag_id",
            "linked_insight_id",
            "targeting_flag_id",
            "targeting_flag",
            "internal_targeting_flag",
            "targeting_flag_filters",
            "remove_targeting_flag",
            "questions",
            "conditions",
            "appearance",
            "created_at",
            "created_by",
            "start_date",
            "end_date",
            "archived",
            "responses_limit",
            "iteration_count",
            "iteration_frequency_days",
            "repeat_until_stopped",
            "iteration_start_dates",
            "current_iteration",
            "current_iteration_start_date",
            "response_sampling_start_date",
            "response_sampling_interval_type",
            "response_sampling_interval",
            "response_sampling_limit",
            "response_sampling_daily_limits",
            "enable_partial_responses",
            "enable_iframe_embedding",
            "base_language",
            "translations",
            "_create_in_folder",
            "form_content",
        ]
        read_only_fields = ["id", "linked_flag", "targeting_flag", "created_at"]

    def to_representation(self, instance):
        data = super().to_representation(instance)
        appearance = data.get("appearance")
        if isinstance(appearance, dict):
            data["appearance"] = sanitize_survey_appearance(normalize_survey_appearance(appearance))
        data["conditions"] = get_survey_conditions_with_actions(instance)
        return data

    def validate_appearance(self, value):
        if value is None:
            return value

        if not isinstance(value, dict):
            raise serializers.ValidationError("Appearance must be an object")

        value = sanitize_survey_appearance(normalize_survey_appearance(value))

        thank_you_description_content_type = value.get("thankYouMessageDescriptionContentType")
        if thank_you_description_content_type and thank_you_description_content_type not in ["text", "html"]:
            raise serializers.ValidationError("thankYouMessageDescriptionContentType must be one of ['text', 'html']")

        intro_screen_description_content_type = value.get("introScreenDescriptionContentType")
        if intro_screen_description_content_type and intro_screen_description_content_type not in ["text", "html"]:
            raise serializers.ValidationError("introScreenDescriptionContentType must be one of ['text', 'html']")

        survey_popup_delay_seconds = value.get("surveyPopupDelaySeconds")
        if survey_popup_delay_seconds and survey_popup_delay_seconds < 0:
            raise serializers.ValidationError("Survey popup delay seconds must be a positive integer")

        survey_white_label = value.get("whiteLabel")
        if survey_white_label is not None and not isinstance(survey_white_label, bool):
            raise serializers.ValidationError("whiteLabel must be a boolean")

        # Check if the organization has the white labelling feature available
        use_survey_white_labelling = self.context["get_organization"]().is_feature_available(
            AvailableFeature.WHITE_LABELLING
        )

        if survey_white_label and not use_survey_white_labelling:
            raise serializers.ValidationError("You need to upgrade to PostHog Enterprise to use white labelling")

        return value

    def validate_conditions(self, value):
        if value is None:
            return value

        if not isinstance(value, dict):
            raise serializers.ValidationError("Conditions must be an object")

        self._require_numeric_wait_period(value)
        self._require_viewer_access_to_added_actions(value)
        return value

    def _require_numeric_wait_period(self, conditions: dict) -> None:
        # The flag the survey targets on reads this value, and the API documents it as a number
        # of days, so a value of another type leaves a survey that cannot be saved again.
        wait_period_days = conditions.get(WAIT_PERIOD_DAYS_CONDITION)
        if wait_period_days is not None and not is_valid_wait_period(wait_period_days):
            raise serializers.ValidationError(f"{WAIT_PERIOD_DAYS_CONDITION} must be a number of days")

    def _require_viewer_access_to_added_actions(self, conditions: dict) -> None:
        actions_condition = conditions.get("actions")
        if not isinstance(actions_condition, dict) or not isinstance(self.context["request"].user, User):
            return

        action_ids: set[int] | None
        try:
            action_ids = {
                int(value["id"])
                for value in actions_condition.get("values") or []
                if isinstance(value, dict) and value.get("id") is not None
            }
        except (TypeError, ValueError, OverflowError):
            action_ids = None
        # Postgres rejects an id outside the bigint range in a query, so check the range before the lookup.
        if action_ids is None or not all(0 < action_id < 2**63 for action_id in action_ids):
            raise serializers.ValidationError("Each action in the survey conditions needs a valid id.")

        if self.instance is not None:
            action_ids -= set(self.instance.actions.values_list("id", flat=True))
        added_actions = get_actions(project_id=self.context["project_id"], action_ids=action_ids)
        denied_ids = self.context["view"].user_access_control.denied_object_ids(
            "action", [(str(action.id), action.team_id, action.created_by_id) for action in added_actions], "viewer"
        )
        if denied_ids:
            raise serializers.ValidationError(
                f"You don't have viewer access to action(s) {', '.join(denied_ids)}. "
                "Remove them from the survey conditions, or ask for access."
            )

    def validate_targeting_flag_filters(self, value):
        if value is None:
            return value

        if not isinstance(value, dict):
            raise serializers.ValidationError("targeting_flag_filters must be an object")

        return value

    def validate_form_content(self, value):
        if value is None:
            return value

        if not isinstance(value, dict):
            raise serializers.ValidationError("form_content must be an object")

        return value

    def _resolve_base_language(self) -> str:
        """Resolve the survey's base language from incoming data, falling back to the instance, then 'en'."""
        initial_data = getattr(self, "initial_data", None)
        if isinstance(initial_data, dict) and "base_language" in initial_data:
            candidate = initial_data.get("base_language")
            if isinstance(candidate, str) and candidate.strip():
                return _normalize_language_code(candidate)
        if self.instance is not None:
            instance_lang = getattr(self.instance, "base_language", None)
            if isinstance(instance_lang, str) and instance_lang.strip():
                return _normalize_language_code(instance_lang)
        return DEFAULT_BASE_LANGUAGE

    def _validate_translation_language_key(self, raw_key: Any, base_language: str, context: str) -> str:
        """Validate and normalize a single translation language key. Raises ValidationError on bad input."""
        if not isinstance(raw_key, str) or not raw_key.strip():
            raise serializers.ValidationError(
                f"{context}: translation language code cannot be empty.", code="translation_language_empty"
            )
        normalized = _normalize_language_code(raw_key)
        if normalized in REJECTED_TRANSLATION_KEYS:
            raise serializers.ValidationError(
                f"{context}: '{raw_key}' is not a valid translation language. "
                "The untranslated text is the original — set the survey's base language instead of adding it as a translation.",
                code="translation_language_reserved",
            )
        if not BCP47_LANGUAGE_CODE_RE.match(normalized):
            raise serializers.ValidationError(
                f"{context}: '{raw_key}' is not a valid language code. "
                "Use BCP-47 codes like 'en', 'es', or 'es-MX' (not language names like 'english').",
                code="translation_language_invalid",
            )
        if normalized == base_language:
            raise serializers.ValidationError(
                f"{context}: '{raw_key}' matches the survey's base language ('{base_language}'), so the untranslated "
                "text already covers it. Remove this translation, or set base_language to the language the untranslated "
                "text is written in.",
                code="translation_language_matches_base",
            )
        return normalized

    def validate_base_language(self, value: Any) -> str:
        """Ensure base_language is a canonical BCP-47-ish code."""
        if value is None or (isinstance(value, str) and not value.strip()):
            return DEFAULT_BASE_LANGUAGE
        if not isinstance(value, str):
            raise serializers.ValidationError("base_language must be a string.")
        normalized = _normalize_language_code(value)
        if normalized in REJECTED_TRANSLATION_KEYS:
            raise serializers.ValidationError(
                f"'{value}' is not a valid language code. Use a BCP-47 code like 'en' or 'es'."
            )
        if not BCP47_LANGUAGE_CODE_RE.match(normalized):
            raise serializers.ValidationError(
                f"'{value}' is not a valid language code. Use BCP-47 codes like 'en', 'es', or 'es-MX'."
            )
        return normalized

    def validate_translations(self, value: Any) -> Optional[dict[str, dict[str, str]]]:
        """Validate survey-level translations.

        Write-strict, read-tolerant: pre-existing entries with unchanged content
        are passed through even if their language code is no longer valid, so users
        can keep saving surveys with legacy keys without losing data. The UI
        surfaces those entries with a fix-or-remove prompt.
        """
        if value is None:
            return value

        if not isinstance(value, dict):
            raise serializers.ValidationError("Translations must be an object")

        base_language = self._resolve_base_language()
        existing_translations: dict[str, Any] = {}
        if self.instance is not None:
            instance_translations = getattr(self.instance, "translations", None)
            if isinstance(instance_translations, dict):
                existing_translations = instance_translations

        cleaned_translations: dict[str, dict[str, str]] = {}
        for raw_lang_code, translation_data in value.items():
            if not isinstance(translation_data, dict):
                raise serializers.ValidationError(f"Translation for '{raw_lang_code}' must be an object")

            cleaned_translation: dict[str, str] = {}
            for field in ["name", "description", *SURVEY_APPEARANCE_HTML_FIELDS]:
                if field in translation_data:
                    if not isinstance(translation_data[field], str):
                        raise serializers.ValidationError(
                            f"Translation for '{raw_lang_code}': '{field}' must be a string"
                        )
                    if nh3.is_html(translation_data[field]):
                        cleaned_translation[field] = nh3_clean_with_allow_list(translation_data[field])
                    else:
                        cleaned_translation[field] = translation_data[field]

            if not cleaned_translation:
                continue

            # Grandfather pre-existing keys: surveys saved before this validation keep saving, even when
            # their content is edited. New bad keys are still rejected below. The dashboard surfaces
            # these under "Legacy translation keys" so owners can clean up at their pace.
            if raw_lang_code in existing_translations:
                cleaned_translations[raw_lang_code] = cleaned_translation
                continue

            normalized_key = self._validate_translation_language_key(
                raw_lang_code, base_language, context="Survey translation"
            )
            # Detect collisions across normalization (e.g., legacy "EN" + new "en" both targeting "en").
            if any(_normalize_language_code(existing_key) == normalized_key for existing_key in cleaned_translations):
                raise serializers.ValidationError(
                    f"Survey translation: '{raw_lang_code}' collides with another translation for '{normalized_key}'."
                )
            cleaned_translations[normalized_key] = cleaned_translation

        return cleaned_translations

    def _validate_question_translations(
        self,
        translations_dict: Any,
        question_index: int,
        base_language: Optional[str] = None,
        existing_question_translations: Optional[dict[str, Any]] = None,
    ) -> dict[str, dict[str, Any]]:
        """Validate and sanitize translations for a single question.

        Write-strict, read-tolerant: pre-existing entries with unchanged content
        are passed through even if their language code is no longer valid.
        """
        # Use question_index + 1 for user-facing error messages
        question_num = question_index + 1

        if not isinstance(translations_dict, dict):
            raise serializers.ValidationError(f"Question {question_num}: translations must be an object")

        resolved_base_language = base_language or self._resolve_base_language()
        existing = existing_question_translations if isinstance(existing_question_translations, dict) else {}

        cleaned_translations: dict[str, dict[str, Any]] = {}

        for raw_lang_code, translation_data in translations_dict.items():
            if not isinstance(translation_data, dict):
                raise serializers.ValidationError(
                    f"Question {question_num}: Translation for '{raw_lang_code}' must be an object"
                )

            cleaned_translation: dict[str, Any] = {}

            # Validate and sanitize all translatable fields
            for field in ["question", "description", "buttonText", "lowerBoundLabel", "upperBoundLabel"]:
                if field in translation_data:
                    if not isinstance(translation_data[field], str):
                        raise serializers.ValidationError(
                            f"Question {question_num}: Translation '{raw_lang_code}' field '{field}' must be a string"
                        )
                    if nh3.is_html(translation_data[field]):
                        cleaned_translation[field] = nh3_clean_with_allow_list(translation_data[field])
                    else:
                        cleaned_translation[field] = translation_data[field]

            # Empty link is treated as absent rather than rejected, mirroring the base question.
            link = translation_data.get("link")
            if link:
                if not isinstance(link, str):
                    raise serializers.ValidationError(
                        f"Question {question_num}: Translation '{raw_lang_code}' field 'link' must be a string"
                    )
                cleaned_translation["link"] = self._validate_and_sanitize_link(link)

            # Validate and sanitize choices array
            if "choices" in translation_data:
                if not isinstance(translation_data["choices"], list):
                    raise serializers.ValidationError(
                        f"Question {question_num}: Translation '{raw_lang_code}' field 'choices' must be a list of strings"
                    )
                cleaned_translation["choices"] = self._validate_and_sanitize_choices(translation_data["choices"])

            if not cleaned_translation:
                continue

            # Grandfather pre-existing keys so edits to legacy translations still save (see validate_translations).
            if raw_lang_code in existing:
                cleaned_translations[raw_lang_code] = cleaned_translation
                continue

            normalized_key = self._validate_translation_language_key(
                raw_lang_code, resolved_base_language, context=f"Question {question_num} translation"
            )
            # Detect collisions across normalization (e.g., legacy "EN" + new "en" both targeting "en").
            if any(_normalize_language_code(existing_key) == normalized_key for existing_key in cleaned_translations):
                raise serializers.ValidationError(
                    f"Question {question_num} translation: '{raw_lang_code}' collides with another translation "
                    f"for '{normalized_key}'."
                )
            cleaned_translations[normalized_key] = cleaned_translation

        return cleaned_translations

    def validate_questions(self, value):
        if value is None:
            return value

        if not isinstance(value, list):
            raise serializers.ValidationError("Questions must be a list of objects")

        base_language = self._resolve_base_language()
        existing_questions: list[dict[str, Any]] = []
        if self.instance is not None:
            existing_value = getattr(self.instance, "questions", None)
            if isinstance(existing_value, list):
                existing_questions = [q for q in existing_value if isinstance(q, dict)]

        cleaned_questions = []
        for index, raw_question in enumerate(value):
            if not isinstance(raw_question, dict):
                raise serializers.ValidationError("Questions must be a list of objects")

            cleaned_question = {**raw_question}

            question_text = raw_question.get("question")

            if not question_text:
                raise serializers.ValidationError("Question text is required")

            if not isinstance(question_text, str):
                raise serializers.ValidationError("Question text must be a string")

            # Sanitize and assign question text
            if nh3.is_html(question_text):
                cleaned_question["question"] = nh3_clean_with_allow_list(question_text)
            else:
                cleaned_question["question"] = question_text

            description = raw_question.get("description")
            if description:
                if not isinstance(description, str):
                    raise serializers.ValidationError("Question description must be a string")
                # Sanitize and assign description
                if nh3.is_html(description):
                    cleaned_question["description"] = nh3_clean_with_allow_list(description)
                else:
                    cleaned_question["description"] = description

            for field_name, error_message in [
                ("buttonText", "Question buttonText must be a string"),
                ("lowerBoundLabel", "Question lowerBoundLabel must be a string"),
                ("upperBoundLabel", "Question upperBoundLabel must be a string"),
            ]:
                field_value = raw_question.get(field_name)
                if field_value:
                    if not isinstance(field_value, str):
                        raise serializers.ValidationError(error_message)
                    if nh3.is_html(field_value):
                        cleaned_question[field_name] = nh3_clean_with_allow_list(field_value)
                    else:
                        cleaned_question[field_name] = field_value

            # Validate choices first before translation validation to provide clearer error messages
            choices = raw_question.get("choices")
            if choices:
                if not isinstance(choices, list):
                    raise serializers.ValidationError("Question choices must be a list of strings")
                cleaned_question["choices"] = self._validate_and_sanitize_choices(choices)

            description_content_type = raw_question.get("descriptionContentType")
            if description_content_type and description_content_type not in ["text", "html"]:
                raise serializers.ValidationError("Question descriptionContentType must be one of ['text', 'html']")

            # Validate and sanitize inline translations
            if "translations" in raw_question:
                existing_question_translations: dict[str, Any] = {}
                if index < len(existing_questions):
                    candidate = existing_questions[index].get("translations")
                    if isinstance(candidate, dict):
                        existing_question_translations = candidate
                cleaned_translations = self._validate_question_translations(
                    raw_question["translations"],
                    index,
                    base_language=base_language,
                    existing_question_translations=existing_question_translations,
                )

                # Validate choices array length matches if present
                original_choices = cleaned_question.get("choices")
                for lang_code, translation_data in cleaned_translations.items():
                    if "choices" in translation_data:
                        if "choices" not in cleaned_question or not isinstance(original_choices, list):
                            translation_data.pop("choices", None)
                            continue

                        translated_choices = translation_data["choices"]
                        if len(translated_choices) != len(original_choices):
                            raise serializers.ValidationError(
                                f"Question {index + 1}: Translation '{lang_code}' has {len(translated_choices)} choices "
                                f"but question has {len(original_choices)} choices. Array lengths must match to avoid partial translations."
                            )

                cleaned_question["translations"] = cleaned_translations

            link = raw_question.get("link")
            if link:
                if not isinstance(link, str):
                    raise serializers.ValidationError(f"Question {index + 1}: link must be a string")
                cleaned_question["link"] = self._validate_and_sanitize_link(link)

            # Validate validation rules for open text questions
            validation_rules = raw_question.get("validation")
            if validation_rules is not None:
                if not isinstance(validation_rules, list):
                    raise serializers.ValidationError("Question validation must be a list of validation rules")

                valid_types = ["min_length", "max_length", "email"]
                for rule in validation_rules:
                    if not isinstance(rule, dict):
                        raise serializers.ValidationError("Each validation rule must be an object")

                    rule_type = rule.get("type")
                    if rule_type not in valid_types:
                        raise serializers.ValidationError(
                            f"Validation rule type must be one of: {', '.join(valid_types)}"
                        )

                    # Validate value for length rules
                    if rule_type in ["min_length", "max_length"]:
                        rule_value = rule.get("value")
                        if rule_value is not None:
                            if not isinstance(rule_value, int) or rule_value <= 0:
                                raise serializers.ValidationError(
                                    f"Validation rule value for {rule_type} must be a positive integer"
                                )

                # Cross-validate min_length <= max_length
                min_rule = next((r for r in validation_rules if r.get("type") == "min_length"), None)
                max_rule = next((r for r in validation_rules if r.get("type") == "max_length"), None)
                if min_rule and max_rule:
                    min_val = min_rule.get("value")
                    max_val = max_rule.get("value")
                    if min_val is not None and max_val is not None and min_val > max_val:
                        raise serializers.ValidationError("Minimum length cannot be greater than maximum length")

            cleaned_questions.append(cleaned_question)

        _carry_over_question_ids(cleaned_questions, existing_questions)
        return cleaned_questions

    def validate_schedule(self, value):
        if value is not None and value not in ["once", "recurring", "always"]:
            raise serializers.ValidationError("Schedule must be one of: once, recurring, always")
        return value

    def validate(self, data: dict) -> dict:
        linked_flag_id = data.get("linked_flag_id")
        linked_flag = None
        if linked_flag_id:
            try:
                linked_flag = FeatureFlag.objects.get(pk=linked_flag_id, team_id=self.context["team_id"])
            except FeatureFlag.DoesNotExist:
                raise serializers.ValidationError("Feature Flag with this ID does not exist")

        targeting_flag_id = data.get("targeting_flag_id")
        if targeting_flag_id:
            try:
                targeting_flag = FeatureFlag.objects.get(pk=targeting_flag_id, team_id=self.context["team_id"])
            except FeatureFlag.DoesNotExist:
                raise serializers.ValidationError("Targeting Feature Flag with this ID does not exist")
            # Re-saving a survey with the flag it already owns is not an adoption.
            if self.instance is None or self.instance.targeting_flag_id != targeting_flag_id:
                assert_can_write_flag(targeting_flag, self.context["request"].user)
                assert_flag_available_for(targeting_flag, product=FLAG_OWNER_SURVEY)

        linked_insight_id = data.get("linked_insight_id")
        if linked_insight_id:
            try:
                Insight.objects.get(pk=linked_insight_id, team_id=self.context["team_id"])
            except Insight.DoesNotExist:
                raise serializers.ValidationError("Insight with this ID does not exist")

        # Validate linkedFlagVariant if provided
        conditions = data.get("conditions") or {}
        linked_flag_variant = conditions.get("linkedFlagVariant")
        if linked_flag_variant and linked_flag and linked_flag_variant != "any":
            try:
                available_variants = [variant["key"] for variant in linked_flag.variants]
            except ConfigFormatError:
                raise serializers.ValidationError(
                    "linkedFlagVariant cannot be used with this feature flag's configuration format"
                )
            if linked_flag_variant not in available_variants:
                if available_variants:
                    raise serializers.ValidationError(
                        f"Feature flag variant '{linked_flag_variant}' does not exist. Available variants: {', '.join(available_variants)}"
                    )
                else:
                    raise serializers.ValidationError(
                        f"Feature flag variant '{linked_flag_variant}' specified but the linked feature flag has no variants"
                    )
        elif linked_flag_variant and not linked_flag_id:
            if self.instance is None:
                raise serializers.ValidationError(
                    "linkedFlagVariant can only be used when a linked_flag_id is specified"
                )
            if "linked_flag_id" in data or not self.instance.linked_flag_id:
                # Deleting the flag sets linked_flag to NULL but keeps the variant, so drop it instead of blocking every save.
                data["conditions"] = {key: value for key, value in conditions.items() if key != "linkedFlagVariant"}

        if (
            self.context["request"].method == "POST"
            and Survey.objects.filter(name=data.get("name"), team__project_id=self.context["project_id"]).exists()
        ):
            raise serializers.ValidationError(
                f"There is already a survey with this name. {_free_name_hint(data['name'], self.context['project_id'])}",
                code="unique",
            )

        existing_survey: Survey | None = self.instance

        if (
            existing_survey
            and existing_survey.name != data.get("name")
            and Survey.objects.filter(name=data.get("name"), team__project_id=self.context["project_id"])
            .exclude(id=existing_survey.id)
            .exists()
        ):
            raise serializers.ValidationError(
                f"There is already another survey with this name. {_free_name_hint(data['name'], self.context['project_id'])}",
                code="unique",
            )

        if data.get("targeting_flag_filters"):
            groups = (data.get("targeting_flag_filters") or {}).get("groups") or []
            full_rollout = any(
                group.get("rollout_percentage") in [100, None] and len(group.get("properties", [])) == 0
                for group in groups
            )

            if full_rollout:
                raise serializers.ValidationError(
                    "Invalid operation: User targeting rolls out to everyone. If you want to roll out to everyone, delete this targeting",
                    code="invalid",
                )

        response_sampling_start_date = data.get("response_sampling_start_date")
        if response_sampling_start_date is not None:
            today_utc = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
            if response_sampling_start_date < today_utc:
                raise serializers.ValidationError(
                    {
                        "response_sampling_start_date": f"Response sampling start date must be today or a future date in UTC. Got {response_sampling_start_date} when current time is {today_utc}"
                    }
                )

        response_sampling_interval = data.get("response_sampling_interval")
        if response_sampling_interval is not None and response_sampling_interval <= 0:
            raise serializers.ValidationError(
                {"response_sampling_interval": "Response sampling interval must be greater than 0."}
            )

        response_sampling_limit = data.get("response_sampling_limit", 0)
        if (
            response_sampling_limit is not None
            and response_sampling_limit > 0
            and response_sampling_interval is not None
            and response_sampling_interval > 0
            and response_sampling_start_date is None
        ):
            raise serializers.ValidationError(
                {
                    "response_sampling_start_date": "Response sampling start date should be set if response_sampling_start_date is not zero."
                }
            )

        # Validate that question shuffling and branching are not used together
        # Check both incoming data and existing survey data (existing_survey is None for POST)
        appearance = data.get("appearance")
        questions = data.get("questions")

        effective_appearance = {}
        if existing_survey and existing_survey.appearance:
            effective_appearance = dict(existing_survey.appearance)
        if appearance is not None:
            effective_appearance.update(appearance)

        effective_questions = (
            questions if questions is not None else (existing_survey.questions if existing_survey else [])
        )

        shuffle_questions = effective_appearance.get("shuffleQuestions", False)

        if shuffle_questions and effective_questions:
            has_branching = any(question.get("branching") is not None for question in effective_questions)

            if has_branching:
                raise serializers.ValidationError(
                    "Question shuffling and question branching cannot be used together. "
                    "Please disable one of these features."
                )

        # Validate external survey constraints
        if data.get("type") == Survey.SurveyType.EXTERNAL_SURVEY:
            errors = {}

            # Check prohibited fields
            for field in FIELDS_NOT_APPLICABLE_TO_EXTERNAL_SURVEYS:
                if data.get(field) is not None:
                    errors[field] = f"{field} is not allowed for external surveys"

            # Check prohibited condition fields
            if data.get("conditions"):
                condition_errors = []
                conditions = data["conditions"]

                # Check individual condition fields
                for field in CONDITION_FIELDS_NOT_APPLICABLE_TO_EXTERNAL_SURVEYS:
                    if field in conditions and conditions[field] is not None:
                        condition_errors.append(field)

                # Check actions/events if they have values
                for field in ["actions", "events"]:
                    if field in conditions and isinstance(conditions[field], dict):
                        values = conditions[field].get("values", [])
                        if values:
                            condition_errors.append(field)

                if condition_errors:
                    errors["conditions"] = (
                        f"The following condition fields are not allowed for external surveys: {', '.join(condition_errors)}"
                    )

            # Check prohibited appearance fields
            if "appearance" in data and data["appearance"] and "surveyPopupDelaySeconds" in data["appearance"]:
                if data["appearance"]["surveyPopupDelaySeconds"] is not None:
                    errors["appearance"] = "surveyPopupDelaySeconds is not allowed for external surveys"

            if errors:
                raise serializers.ValidationError(errors)

        # Cross-field: base_language must not collide with any existing translation key.
        # validate_translations already covers the "translations in payload" case; this catches partial
        # updates where only base_language is sent (otherwise get_survey_api_translations would silently
        # drop the matching translation from the SDK payload, making it unreachable with no warning).
        incoming_base_language = data.get("base_language")
        normalized_base = _normalize_language_code(incoming_base_language) if incoming_base_language else None
        if (
            normalized_base
            and self.instance is not None
            and normalized_base != _normalize_language_code(self.instance.base_language or DEFAULT_BASE_LANGUAGE)
        ):
            existing_keys = list(self.instance.translations or {}) if "translations" not in data else []
            if "questions" not in data:
                for question in self.instance.questions or []:
                    if isinstance(question, dict) and isinstance(question.get("translations"), dict):
                        existing_keys.extend(question["translations"])
            for existing_key in existing_keys:
                if isinstance(existing_key, str) and _normalize_language_code(existing_key) == normalized_base:
                    raise serializers.ValidationError(
                        {
                            "base_language": (
                                f"'{incoming_base_language}' already exists as a translation key on this survey. "
                                "Remove the translation first, or pick a different base language."
                            )
                        },
                        code="translation_language_matches_base",
                    )

        self._reconcile_schedule_with_iterations(data)
        return data

    def _reconcile_schedule_with_iterations(self, validated_data: dict) -> None:
        # The edit form reads `schedule` while update_survey_iteration reads the iteration columns,
        # so the two must agree or the survey repeats while presenting itself as one-shot.
        if "repeat_until_stopped" in validated_data and validated_data["repeat_until_stopped"] is None:
            validated_data["repeat_until_stopped"] = False
        schedule = validated_data.get("schedule")
        if (
            schedule is None
            and (validated_data.get("iteration_count") or validated_data.get("repeat_until_stopped"))
            and validated_data.get("iteration_frequency_days")
        ):
            # Iteration fields alone have always configured repeats, so keep the caller's values.
            validated_data["schedule"] = Survey.Schedule.RECURRING
        elif "schedule" in validated_data and schedule != Survey.Schedule.RECURRING:
            # An explicit null counts as non-recurring: the edit form reads it as "Once".
            validated_data["iteration_count"] = None
            validated_data["iteration_frequency_days"] = None
            validated_data["repeat_until_stopped"] = False
            return

        if validated_data.get("repeat_until_stopped"):
            validated_data["iteration_count"] = None
            validated_data["schedule"] = Survey.Schedule.RECURRING
        elif validated_data.get("iteration_count") is not None:
            # Any explicit count, including 0 (repeats off), replaces an open-ended schedule.
            validated_data["repeat_until_stopped"] = False
        elif "repeat_until_stopped" in validated_data and self._ends_open_ended_schedule_without_a_count(
            validated_data
        ):
            raise serializers.ValidationError(
                {"repeat_until_stopped": "Set iteration_count to give a recurring schedule a final repeat."}
            )

        if self._effective(validated_data, "repeat_until_stopped") and not self._effective(
            validated_data, "iteration_frequency_days"
        ):
            raise serializers.ValidationError(
                {"iteration_frequency_days": "Set a number of days between repeats to repeat until stopped."}
            )

    def _effective(self, validated_data: dict, field: str) -> Any:
        if field in validated_data:
            return validated_data[field]
        return getattr(self.instance, field, None)

    def _ends_open_ended_schedule_without_a_count(self, validated_data: dict) -> bool:
        if self.instance is None or not self.instance.repeat_until_stopped:
            return False
        return (
            self._effective(validated_data, "schedule") == Survey.Schedule.RECURRING
            and not self.instance.iteration_count
        )

    def create(self, validated_data: dict[str, Any]) -> Survey:
        if "remove_targeting_flag" in validated_data:
            validated_data.pop("remove_targeting_flag")

        team = Team.objects.get(id=self.context["team_id"])
        validated_data["team_id"] = team.id
        validated_data["appearance"] = {
            **thank_you_screen_defaults(team),
            **(validated_data.get("appearance") or {}),
        }
        if validated_data.get("targeting_flag_id"):
            # Attaching an existing flag takes write control of it: its active state is later
            # synced to the survey's lifecycle (start/stop/archive). Require feature_flag:write
            # so survey:write alone can't point a survey at an arbitrary flag and toggle it.
            assert_feature_flag_write_scope(
                self.context["request"],
                action="survey.create.targeting_flag_id",
                resource_scope="survey:write",
                team_id=self.context["team_id"],
                feature_flag_id=validated_data["targeting_flag_id"],
            )
            validated_data["targeting_flag_minted"] = False
        # The survey row and its flags are one unit. A flag write can fail after the row is saved,
        # which would leave a survey with no targeting or internal flag and no way to retry, so keep
        # the whole create in one block. A create only mints flags.
        # `_create_or_update_targeting_flag` turns a gated mint into a 400 and rolls back its
        # change request in a savepoint, so `gated_atomic` has nothing to restore here.
        with transaction.atomic():
            minted_targeting_flag = None
            if validated_data.get("targeting_flag_filters"):
                assert_feature_flag_write_scope(
                    self.context["request"],
                    action="survey.create",
                    resource_scope="survey:write",
                    team_id=self.context["team_id"],
                )
                minted_targeting_flag = self._create_or_update_targeting_flag(
                    None, validated_data["targeting_flag_filters"], validated_data["name"]
                )
                validated_data["targeting_flag_id"] = minted_targeting_flag.id
                validated_data["targeting_flag_minted"] = True
                validated_data.pop("targeting_flag_filters")

            if "targeting_flag_filters" in validated_data:
                validated_data.pop("targeting_flag_filters")

            validated_data["created_by"] = self.context["request"].user
            instance = super().create(validated_data)
            # An attached flag keeps its owner's state until the survey's next update, but a flag minted
            # here exists only for this survey and must match a survey created already running.
            if minted_targeting_flag is not None:
                sync_survey_flags_active_state(instance, self.context["request"].user, request=self.context["request"])
            self._add_user_survey_interacted_filters(instance)
            self._associate_actions(instance, validated_data.get("conditions"))
            self._add_internal_response_sampling_filters(instance)

        log_activity(
            organization_id=team.organization_id,
            team_id=self.context["team_id"],
            user=self.context["request"].user,
            was_impersonated=is_impersonated(self.context["request"]),
            item_id=instance.id,
            scope="Survey",
            activity="created",
            detail=Detail(name=instance.name),
        )

        return instance

    def update(self, instance: Survey, validated_data: dict[str, Any]) -> Survey:
        before_update = Survey.objects.get(pk=instance.pk)
        user = self.context["request"].user
        changes = []

        if validated_data.get("targeting_flag_id"):
            # Re-pointing the survey at an existing flag takes write control of it (the
            # lifecycle sync below can toggle its active state), so require feature_flag:write.
            assert_feature_flag_write_scope(
                self.context["request"],
                action="survey.update.targeting_flag_id",
                resource_scope="survey:write",
                team_id=self.context["team_id"],
                feature_flag_id=validated_data["targeting_flag_id"],
            )
            if validated_data["targeting_flag_id"] != instance.targeting_flag_id:
                validated_data["targeting_flag_minted"] = False

        # Validate before any flag write. A flag minted below commits with the block, so a
        # rejection after it would leave an active flag that no survey links.
        iteration_count = validated_data.get("iteration_count", None)
        if (
            instance.current_iteration is not None
            and iteration_count is not None
            and instance.current_iteration > iteration_count > 0
        ):
            raise serializers.ValidationError(
                f"Cannot change survey recurrence to {iteration_count}, should be at least {instance.current_iteration}"
            )

        # One PATCH can remove the existing targeting flag and ask for new filters. The gate can
        # reject the replacement, so the delete and the write stay in one block. Without it a
        # rejected change leaves the survey with no targeting flag at all. The survey row and
        # its internal flags join the block, so a gate refusing an internal flag cannot leave
        # the edits saved behind a 400.
        with gated_atomic():
            lock_survey_flags(instance, user)
            if validated_data.get("remove_targeting_flag"):
                if instance.targeting_flag:
                    assert_feature_flag_write_scope(
                        self.context["request"],
                        action="survey.update.remove_targeting_flag",
                        resource_scope="survey:write",
                        team_id=self.context["team_id"],
                        feature_flag_id=instance.targeting_flag_id,
                    )
                    assert_can_write_targeting_flag(instance, user)
                    # Manually delete the flag and log the change
                    # The `changes_between` method won't catch this because the flag (and underlying ForeignKey relationship)
                    # will have been deleted by the time the `changes_between` method is called, so we need to log the change manually
                    changes.append(
                        Change(type="Survey", field="targeting_flag", action="deleted", before=instance.targeting_flag)
                    )
                    instance.targeting_flag.delete()
                    validated_data["targeting_flag_id"] = None
                    validated_data["targeting_flag_minted"] = None
                validated_data.pop("remove_targeting_flag")

                # make sure instance.targeting_flag is gone
                instance.refresh_from_db()

            # if the target flag filters come back with data, update the targeting feature flag if there is one, otherwise create a new one
            if validated_data.get("targeting_flag_filters"):
                assert_feature_flag_write_scope(
                    self.context["request"],
                    action="survey.update.targeting_flag_filters",
                    resource_scope="survey:write",
                    team_id=self.context["team_id"],
                    feature_flag_id=instance.targeting_flag_id,
                )
                new_filters = validated_data["targeting_flag_filters"]
                if instance.targeting_flag:
                    existing_targeting_flag = instance.targeting_flag
                    assert_can_write_targeting_flag(instance, user)
                    existing_targeting_flag_filters = existing_targeting_flag.filters
                    serialized_data_filters = {
                        **existing_targeting_flag_filters,
                        **new_filters,
                    }
                    # Log the existing filter change
                    # The `changes_between` method won't catch this because the flag (and underlying ForeignKey relationship)
                    # will have been deleted by the time the `changes_between` method is called, so we need to log the change manually
                    changes.append(
                        Change(
                            type="Survey",
                            field="targeting_flag_filters",
                            action="changed",
                            before=existing_targeting_flag_filters,
                            after=new_filters,
                        )
                    )
                    self._create_or_update_targeting_flag(instance.targeting_flag, serialized_data_filters)
                else:
                    new_flag = self._create_or_update_targeting_flag(
                        None, new_filters, instance.name, bool(instance.start_date)
                    )
                    # Log the new filter change
                    # The `changes_between` method won't catch this because the flag (and underlying ForeignKey relationship)
                    # will have been deleted by the time the `changes_between` method is called, so we need to log the change manually
                    changes.append(
                        Change(type="Survey", field="targeting_flag_filters", action="created", after=new_filters)
                    )
                    validated_data["targeting_flag_id"] = new_flag.id
                    validated_data["targeting_flag_minted"] = True
                validated_data.pop("targeting_flag_filters")

            instance = super().update(instance, validated_data)

            team = Team.objects.get(id=self.context["team_id"])
            # `changes_between` will not catch changes to the ForeignKey relationships
            # so it's useful for any changes to the Survey model itself, but not for the related models
            non_foreign_table_relation_changes = changes_between(
                "Survey",
                previous=before_update,
                current=instance,
            )
            changes.extend(non_foreign_table_relation_changes)

            # Intentionally NOT gated on feature_flag:write: this only syncs the active state of
            # the survey's OWN dedicated targeting flag to the survey's running state (start/stop/
            # archive), which survey:write already controls. The flag's definition (its filters)
            # can only be set via the gated targeting_flag_filters path. Enforcement covers
            # definition writes, not this lifecycle mirror.
            sync_survey_flags_active_state(instance, self.context["request"].user, request=self.context["request"])

            self._add_user_survey_interacted_filters(instance)
            if "conditions" in validated_data:
                self._associate_actions(instance, validated_data["conditions"])
            self._add_internal_response_sampling_filters(instance)

        log_activity(
            organization_id=team.organization_id,
            team_id=self.context["team_id"],
            user=self.context["request"].user,
            was_impersonated=is_impersonated(self.context["request"]),
            item_id=instance.id,
            scope="Survey",
            activity="updated",
            detail=Detail(changes=changes, name=instance.name),
        )

        # Report survey events based on start_date and end_date changes

        properties = {
            "name": instance.name,
            "id": instance.id,
            "survey_type": instance.type,
            "question_types": [question.get("type") for question in instance.questions] if instance.questions else [],
            "created_at": instance.created_at,
            "start_date": instance.start_date,
            "end_date": instance.end_date,
        }
        if before_update.start_date is None and instance.start_date is not None:
            report_user_action(
                user,
                "survey launched",
                properties,
                team=team,
                request=self.context["request"],
            )
        elif before_update.end_date is None and instance.end_date is not None:
            report_user_action(
                user,
                "survey stopped",
                properties,
                team=team,
                request=self.context["request"],
            )
        elif before_update.start_date is not None and before_update.end_date is not None and instance.end_date is None:
            report_user_action(
                user,
                "survey resumed",
                properties,
                team=team,
                request=self.context["request"],
            )
        return instance

    def _add_internal_response_sampling_filters(self, instance: Survey):
        if instance.response_sampling_daily_limits is None:
            return
        if instance.internal_response_sampling_flag is not None:
            return

        sampling_filters = {
            "groups": [
                {
                    "variant": "",
                    "rollout_percentage": 100,
                    "properties": [],
                }
            ]
        }

        instance.internal_response_sampling_flag = self._create_or_update_targeting_flag(
            None, sampling_filters, instance.name, bool(instance.start_date), flag_name_suffix="-sampling"
        )
        instance.save()

    def _associate_actions(self, instance: Survey, conditions):
        if conditions is None:
            instance.actions.clear()
            return

        actions = conditions.get("actions")
        if actions is None:
            instance.actions.clear()
            return

        values = actions.get("values")
        if values is None or len(values) == 0:
            instance.actions.clear()
            return

        action_ids = (value.get("id") for value in values)

        instance.actions.set(existing_action_ids(project_id=self.context["project_id"], action_ids=action_ids))
        instance.save()

    def _add_user_survey_interacted_filters(self, instance: Survey) -> None:
        should_flag_be_active = survey_flags_should_be_active(instance)

        survey_key = f"{instance.id}"
        if (instance.iteration_count or 0) > 0 or instance.repeats_on_schedule:
            survey_key = f"{instance.id}/{instance.current_iteration or 1}"

        user_submitted_dismissed_filter = {"groups": build_internal_targeting_groups(survey_key, instance.conditions)}

        if instance.internal_targeting_flag:
            existing_targeting_flag = instance.internal_targeting_flag
            # Note: new filters must come LAST to overwrite old iteration-unaware properties
            serialized_data_filters = {**existing_targeting_flag.filters, **user_submitted_dismissed_filter}

            internal_targeting_flag = self._create_or_update_targeting_flag(
                instance.internal_targeting_flag, serialized_data_filters, flag_name_suffix="-custom"
            )
            instance.internal_targeting_flag_id = internal_targeting_flag.id

            instance.save()
        else:
            new_flag = self._create_or_update_targeting_flag(
                None,
                user_submitted_dismissed_filter,
                instance.name,
                should_flag_be_active,
                flag_name_suffix="-custom",
            )
            instance.internal_targeting_flag_id = new_flag.id
            instance.save()

    def _create_or_update_targeting_flag(
        self, existing_flag=None, filters=None, name=None, active=False, flag_name_suffix=None
    ):
        request = self.context["request"]
        team = self.context["get_team"]()
        with create_flag_with_survey_errors():
            # Ensure the request method is set correctly for validation. The facade passes a
            # real request through as-is, so it does not set the method.
            if existing_flag:
                request.method = "PATCH"
                return update_flag(
                    existing_flag,
                    {"filters": filters},
                    team=team,
                    user=request.user,
                    request=request,
                    serializer_context=self.context,
                )
            else:
                request.method = "POST"
                random_id = generate("1234567890abcdef", 10)
                feature_flag_key = slugify(f"{SURVEY_TARGETING_FLAG_PREFIX}{random_id}{flag_name_suffix or ''}")
                # An approved change request replays only the flag write. The survey that links the
                # flag is not part of it, so approval would create an orphan flag and no survey.
                # Refuse the write instead, and let the savepoint take the change request with it.
                try:
                    with transaction.atomic():
                        return create_flag(
                            {
                                "key": feature_flag_key,
                                "name": f"Targeting flag for survey {name}",
                                "filters": filters,
                                "active": active,
                                "creation_context": "surveys",
                            },
                            team=team,
                            user=request.user,
                            request=request,
                            serializer_context=self.context,
                            owner=FLAG_OWNER_SURVEY,
                        )
                except ApprovalRequired:
                    raise serializers.ValidationError(
                        "A feature flag approval policy covers the flag this survey needs, so the survey "
                        "can't be saved. Ask someone who can bypass the policy to save it."
                    )


class SurveySerializerCreateUpdateOnlySchema(SurveySerializerCreateUpdateOnly):
    linked_flag_id = serializers.IntegerField(
        required=False,
        write_only=True,
        allow_null=True,
        help_text="The feature flag linked to this survey.",
    )
    targeting_flag_id = serializers.IntegerField(
        required=False,
        write_only=True,
        help_text="An existing targeting flag to use for this survey.",
    )
    targeting_flag_filters = FeatureFlagFiltersSchemaSerializer(  # type: ignore[assignment]
        required=False,
        write_only=True,
        allow_null=True,
        help_text="Target specific users based on their properties. Example: {groups: [{properties: [{key: 'email', value: ['@company.com'], operator: 'icontains'}], rollout_percentage: 100}]}",
    )
    remove_targeting_flag = serializers.BooleanField(
        required=False,
        write_only=True,
        allow_null=True,
        help_text="Set to true to completely remove all targeting filters from the survey, making it visible to all users (subject to other display conditions like URL matching).",
    )
    questions = SurveyQuestionsSchemaField(
        child=serializers.DictField(),
        required=False,
        allow_null=True,
        help_text=Survey._meta.get_field("questions").help_text,
    )
    appearance = SurveyAppearanceSchemaSerializer(
        required=False,
        allow_null=True,
        help_text="Survey appearance customization.",
    )
    conditions = SurveyConditionsSchemaSerializer(
        required=False,
        allow_null=True,
        help_text="Display and targeting conditions for the survey.",
    )
    schedule = serializers.ChoiceField(  # type: ignore[assignment]
        choices=Survey.Schedule.choices,
        required=False,
        allow_null=True,
        help_text=(
            "Survey scheduling behavior: 'once' = show once per user (default), "
            "'recurring' = repeat every iteration_frequency_days, either iteration_count times or until stopped "
            "(repeat_until_stopped), "
            "'always' = show every time conditions are met (mainly for widget surveys)"
        ),
    )
    responses_limit = serializers.IntegerField(
        required=False,
        allow_null=True,
        help_text="The maximum number of responses before automatically stopping the survey.",
    )
    iteration_count = serializers.IntegerField(
        required=False,
        allow_null=True,
        max_value=MAX_ITERATION_COUNT,
        min_value=1,
        help_text="For a recurring schedule, this field specifies the number of times the survey should be shown to the user. Use 1 for 'once every X days', higher numbers for multiple repetitions. Works together with iteration_frequency_days to determine the overall survey schedule. Setting it turns repeat_until_stopped off; sending repeat_until_stopped=true clears it.",
    )
    iteration_frequency_days = serializers.IntegerField(
        required=False,
        allow_null=True,
        min_value=1,
        max_value=MAX_ITERATION_FREQUENCY_DAYS,
        help_text="For a recurring schedule, this field specifies the interval in days between each survey instance shown to the user, used alongside iteration_count for precise scheduling.",
    )
    enable_partial_responses = serializers.BooleanField(
        required=False,
        allow_null=True,
        help_text="When at least one question is answered, the response is stored (true). The response is stored when all questions are answered (false).",
    )

    class Meta(SurveySerializerCreateUpdateOnly.Meta):
        extra_kwargs = {
            "name": {
                "help_text": (
                    "Survey name. Anyone can read it. In-app surveys send it to every visitor's browser "
                    "alongside the questions and appearance text, and a hosted survey shows it on its public "
                    "page. Keep customer names and other private details out of it."
                ),
                "min_length": 1,
            },
            "description": {
                "help_text": (
                    "Survey description. Internal only: unlike the name and questions, it is never delivered "
                    "to visitors."
                )
            },
            "type": {"help_text": "Survey type."},
            "start_date": {
                "help_text": "Setting this will launch the survey immediately. Don't add a start_date unless explicitly requested to do so."
            },
            "end_date": {
                "help_text": "When the survey stopped being shown to users. Setting this will complete the survey."
            },
            "archived": {"help_text": "Archive state for the survey."},
        }


class UUIDInFilter(django_filters.BaseInFilter, django_filters.UUIDFilter):
    pass


class SurveyFilterSet(FilterSet):
    ids = UUIDInFilter(
        field_name="id",
        label="Filter to a comma-separated list of survey IDs. IDs that don't exist are silently omitted rather than erroring.",
    )
    created_by = django_filters.NumberFilter(
        field_name="created_by_id",
        label="Filter surveys by the ID of the user who created them.",
    )
    linked_flag_id = django_filters.NumberFilter(
        field_name="linked_flag_id",
        label="Filter surveys by the ID of the feature flag they are linked to.",
    )
    status = django_filters.ChoiceFilter(
        choices=[("draft", "Draft"), ("running", "Running"), ("complete", "Complete")],
        method="filter_status",
        label="Filter surveys by their current status.",
    )

    def filter_status(self, queryset: QuerySet, _name: str, value: str) -> QuerySet:
        if value == "draft":
            return queryset.filter(start_date__isnull=True)
        if value == "running":
            return queryset.filter(start_date__isnull=False, end_date__isnull=True)
        if value == "complete":
            return queryset.filter(end_date__isnull=False)
        return queryset

    class Meta:
        model = Survey
        fields = ["archived", "type"]


@extend_schema_view(
    create=extend_schema(request=SurveySerializerCreateUpdateOnlySchema),
    update=extend_schema(request=SurveySerializerCreateUpdateOnlySchema),
    partial_update=extend_schema(request=SurveySerializerCreateUpdateOnlySchema),
    list=extend_schema(
        parameters=[
            OpenApiParameter(
                name="search",
                type=OpenApiTypes.STR,
                description="Match against survey `name` and `description`. Returns exact (case-insensitive substring) matches only; if no exact match exists, returns similar (fuzzy trigram — typos, prefix-as-you-type) matches instead. Each result's `search_match_type` is `exact` or `similar`.",
            ),
        ],
    ),
)
class SurveyViewSet(ApprovalHandlingMixin, TeamAndOrgViewSetMixin, AccessControlViewSetMixin, viewsets.ModelViewSet):
    scope_object = "survey"
    queryset = Survey.objects.select_related(
        "linked_flag", "linked_insight", "targeting_flag", "internal_targeting_flag"
    ).all()
    filter_backends = [DjangoFilterBackend]
    filterset_class = SurveyFilterSet

    def get_serializer_class(self) -> type[serializers.Serializer]:
        if self.request.method in ("POST", "PUT", "PATCH"):
            return SurveySerializerCreateUpdateOnly
        return SurveySerializer

    def safely_get_queryset(self, queryset):
        queryset = queryset.exclude(product_tour__isnull=False)
        if self.action == "list":
            search = self.request.GET.get("search")
            if search:
                if len(search) > MAX_SEARCH_LENGTH:
                    raise serializers.ValidationError(
                        {"search": f"Search query must be {MAX_SEARCH_LENGTH} characters or fewer."}
                    )
                # Search applies its own relevance ordering — don't override it.
                queryset = self._apply_search(queryset, search)
            else:
                # Newest first — stable order for pagination and surfaces recent surveys first in pickers.
                queryset = queryset.order_by("-created_at")
        return queryset

    def filter_queryset(self, queryset: QuerySet) -> QuerySet:
        return drop_similar_when_exact_exists(super().filter_queryset(queryset))

    @tracer.start_as_current_span("SurveyViewSet.list")
    def list(self, request: request.Request, *args: Any, **kwargs: Any) -> Response:
        response = super().list(request, *args, **kwargs)
        if request.query_params.get("search"):
            data = response.data if isinstance(response.data, dict) else {}
            results_len = data.get("count", len(data.get("results", [])))
            span = trace.get_current_span()
            span.set_attribute("survey.search.result_count", results_len)
            span.set_attribute("survey.search.empty", results_len == 0)
        return response

    @staticmethod
    @tracer.start_as_current_span("SurveyViewSet._apply_search")
    def _apply_search(queryset: QuerySet, search: str) -> QuerySet:
        return apply_trigram_search(
            queryset,
            search,
            span_prefix="survey.search",
            fields=(NAME_FIELD, DESCRIPTION_FIELD),
            tiebreakers=("name",),
        )

    def destroy(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        instance = self.get_object()
        delete_survey_flags(instance, request=request, user=request.user, action="survey.destroy", scope="survey:write")

        log_activity(
            organization_id=self.organization.id,
            team_id=self.team_id,
            user=cast(User, self.request.user),
            was_impersonated=is_impersonated(request),
            item_id=instance.id,
            scope="Survey",
            activity="deleted",
            detail=Detail(name=instance.name),
        )

        return super().destroy(request, *args, **kwargs)

    @extend_schema(
        operation_id="surveys_launch",
        description=(
            "Launch a survey by setting `start_date` to the current time. No-op if the survey is already launched "
            "(start_date set in the past) — returns the existing state unchanged. Does not affect archived surveys "
            "or surveys with an end_date in the past; unarchive or extend the end_date first."
        ),
        request=None,
        responses={200: SurveySerializer},
    )
    @action(methods=["POST"], detail=True, required_scopes=["survey:write"])
    def launch(self, request: request.Request, **kwargs: Any) -> Response:
        survey = self.get_object()
        now = datetime.now(UTC)
        if survey.archived:
            raise exceptions.ValidationError("Cannot launch an archived survey. Unarchive it first.")
        if survey.end_date and survey.end_date <= now:
            raise exceptions.ValidationError(
                "Cannot launch a survey with end_date in the past. Extend the end_date first."
            )
        if survey.start_date and survey.start_date <= now:
            # Already launched: keep start_date, but repair flags that a direct start_date write left inactive.
            sync_survey_flags_active_state(survey, cast(User, request.user), request=request)
            return Response(SurveySerializer(survey, context=self.get_serializer_context()).data)

        previous_start = survey.start_date
        survey.start_date = now
        with transaction.atomic():
            lock_survey_flags(survey, cast(User, request.user))
            survey.save(update_fields=["start_date", *ITERATION_SCHEDULE_FIELDS])
            sync_survey_flags_active_state(survey, cast(User, request.user), request=request)

        log_activity(
            organization_id=self.organization.id,
            team_id=self.team_id,
            user=cast(User, self.request.user),
            was_impersonated=is_impersonated(request),
            item_id=survey.id,
            scope="Survey",
            activity="launched",
            detail=Detail(
                name=survey.name,
                changes=[
                    Change(
                        type="Survey",
                        action="changed",
                        field="start_date",
                        before=previous_start,
                        after=survey.start_date,
                    )
                ],
            ),
        )

        return Response(SurveySerializer(survey, context=self.get_serializer_context()).data)

    @extend_schema(
        operation_id="surveys_stop",
        description=(
            "Stop a survey by setting `end_date` to the current time. No new responses are accepted after this; "
            "existing responses remain available. No-op if the survey already has an end_date in the past."
        ),
        request=None,
        responses={200: SurveySerializer},
    )
    @action(methods=["POST"], detail=True, required_scopes=["survey:write"])
    def stop(self, request: request.Request, **kwargs: Any) -> Response:
        survey = self.get_object()
        now = datetime.now(UTC)
        if survey.archived:
            raise exceptions.ValidationError("Cannot stop an archived survey. Unarchive it first if needed.")
        if survey.end_date and survey.end_date <= now:
            sync_survey_flags_active_state(survey, cast(User, request.user), request=request)
            return Response(SurveySerializer(survey, context=self.get_serializer_context()).data)

        previous_end = survey.end_date
        survey.end_date = now
        with transaction.atomic():
            lock_survey_flags(survey, cast(User, request.user))
            survey.save(update_fields=["end_date"])
            sync_survey_flags_active_state(survey, cast(User, request.user), request=request)

        log_activity(
            organization_id=self.organization.id,
            team_id=self.team_id,
            user=cast(User, self.request.user),
            was_impersonated=is_impersonated(request),
            item_id=survey.id,
            scope="Survey",
            activity="stopped",
            detail=Detail(
                name=survey.name,
                changes=[
                    Change(
                        type="Survey",
                        action="changed",
                        field="end_date",
                        before=previous_end,
                        after=survey.end_date,
                    )
                ],
            ),
        )

        return Response(SurveySerializer(survey, context=self.get_serializer_context()).data)

    @action(methods=["GET"], detail=False, required_scopes=["survey:read"])
    def responses_count(self, request: request.Request, **kwargs):
        """Get response counts for all surveys.

        Args:
            exclude_archived: Optional boolean to exclude archived responses (default: false, includes archived)
            survey_ids: Optional comma-separated list of survey IDs to filter by

        Returns:
            Dictionary mapping survey IDs to response counts
        """
        exclude_archived = request.query_params.get("exclude_archived", "false").lower() == "true"
        survey_ids_param = request.query_params.get("survey_ids") or ""
        survey_ids = [survey_id.strip() for survey_id in survey_ids_param.split(",") if survey_id.strip()]

        counts = get_survey_responses_count(team=self.team, exclude_archived=exclude_archived, survey_ids=survey_ids)
        return Response(counts)

    def _validate_and_parse_dates(self, date_from: str | None, date_to: str | None) -> StatsWindow:
        try:
            return validate_and_parse_dates(date_from, date_to, self.team)
        except ValueError as exc:
            raise exceptions.ValidationError(str(exc)) from exc

    def _process_survey_results(
        self, results: builtins.list[tuple[str, int, int, datetime | None, datetime | None]]
    ) -> SurveyStats:
        return process_survey_results(results)

    def _calculate_rates(self, stats: SurveyStats) -> SurveyRates:
        return calculate_rates(stats)

    def _get_survey_stats(
        self, date_from: str | None, date_to: str | None, survey_id: str | None = None, exclude_archived: bool = False
    ) -> dict:
        """Get survey statistics from ClickHouse.

        Args:
            date_from: Optional ISO timestamp or relative date (e.g. -7d) for start date with timezone info
            date_to: Optional ISO timestamp or relative date for end date with timezone info
            survey_id: Optional survey ID to filter for. If None, gets stats for all surveys.
            exclude_archived: If True, exclude archived responses. Defaults to False (includes archived).

        Returns:
            Dictionary containing survey statistics and rates
        """
        # Shared helper raises ValueError for bad dates; surface it as a REST 400 here.
        try:
            return get_survey_stats(
                team_id=self.team_id,
                date_from=date_from,
                date_to=date_to,
                survey_id=survey_id,
                exclude_archived=exclude_archived,
            )
        except ValueError as exc:
            raise exceptions.ValidationError(str(exc)) from exc

    @extend_schema(
        parameters=[
            OpenApiParameter(
                "date_from",
                OpenApiTypes.STR,
                required=False,
                description="Optional start date: an ISO 8601 timestamp (e.g. 2024-01-01T00:00:00Z) or a relative date such as -7d, -24h or -1m",
            ),
            OpenApiParameter(
                "date_to",
                OpenApiTypes.STR,
                required=False,
                description="Optional end date: an ISO 8601 timestamp (e.g. 2024-01-31T23:59:59Z) or a relative date such as -1d",
            ),
            OpenApiParameter(
                "include_per_question_stats",
                OpenApiTypes.BOOL,
                required=False,
                description=(
                    "When true, also return per-question response counts and answer distributions. "
                    "Adds one extra HogQL query per question, so leave off unless you need the breakdown."
                ),
            ),
        ],
        responses={
            200: inline_serializer(
                name="SurveyStatsResponse",
                fields={
                    "survey_id": serializers.CharField(help_text="The survey ID these stats belong to."),
                    "start_date": serializers.DateTimeField(
                        allow_null=True, help_text="When the survey started collecting responses."
                    ),
                    "end_date": serializers.DateTimeField(
                        allow_null=True, help_text="When the survey stopped collecting responses."
                    ),
                    "stats": serializers.DictField(
                        help_text="Event counts keyed by event name (survey shown, survey dismissed, survey sent)."
                    ),
                    "rates": serializers.DictField(help_text="Calculated response and dismissal rates."),
                    "per_question_stats": serializers.ListField(
                        required=False,
                        help_text=(
                            "Per-question response counts and distributions. Only present when "
                            "include_per_question_stats=true was passed. For rating questions includes `average`; "
                            "for choice/rating questions `distribution` maps answer value to count; for open "
                            "questions `distribution` is empty (use surveys-responses-list to read free-text)."
                        ),
                    ),
                },
            )
        },
    )
    @action(methods=["GET"], detail=True, url_path="stats", required_scopes=["survey:read"])
    def survey_stats(self, request: request.Request, **kwargs) -> Response:
        """Get survey response statistics for a specific survey.

        Args:
            date_from: Optional ISO timestamp (e.g. 2024-01-01T00:00:00Z) or relative date (e.g. -7d) for start date
            date_to: Optional ISO timestamp (e.g. 2024-01-31T23:59:59Z) or relative date for end date
            exclude_archived: Optional boolean to exclude archived responses (default: false, includes archived)
            include_per_question_stats: Optional boolean to include per-question response counts and distributions

        Returns:
            Survey statistics including event counts, unique respondents, and conversion rates
        """
        survey_id = kwargs["pk"]
        date_from = request.query_params.get("date_from", None)
        date_to = request.query_params.get("date_to", None)
        exclude_archived = request.query_params.get("exclude_archived", "false").lower() == "true"
        include_per_question_stats = request.query_params.get("include_per_question_stats", "false").lower() == "true"

        try:
            survey = self.get_object()
        except Survey.DoesNotExist:
            raise exceptions.NotFound("Survey not found")

        response_data = self._get_survey_stats(date_from, date_to, survey_id, exclude_archived)

        # Add survey metadata
        response_data["survey_id"] = survey_id
        response_data["start_date"] = survey.start_date
        response_data["end_date"] = survey.end_date

        if include_per_question_stats:
            window = self._validate_and_parse_dates(date_from, date_to)
            per_question = fetch_per_question_stats(
                survey=survey, team=self.team, since=window.date_from, until=window.date_to
            )
            response_data["per_question_stats"] = [
                {
                    "question_id": q.question_id,
                    "question_index": q.question_index,
                    "question_text": q.question_text,
                    "question_type": q.question_type,
                    "response_count": q.response_count,
                    "distribution": q.distribution,
                    "average": q.average,
                }
                for q in per_question
            ]

        return Response(response_data)

    @action(
        methods=["POST"],
        detail=True,
        url_path="responses/(?P<response_uuid>[^/]+)/archive",
        required_scopes=["survey:write"],
    )
    def archive_response(self, request: request.Request, response_uuid: str, **kwargs) -> Response:
        """Archive a single survey response."""
        survey = self.get_object()

        try:
            UUID(response_uuid)
        except ValueError:
            return Response({"detail": "Invalid UUID format"}, status=400)

        archive, created = SurveyResponseArchive.objects.get_or_create(
            team_id=self.team_id,
            survey=survey,
            response_uuid=response_uuid,
        )

        if created:
            log_activity(
                organization_id=self.organization.id,
                team_id=self.team_id,
                user=cast(User, request.user),
                was_impersonated=is_impersonated(request),
                item_id=survey.id,
                scope="Survey",
                activity="response_archived",
                detail=Detail(name=f"Response {response_uuid}"),
            )

        return Response(status.HTTP_200_OK)

    @action(
        methods=["POST"],
        detail=True,
        url_path="responses/(?P<response_uuid>[^/]+)/unarchive",
        required_scopes=["survey:write"],
    )
    def unarchive_response(self, request: request.Request, response_uuid: str, **kwargs) -> Response:
        """Unarchive a single survey response."""
        survey = self.get_object()

        try:
            UUID(response_uuid)
        except ValueError:
            return Response({"detail": "Invalid UUID format"}, status=400)

        deleted_count, _ = SurveyResponseArchive.objects.filter(
            team_id=self.team_id, survey=survey, response_uuid=response_uuid
        ).delete()

        if deleted_count > 0:
            log_activity(
                organization_id=self.organization.id,
                team_id=self.team_id,
                user=cast(User, request.user),
                was_impersonated=is_impersonated(request),
                item_id=survey.id,
                scope="Survey",
                activity="response_unarchived",
                detail=Detail(name=f"Response {response_uuid}"),
            )

        return Response(status.HTTP_200_OK)

    @validated_request(
        query_serializer=SiteSnapshotQuerySerializer,
        responses={200: OpenApiResponse(response=SiteSnapshotSerializer)},
        summary="Get a site snapshot for the draft preview",
        description=(
            "Get an image of the customer's own site for the survey preview. The image is a frame from a recent "
            "session recording of a page that matches the survey's URL condition. The first call starts rendering "
            "it, so poll until the status is `ready` or `unavailable`."
        ),
    )
    @action(
        methods=["GET"],
        detail=True,
        # The image is served by the exports content endpoint, so a caller who cannot read exports gets no snapshot.
        required_scopes=["survey:read", "session_recording:read", "export:read"],
        pagination_class=None,
    )
    def site_snapshot(self, request: ValidatedRequest, **kwargs: Any) -> Response:
        snapshot = get_site_snapshot(
            team=self.team,
            survey=self.get_object(),
            device=SnapshotDevice(request.validated_query_data["device"]),
            target=url_target_of_query(request.validated_query_data),
            user=cast(User, request.user),
        )
        return Response(SiteSnapshotSerializer(snapshot).data)

    # nosemgrep: api-path-underscore -- shipped public API path, a rename breaks clients
    @action(methods=["GET"], detail=True, url_path="archived-response-uuids", required_scopes=["survey:read"])
    def archived_response_uuids(self, request: request.Request, **kwargs) -> Response:
        """
        Get list of archived response UUIDs for HogQL filtering.

        Returns list of UUIDs that the frontend can use to filter out archived responses
        in HogQL queries.
        """
        survey = self.get_object()
        uuids = get_archived_response_uuids(str(survey.id), self.team_id)
        return Response(list(uuids))

    @extend_schema(
        operation_id="surveys_responses_list",
        description=(
            "List survey responses for a specific survey, with question text resolved server-side so callers do not "
            "have to map opaque `$survey_response_<id>` keys. Each row carries `distinct_id`, `session_id`, "
            "`submitted_at`, and an `extra` block (device, browser, OS, geoip, current_url, iteration) so agents can "
            "cross-pivot to recordings, persons, or paths in a single follow-up call. For person properties at "
            "event time, follow up with `persons-get` using the returned `distinct_id` — keeps scopes scoped. "
            "Use `question_id` + `score_lte` to fetch NPS detractors and similar score-filtered cohorts."
        ),
        parameters=[SurveyResponsesQuerySerializer],
        responses={200: SurveyResponsesListSerializer},
    )
    @action(methods=["GET"], detail=True, url_path="responses", required_scopes=["survey:read", "query:read"])
    def survey_responses_list(self, request: request.Request, **kwargs) -> Response:
        survey = self.get_object()

        params = SurveyResponsesQuerySerializer(data=request.query_params)
        params.is_valid(raise_exception=True)
        cleaned = params.validated_data

        # score_lte / score_gte only make sense for a specific rating question — reject the
        # combination at the API boundary rather than letting the HogQL helper raise later.
        if (cleaned.get("score_lte") is not None or cleaned.get("score_gte") is not None) and not cleaned.get(
            "question_id"
        ):
            raise exceptions.ValidationError("score_lte and score_gte require question_id to be specified")

        exclude_uuids: set[str] | None = None
        if cleaned.get("exclude_archived"):
            exclude_uuids = get_archived_response_uuids(str(survey.id), self.team_id)

        limit = cleaned.get("limit", 100)
        offset = cleaned.get("offset", 0)
        rows, has_more = fetch_response_rows(
            survey=survey,
            team=self.team,
            since=cleaned.get("since"),
            until=cleaned.get("until"),
            question_id=cleaned.get("question_id"),
            score_lte=cleaned.get("score_lte"),
            score_gte=cleaned.get("score_gte"),
            limit=limit,
            offset=offset,
            exclude_uuids=exclude_uuids,
        )

        tag_queries(product=ProductKey.SURVEYS, feature=Feature.QUERY)

        serialized = SurveyResponsesListSerializer(
            instance={
                "results": [
                    {
                        "uuid": row.uuid,
                        "distinct_id": row.distinct_id,
                        "session_id": row.session_id,
                        "submitted_at": row.submitted_at,
                        "answers": [
                            {
                                "question_id": a.question_id,
                                "question_index": a.question_index,
                                "question_text": a.question_text,
                                "question_type": a.question_type,
                                "answer": a.answer,
                            }
                            for a in row.answers
                        ],
                        "extra": row.extra,
                    }
                    for row in rows
                ],
                "has_more": has_more,
                "limit": limit,
                "offset": offset,
            }
        )
        data = serialized.data
        next_offset = offset + limit if has_more else None
        data.update(offset_page_links(request, offset=offset, limit=limit, next_offset=next_offset))
        return Response(data)

    @extend_schema(
        operation_id="surveys_question_labels",
        description=(
            "Return a slim list of question labels for the team's surveys. Used by the frontend to resolve "
            "`$survey_response_<question_id>` property keys into human-readable question text without "
            "loading the full survey payload."
        ),
        responses={
            200: inline_serializer(
                name="SurveyQuestionLabelsResponse",
                fields={
                    "labels": serializers.ListField(
                        child=inline_serializer(
                            name="SurveyQuestionLabel",
                            fields={
                                "question_id": serializers.CharField(help_text="UUID assigned to the survey question."),
                                "question_text": serializers.CharField(
                                    help_text="Untranslated question text as configured by the survey author.",
                                    allow_blank=True,
                                ),
                                "question_index": serializers.IntegerField(
                                    help_text="Zero-based index of the question within the survey."
                                ),
                                "survey_id": serializers.CharField(
                                    help_text="UUID of the survey this question belongs to."
                                ),
                                "survey_name": serializers.CharField(help_text="Display name of the survey."),
                            },
                        ),
                        help_text="One entry per question that has an ID assigned, across all the team's surveys.",
                    ),
                },
            ),
        },
    )
    @action(methods=["GET"], detail=False, url_path="question_labels", required_scopes=["survey:read"])
    def question_labels(self, request: request.Request, **kwargs) -> Response:
        # Custom (non-`list`) actions skip the routing layer's automatic access-level filter,
        # so apply it explicitly here — otherwise a user with access to only one survey would
        # receive labels for every survey in the team.
        queryset = self.user_access_control.filter_queryset_by_access_level(self.get_queryset())
        # The viewset's class-level queryset pre-joins `linked_flag`, `linked_insight`,
        # `targeting_flag`, `internal_targeting_flag` via `select_related`. `.only(...)` on
        # those deferred FK columns raises `FieldError: cannot be both deferred and traversed
        # using select_related`. Reset the select_related list before slimming the projection.
        queryset = queryset.select_related(None).only("id", "name", "questions")
        labels: list[dict[str, Any]] = []
        for survey in queryset.iterator(chunk_size=200):
            questions = survey.questions or []
            if not isinstance(questions, list):
                continue
            for index, question in enumerate(questions):
                if not isinstance(question, dict):
                    continue
                question_id = question.get("id")
                if not question_id:
                    continue
                labels.append(
                    {
                        "question_id": question_id,
                        "question_text": question.get("question") or "",
                        "question_index": index,
                        "survey_id": str(survey.id),
                        "survey_name": survey.name,
                    }
                )
        return Response({"labels": labels})

    @extend_schema(
        parameters=[
            OpenApiParameter(
                "date_from",
                OpenApiTypes.STR,
                required=False,
                description="Optional start date: an ISO 8601 timestamp (e.g. 2024-01-01T00:00:00Z) or a relative date such as -7d, -24h or -1m",
            ),
            OpenApiParameter(
                "date_to",
                OpenApiTypes.STR,
                required=False,
                description="Optional end date: an ISO 8601 timestamp (e.g. 2024-01-31T23:59:59Z) or a relative date such as -1d",
            ),
        ],
        responses={
            200: inline_serializer(
                name="SurveyGlobalStatsResponse",
                fields={
                    "stats": serializers.DictField(
                        help_text="Event counts keyed by event name (survey shown, survey dismissed, survey sent)."
                    ),
                    "rates": serializers.DictField(help_text="Calculated response and dismissal rates."),
                },
            )
        },
    )
    @extend_schema(operation_id="surveys_global_stats_retrieve")
    @action(methods=["GET"], detail=False, url_path="stats", required_scopes=["survey:read"])
    def global_stats(self, request: request.Request, **kwargs) -> Response:
        """Get aggregated response statistics across all surveys.

        Args:
            date_from: Optional ISO timestamp (e.g. 2024-01-01T00:00:00Z) or relative date (e.g. -7d) for start date
            date_to: Optional ISO timestamp (e.g. 2024-01-31T23:59:59Z) or relative date for end date

        Returns:
            Aggregated statistics across all surveys including total counts and rates
        """
        date_from = request.query_params.get("date_from", None)
        date_to = request.query_params.get("date_to", None)

        response_data = self._get_survey_stats(date_from, date_to)
        return Response(response_data)

    @extend_schema(operation_id="surveys_all_activity_retrieve")
    @action(methods=["GET"], url_path="activity", detail=False, required_scopes=["activity_log:read"])
    def all_activity(self, request: request.Request, **kwargs):
        page_params = parse_activity_page_params(request)

        activity_page = load_activity(
            scope="Survey", team_id=self.team_id, limit=page_params.limit, page=page_params.page
        )

        return activity_page_response(activity_page, page_params.limit, page_params.page, request)

    @extend_schema(
        parameters=[ActivityQueryParamsSerializer],
        responses={200: ActivityLogPaginatedResponseSerializer},
    )
    @action(methods=["GET"], detail=True, required_scopes=["activity_log:read"])
    def activity(self, request: request.Request, **kwargs):
        page_params = parse_activity_page_params(request)

        item = self.get_object()

        activity_page = load_activity(
            scope="Survey",
            team_id=self.team_id,
            item_ids=[str(item.id)],
            limit=page_params.limit,
            page=page_params.page,
        )
        return activity_page_response(activity_page, page_params.limit, page_params.page, request)

    @extend_schema(
        description=(
            "Summarize survey responses. When `question_index` or `question_id` is provided, returns a per-question "
            "theme summary using cached `survey.question_summaries` when fresh. When neither is provided, returns "
            "the survey-wide headline summary (delegates to summary_headline). Pass `force_refresh=true` in the body "
            "to bypass caches."
        ),
        # request= is critical here — without it drf-spectacular falls back to the default ModelViewSet serializer
        # (SurveySerializerCreateUpdateOnly) and generates a Zod schema demanding name/type fields that have nothing
        # to do with summarization.
        request=SurveySummarizeRequestSerializer,
        parameters=[
            OpenApiParameter(
                "question_index",
                OpenApiTypes.INT,
                required=False,
                description="Zero-based question index. Omit to get the survey-wide headline instead.",
            ),
            OpenApiParameter(
                "question_id",
                OpenApiTypes.STR,
                required=False,
                description="Question UUID. Preferred over question_index — stable across question edits.",
            ),
        ],
    )
    @action(methods=["POST"], detail=True, required_scopes=["survey:read"])
    def summarize_responses(self, request: request.Request, **kwargs):
        if not request.user.is_authenticated:
            raise exceptions.NotAuthenticated()

        user = cast(User, request.user)

        survey_id = kwargs["pk"]

        if not Survey.objects.filter(id=survey_id, team__project_id=self.project_id).exists():
            return Response(status=status.HTTP_404_NOT_FOUND)

        survey = self.get_object()

        try:
            question_index_param = request.query_params.get("question_index", None)
            question_index = int(question_index_param) if question_index_param else None
        except (ValueError, TypeError):
            question_index = None

        question_id = request.query_params.get("question_id", None)

        if question_index is None and question_id is None:
            # No question specified — dispatch to the survey-wide headline summarizer.
            # Keeps a single MCP tool surface for both per-question and whole-survey summarization.
            return self.summary_headline(request, **kwargs)

        # Check for force_refresh flag in request body
        force_refresh = request.data.get("force_refresh", False)

        # Check for cached summary in question_summaries field
        if not force_refresh and question_id and survey.question_summaries:
            cached_summary = survey.question_summaries.get(question_id)
            if cached_summary:
                return Response(
                    {
                        "content": cached_summary.get("summary", ""),
                        "response_count": cached_summary.get("responseCount", 0),
                        "generated_at": cached_summary.get("generatedAt"),
                        "trace_id": cached_summary.get("traceId"),
                        "cached": True,
                    }
                )

        # Short-term Redis cache for rapid repeated requests
        cache_key = f"summarize_survey_responses_{self.team.pk}_{self.kwargs['pk']}_{question_id or question_index}"
        cached_response = cache.get(cache_key)
        if cached_response is not None and not force_refresh:
            return Response(cached_response)

        environment_is_allowed = settings.DEBUG or is_cloud()
        if not environment_is_allowed or not gemini_configured():
            raise exceptions.ValidationError("survey summary is only supported in PostHog Cloud")

        # Same AI-processing gate that summary_headline uses — applies to per-question summaries too.
        if not self.team.organization.is_ai_data_processing_approved:
            return Response(
                {"error": "AI data processing must be approved to generate summaries"},
                status=status.HTTP_403_FORBIDDEN,
            )

        end_date: datetime = (survey.end_date or datetime.now()).replace(
            hour=0, minute=0, second=0, microsecond=0
        ) + timedelta(days=1)

        # Extract the question text and choices from the survey
        question_text = None
        question_dict = None
        if survey.questions and question_id:
            # Find the question with the matching ID
            for idx, question in enumerate(survey.questions):
                if question.get("id", None) == question_id:
                    question_text = question.get("question")
                    question_dict = question
                    # Backfill the index so the index-based response key fallback works.
                    # Without this, fetch_responses passes question_index=None into the
                    # getSurveyResponse() HogQL function, which requires an integer first
                    # argument and raises QueryError -> 500.
                    if question_index is None:
                        question_index = idx
                    break
        elif survey.questions and question_index is not None:
            # Fallback to question index if question_id is not provided
            if 0 <= question_index < len(survey.questions):
                question_dict = survey.questions[question_index]
                question_text = question_dict.get("question")

        if question_text is None:
            raise exceptions.ValidationError("the text of the question is required")

        # For choice questions, exclude predefined choices (base and translated) to only get
        # open-ended "Other" responses — otherwise a predefined answer given in a non-base
        # language leaks into the free-text set fed to the summarizer. Same translation-aware
        # matching as per_question_stats' distribution.
        exclude_values = None
        if question_dict is not None:
            exclude_values = list(build_choice_translation_map(question_dict).keys()) or None

        # Get archived response UUIDs to exclude
        archived_uuids = get_archived_response_uuids(survey_id, self.team.pk)

        # Fetch responses using the new module
        responses = fetch_responses(
            survey_id=survey_id,
            question_index=question_index,
            question_id=question_id,
            start_date=(survey.start_date or survey.created_at).replace(hour=0, minute=0, second=0, microsecond=0),
            end_date=end_date,
            team=self.team,
            exclude_values=exclude_values,
            exclude_uuids=archived_uuids,
        )
        response_count = len(responses)

        if not responses:
            return Response(
                {
                    "content": "No responses to analyze.",
                    "response_count": 0,
                    "generated_at": datetime.now(UTC).isoformat(),
                    "cached": False,
                }
            )

        # Generate summary using Gemini
        try:
            result = summarize_responses(
                question_text,
                responses,
                distinct_id=str(user.distinct_id),
                survey_id=str(survey_id),
                question_id=question_id,
                team_id=self.team.pk,
            )
            content = format_as_markdown(result.summary)
            trace_id = result.trace_id
        except exceptions.ValidationError:
            raise
        except exceptions.APIException:
            raise
        except Exception as e:
            logger.exception(
                "Failed to generate survey summary",
                survey_id=survey_id,
                question_id=question_id,
                error_type=type(e).__name__,
                error=str(e),
            )
            raise exceptions.APIException("Failed to generate summary. Please try again.")

        generated_at = datetime.now(UTC).isoformat()

        # Prepare response data
        response_data = {
            "content": content,
            "response_count": response_count,
            "generated_at": generated_at,
            "trace_id": trace_id,
            "cached": False,
        }

        # Save to question_summaries field for long-term caching
        if question_id:
            if survey.question_summaries is None:
                survey.question_summaries = {}
            survey.question_summaries[question_id] = {
                "summary": content,
                "responseCount": response_count,
                "generatedAt": generated_at,
                "traceId": trace_id,
            }
            survey.save(update_fields=["question_summaries"])

        # Short-term Redis cache
        cache.set(cache_key, response_data, timeout=30)

        posthoganalytics.capture(
            event="survey response summarized",
            distinct_id=str(user.distinct_id),
            properties={"survey_id": survey_id, "question_id": question_id, "response_count": response_count},
        )

        # let the browser cache for half the time we cache on the server
        return Response(response_data, headers={"Cache-Control": "max-age=15"})

    @action(methods=["POST"], detail=True, url_path="summary_headline", required_scopes=["survey:read"])
    def summary_headline(self, request: request.Request, **kwargs):
        survey_id = kwargs["pk"]
        logger.info("[summary_headline] request received", survey_id=survey_id)

        if not request.user.is_authenticated:
            raise exceptions.NotAuthenticated()

        user = cast(User, request.user)

        logger.info("[summary_headline] checking survey exists", survey_id=survey_id)
        if not Survey.objects.filter(id=survey_id, team__project_id=self.project_id).exists():
            return Response(status=status.HTTP_404_NOT_FOUND)

        logger.info("[summary_headline] fetching survey", survey_id=survey_id)
        survey = self.get_object()
        logger.info("[summary_headline] survey fetched", survey_id=survey_id)
        force_refresh = request.data.get("force_refresh", False)

        if not force_refresh and survey.headline_summary and survey.headline_response_count:
            return Response(
                {
                    "headline": survey.headline_summary,
                    "responses_sampled": survey.headline_response_count,
                    "has_more": False,
                }
            )

        if not self.team.organization.is_ai_data_processing_approved:
            return Response(
                {"error": "AI data processing must be approved to generate summaries"},
                status=status.HTTP_403_FORBIDDEN,
            )

        logger.info("[summary_headline] calling generate_survey_headline", survey_id=survey_id)
        result = generate_survey_headline(
            survey=survey,
            team=self.team,
            user=user,
        )

        timings_header = result.pop("timings_header", None)

        survey.headline_summary = result.get("headline")
        survey.headline_response_count = result.get("responses_sampled", 0)
        survey.save(update_fields=["headline_summary", "headline_response_count"])

        posthoganalytics.capture(
            event="survey headline generated",
            distinct_id=str(user.distinct_id),
            properties={
                "survey_id": survey_id,
                "responses_sampled": result.get("responses_sampled", 0),
                "has_more": result.get("has_more", False),
            },
        )

        r = Response(result)
        if timings_header:
            r.headers["Server-Timing"] = timings_header
        return r

    @extend_schema(
        request=GenerateSurveyTranslationsRequestSerializer,
        responses=GenerateSurveyTranslationsResponseSerializer,
    )
    @action(methods=["POST"], detail=True, url_path="generate_translations", required_scopes=["survey:write"])
    def generate_translations(self, request: request.Request, **kwargs):
        if not request.user.is_authenticated:
            raise exceptions.NotAuthenticated()

        if not (settings.DEBUG or is_cloud()):
            raise exceptions.ValidationError(
                "survey translation generation is only supported in PostHog Cloud or DEBUG mode"
            )

        if not gemini_configured():
            raise exceptions.ValidationError(
                "GEMINI_API_KEY or the AI gateway must be configured to generate translations"
            )

        if not self.team.organization.is_ai_data_processing_approved:
            return Response(
                {"error": "AI data processing must be approved to generate translations"},
                status=status.HTTP_403_FORBIDDEN,
            )

        saved_survey = self.get_object()

        serializer = GenerateSurveyTranslationsRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        saved_survey = self.get_object()
        survey = data.get("survey")
        if survey is None:
            survey = {
                "name": saved_survey.name,
                "description": saved_survey.description,
                "type": saved_survey.type,
                "appearance": saved_survey.appearance or {},
                "questions": saved_survey.questions or [],
                "translations": saved_survey.translations or {},
            }
        user = cast(User, request.user)

        source_language = (
            data.get("source_language")
            or getattr(saved_survey, "base_language", DEFAULT_BASE_LANGUAGE)
            or DEFAULT_BASE_LANGUAGE
        )

        translations, questions, generated_field_paths, trace_id = generate_survey_translation(
            survey=survey,
            target_language=data["target_language"],
            source_language=source_language,
            overwrite=data["overwrite"],
            distinct_id=str(user.distinct_id),
            team_id=self.team.pk,
        )

        posthoganalytics.capture(
            event="survey translations generated",
            distinct_id=str(user.distinct_id),
            properties={
                "survey_id": kwargs["pk"],
                "target_language": data["target_language"],
                "field_count": len(generated_field_paths),
            },
        )
        return Response(
            {
                "translations": translations,
                "questions": questions,
                "generated_field_paths": generated_field_paths,
                "trace_id": trace_id,
            }
        )

    def _check_duplicate_target_access(
        self, request: request.Request, target_team: Team, access_control: UserAccessControl
    ) -> None:
        # The permission classes check only the source project in the URL. Apply the checks that
        # `POST /surveys/` in the target project applies: the key's project scope, project access,
        # and survey editor access.
        scoped_teams = get_authenticator_scoped_team_ids(getattr(request, "successful_authenticator", None))
        if scoped_teams is not None and target_team.id not in scoped_teams:
            raise exceptions.PermissionDenied(
                f"API key does not have access to the requested project: ID {target_team.id}."
            )

        if (
            self.user_permissions.team(target_team).effective_membership_level is None
            or not access_control.check_access_level_for_object(target_team, required_level="member")
            or not access_control.check_access_level_for_resource("survey", required_level="editor")
        ):
            raise exceptions.PermissionDenied(
                f"You don't have permission to create surveys in project {target_team.id}. "
                "Ask a project admin for access, or remove the project from the list."
            )

    @action(methods=["POST"], detail=True, required_scopes=["survey:write"])
    def duplicate_to_projects(self, request: request.Request, **kwargs):
        """Duplicate a survey to multiple projects in a single transaction.

        Accepts a list of target team IDs and creates a copy of the survey in each project.
        Every target project must be in the source project's organization, and the caller needs
        survey editor access in each one.
        Uses an all-or-nothing approach - if any duplication fails, all changes are rolled back.
        """
        if not request.user.is_authenticated:
            raise exceptions.NotAuthenticated()

        user = cast(User, request.user)
        survey_id = kwargs["pk"]

        if not Survey.objects.filter(id=survey_id, team__project_id=self.project_id).exists():
            return Response(status=status.HTTP_404_NOT_FOUND)

        source_survey = self.get_object()
        target_team_ids = request.data.get("target_team_ids", [])

        if not target_team_ids or not isinstance(target_team_ids, list):
            raise exceptions.ValidationError("target_team_ids must be a non-empty list of team IDs")

        organization_id = self.team.organization_id
        requested_teams = Team.objects.select_related("parent_team").filter(
            id__in=target_team_ids, organization_id=organization_id
        )
        # Surveys are project-scoped, so an environment resolves to its project, as RootTeamMixin.save does.
        # The checks below and bulk_create must see the project, because bulk_create skips that save.
        target_teams = list({team.id: team for team in (t.parent_team or t for t in requested_teams)}.values())
        # for_team_ids loads the teams again, so a team deleted between the two queries is missing from its result
        target_access_controls = self.user_access_control.for_team_ids(team.id for team in target_teams)

        if len(requested_teams) != len(target_team_ids) or len(target_access_controls) != len(target_teams):
            raise exceptions.ValidationError("One or more target teams not found or you don't have access to them")

        for target_team in target_teams:
            self._check_duplicate_target_access(request, target_team, target_access_controls[target_team.id])

        duplicate_timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        created_surveys = []

        try:
            with transaction.atomic():
                # Validate all survey data first
                surveys_to_create = []
                for team in target_teams:
                    cleaned_conditions = None
                    if source_survey.conditions:
                        cleaned_conditions = dict(source_survey.conditions)
                        # Remove project-specific fields: flags, actions, and events don't transfer across projects
                        cleaned_conditions.pop("linkedFlagVariant", None)
                        cleaned_conditions.pop("actions", None)
                        cleaned_conditions.pop("events", None)

                    survey_data = {
                        "name": f"{source_survey.name} (duplicated at {duplicate_timestamp})",
                        "description": source_survey.description,
                        "type": source_survey.type,
                        # Per-question translations are stripped here and restored verbatim after
                        # validation (see below), for the same reason as the survey-level translations.
                        "questions": [
                            {k: v for k, v in q.items() if k not in ("id", "translations")}
                            for q in (source_survey.questions or [])
                        ],
                        "appearance": source_survey.appearance,
                        "conditions": cleaned_conditions,
                        "archived": False,
                        "start_date": None,
                        "end_date": None,
                        "responses_limit": source_survey.responses_limit,
                        "iteration_count": source_survey.iteration_count,
                        "iteration_frequency_days": source_survey.iteration_frequency_days,
                        "repeat_until_stopped": source_survey.repeat_until_stopped,
                        "schedule": source_survey.schedule,
                        "enable_partial_responses": source_survey.enable_partial_responses,
                    }
                    # NOTE: linked_flag_id, targeting_flag, and internal flags are intentionally omitted
                    # as they are project-specific and don't exist in other projects

                    serializer = SurveySerializerCreateUpdateOnly(
                        data=survey_data,
                        context={
                            "request": request,
                            "team_id": team.id,
                            "project_id": team.project_id,
                            "get_team": lambda t=team: t,
                            "get_organization": lambda: self.organization,
                        },
                    )

                    serializer.is_valid(raise_exception=True)

                    # Build Survey instance from validated data
                    new_survey = Survey(
                        team=team,
                        created_by=user,
                        # Copied outside the serializer so a duplicate is never stricter than its source:
                        # these values are already sanitized, and surveys with grandfathered language keys
                        # (which only validate against an existing instance) would otherwise fail to copy.
                        base_language=source_survey.base_language,
                        translations=source_survey.translations,
                        **serializer.validated_data,
                    )

                    # Restore per-question translations verbatim. The create serializer grandfathers legacy
                    # language keys only against an existing instance, so re-validating them here would 400
                    # a copy the source already saved. Order matches: validate_questions keeps input order.
                    source_questions = source_survey.questions or []
                    for index, question in enumerate(new_survey.questions or []):
                        source_translations = source_questions[index].get("translations")
                        if source_translations is not None:
                            question["translations"] = source_translations

                    surveys_to_create.append(new_survey)

                for survey in surveys_to_create:
                    ensure_question_ids(survey)

                # Bulk create all surveys
                created_survey_objects = Survey.objects.bulk_create(surveys_to_create)

                # Prepare response data and activity logs
                for created_survey in created_survey_objects:
                    created_surveys.append(
                        {
                            "team_id": created_survey.team_id,
                            "survey_id": str(created_survey.id),
                            "name": created_survey.name,
                        }
                    )

                    log_activity(
                        organization_id=organization_id,
                        team_id=created_survey.team_id,
                        user=user,
                        was_impersonated=is_impersonated(request),
                        item_id=created_survey.id,
                        scope="Survey",
                        activity="created",
                        detail=Detail(
                            name=created_survey.name,
                            changes=[
                                Change(
                                    type="Survey",
                                    action="created",
                                    field="source_survey_id",
                                    after=str(survey_id),
                                )
                            ],
                        ),
                    )

        except exceptions.ValidationError as e:
            structlog.get_logger(__name__).error(
                "bulk_survey_duplication_validation_error",
                error=str(e),
                error_detail=e.detail if hasattr(e, "detail") else None,
                survey_id=survey_id,
                user_id=user.id,
                target_team_ids=target_team_ids,
            )
            raise
        except Exception as e:
            structlog.get_logger(__name__).error(
                "bulk_survey_duplication_error",
                error=str(e),
                error_type=type(e).__name__,
                survey_id=survey_id,
                user_id=user.id,
                target_team_ids=target_team_ids,
            )
            capture_exception(e)
            raise exceptions.ValidationError(
                {
                    "error": "Bulk duplication failed due to an unexpected error",
                }
            )

        posthoganalytics.capture(
            event="survey bulk duplicated",
            distinct_id=str(user.distinct_id),
            properties={
                "source_survey_id": str(survey_id),
                "target_count": len(created_surveys),
                "target_team_ids": target_team_ids,
            },
        )

        return Response(
            {
                "created_surveys": created_surveys,
                "count": len(created_surveys),
            },
            status=status.HTTP_201_CREATED,
        )


class _SurveyAPIActionStepSerializer(ActionStepJSONSerializer):
    # This payload is cached and downloaded by every SDK client, so it carries only what
    # a client needs in order to match. selector_warning is guidance for the Actions editor.
    def get_fields(self):
        fields = super().get_fields()
        fields.pop("selector_warning", None)
        return fields


class SurveyAPIActionSerializer(serializers.Serializer):
    id = serializers.IntegerField(read_only=True, help_text="ID of the action.")
    name = serializers.CharField(read_only=True, allow_null=True, help_text="Name of the action, or null if unnamed.")
    steps = _SurveyAPIActionStepSerializer(
        many=True, read_only=True, help_text="Steps an event must match one of to match the action."
    )

    # Not read by DRF on a plain Serializer: get_survey_conditions_with_actions projects a stale stored
    # actions blob down to these fields, so the public payload never carries more than the serializer would.
    class Meta:
        fields = [
            "id",
            "name",
            "steps",
        ]
        read_only_fields = fields


def _strip_invalid_translation_keys(translations: Any, normalized_base: str) -> dict[str, Any] | None:
    """Filter a translation map (survey-level or question-level) down to keys the SDK can match.

    Drops sentinels ('default', 'original', 'base'), non-BCP-47 shapes, and keys whose normalized
    form equals the survey's base language (since the SDK renders base text in that case).
    """
    if not isinstance(translations, dict):
        return None
    filtered: dict[str, Any] = {}
    for language, translation in translations.items():
        if not isinstance(language, str) or not isinstance(translation, dict):
            continue
        normalized = _normalize_language_code(language)
        if (
            normalized in REJECTED_TRANSLATION_KEYS
            or not BCP47_LANGUAGE_CODE_RE.match(normalized)
            or normalized == normalized_base
        ):
            continue
        filtered[normalized] = translation
    return filtered or None


def get_survey_api_translations(
    translations: Any, base_language: str = DEFAULT_BASE_LANGUAGE
) -> dict[str, dict[str, str]] | None:
    if not isinstance(translations, dict):
        return None

    normalized_base = _normalize_language_code(base_language) if isinstance(base_language, str) else ""
    safe_translations: dict[str, dict[str, str]] = {}
    for language, translation in translations.items():
        if not isinstance(language, str) or not isinstance(translation, dict):
            continue

        # Drop entries the SDK can't match: invalid codes, sentinels like "default", or the base language itself.
        normalized = _normalize_language_code(language)
        if (
            normalized in REJECTED_TRANSLATION_KEYS
            or not BCP47_LANGUAGE_CODE_RE.match(normalized)
            or normalized == normalized_base
        ):
            continue

        safe_translation = {
            field: _sanitize_survey_html(value)
            for field, value in translation.items()
            if field in SURVEY_API_TRANSLATION_FIELDS and isinstance(value, str)
        }
        if safe_translation:
            safe_translations[normalized] = safe_translation

    return safe_translations or None


class SurveyAPISerializer(serializers.ModelSerializer):
    """
    Serializer for the exposed /api/surveys endpoint, to be used in posthog-js and for headless APIs.
    """

    linked_flag_key = serializers.CharField(source="linked_flag.key", read_only=True)
    targeting_flag_key = serializers.CharField(source="targeting_flag.key", read_only=True)
    internal_targeting_flag_key = serializers.CharField(source="internal_targeting_flag.key", read_only=True)
    conditions = serializers.SerializerMethodField(method_name="get_conditions")
    enable_partial_responses = serializers.BooleanField(read_only=True)
    questions = serializers.SerializerMethodField(method_name="get_questions")
    translations = serializers.SerializerMethodField(method_name="get_translations")

    class Meta:
        model = Survey
        fields = [
            "id",
            "name",
            # NB: The "description" field is serialized on Create/Update request, and used to be serialized on the next line,
            # But we had a user write in complaining that we were exposing the description in the API
            # (https://posthoghelp.zendesk.com/agent/tickets/15210), which was a problem for them
            # since they were using it as a way to store sensitive information. Given that we don't ever use
            # that field to render the survey, we can safely remove it from the API response.
            "type",
            "linked_flag_key",
            "targeting_flag_key",
            "internal_targeting_flag_key",
            "questions",
            "conditions",
            "appearance",
            "start_date",
            "end_date",
            "current_iteration",
            "current_iteration_start_date",
            "schedule",
            "enable_partial_responses",
            "translations",
        ]
        read_only_fields = fields

    @extend_schema_field(serializers.DictField(allow_null=True))
    def get_conditions(self, survey: Survey):
        return get_survey_conditions_with_actions(survey, SurveyAPIActionSerializer)

    @extend_schema_field(
        serializers.DictField(child=serializers.DictField(child=serializers.CharField()), allow_null=True)
    )
    def get_translations(self, survey: Survey) -> dict[str, dict[str, str]] | None:
        return get_survey_api_translations(
            survey.translations, getattr(survey, "base_language", DEFAULT_BASE_LANGUAGE) or DEFAULT_BASE_LANGUAGE
        )

    @extend_schema_field(serializers.ListField(child=serializers.DictField(), allow_null=True))
    def get_questions(self, survey: Survey) -> list[dict[str, Any]] | None:
        """Return only question fields used by SDKs, with translation keys normalized."""
        questions = survey.questions
        if not isinstance(questions, list):
            return questions
        normalized_base = _normalize_language_code(
            getattr(survey, "base_language", DEFAULT_BASE_LANGUAGE) or DEFAULT_BASE_LANGUAGE
        )
        cleaned: list[dict[str, Any]] = []
        for question in questions:
            if not isinstance(question, dict):
                cleaned.append(question)
                continue
            next_question = dict(question)
            next_question.pop("isNpsQuestion", None)
            inline_translations = question.get("translations")
            if isinstance(inline_translations, dict):
                filtered = _strip_invalid_translation_keys(inline_translations, normalized_base)
                if filtered:
                    next_question["translations"] = filtered
                else:
                    next_question.pop("translations", None)
            cleaned.append(sanitize_survey_question(next_question))
        return cleaned

    def to_representation(self, instance: Survey) -> dict[str, Any]:
        data = super().to_representation(instance)
        appearance = data.get("appearance")
        if isinstance(appearance, dict):
            data["appearance"] = sanitize_survey_appearance(normalize_survey_appearance(appearance))
        if data.get("translations") is None:
            data.pop("translations", None)
        return data


def get_surveys_opt_in(team: Team) -> bool:
    # return False if the team has not set a value for surveys_opt_in
    if team.surveys_opt_in is None:
        return False
    return team.surveys_opt_in


def get_surveys_count(team: Team) -> int:
    return (
        Survey.objects.db_manager(READ_DB_FOR_SURVEYS)
        .filter(team__project_id=team.project_id)
        .exclude(archived=True)
        .count()
    )


def get_surveys_response(team: Team) -> dict[str, Any]:
    # Every SDK discards surveys that aren't running before evaluating eligibility, so drafts and
    # stopped surveys are payload every client downloads and throws away. The nullness check mirrors
    # the SDKs' own `isSurveyRunning`; keeping it time-independent matters because this response is
    # cached and only rebuilt when a survey is saved, so a comparison against `now` would go stale.
    surveys = SurveyAPISerializer(
        Survey.objects.db_manager(READ_DB_FOR_SURVEYS)
        .filter(team__project_id=team.project_id)
        .exclude(archived=True)
        .filter(start_date__isnull=False, end_date__isnull=True)
        # External surveys are their own hosted page, rendered server-side from the database by id.
        # No SDK can display one: the web SDK renders only in-app types, and the mobile SDKs have no
        # external_survey case in their type enums at all.
        .exclude(type=Survey.SurveyType.EXTERNAL_SURVEY)
        .select_related("linked_flag", "targeting_flag", "internal_targeting_flag")
        .prefetch_related("actions")
        # SDKs display one popover at a time and break appearance-delay ties by payload
        # order, so this ordering decides which of two colliding surveys a user sees.
        # Launch order (oldest first) keeps that winner deterministic across cache rebuilds.
        .order_by("start_date", "created_at", "id"),
        many=True,
    ).data

    return {"surveys": surveys}


def _public_survey_csp(request: HttpRequest) -> str:
    nonce = getattr(request, "csp_nonce", "")
    script_sources = ["'self'", f"'nonce-{nonce}'", "'strict-dynamic'"]
    if settings.DEBUG or settings.TEST:
        script_sources.append("http://localhost:8234")
    elif settings.SITE_URL.endswith(".dev.posthog.dev"):
        script_sources.append("https://*.dev.posthog.dev")
    else:
        script_sources.extend(["https://*.posthog.com", "https://*.i.posthog.com"])

    return "; ".join(
        [
            "sandbox allow-scripts allow-forms allow-popups",
            f"script-src {' '.join(script_sources)}",
            "script-src-attr 'none'",
            "object-src 'none'",
            "base-uri 'none'",
        ]
    )


def _isolate_public_survey_response(request: HttpRequest, response: HttpResponse) -> HttpResponse:
    # This must omit allow-same-origin because hosted survey content shares a host with authenticated app sessions.
    response["Content-Security-Policy"] = _public_survey_csp(request)
    response["Referrer-Policy"] = "no-referrer"
    return response


def _survey_error_response(
    request: HttpRequest,
    *,
    error_title: str,
    error_message: str,
    status: int,
    appearance: dict[str, Any] | None = None,
) -> HttpResponse:
    context: dict[str, Any] = {
        "error_title": error_title,
        "error_message": error_message,
    }
    if appearance is not None:
        context["appearance"] = appearance
    return _isolate_public_survey_response(request, render(request, "surveys/error.html", context, status=status))


def _survey_not_available_response(request: HttpRequest) -> HttpResponse:
    # Use generic error message to prevent survey ID enumeration
    return _survey_error_response(
        request,
        error_title="Survey not available",
        error_message="The requested survey is not available.",
        status=404,
    )


_POSTHOG_SURVEY_DOMAIN = "posthogsurveys.com"
# US serves the bare domain, so a survey US doesn't have can only be in EU.
_SURVEY_DOMAIN_FOR_MISSING_SURVEY = {_POSTHOG_SURVEY_DOMAIN: f"eu.{_POSTHOG_SURVEY_DOMAIN}"}


def _request_domain(request: HttpRequest) -> str:
    # get_host() prefers X-Forwarded-Host, which a client can set. The managed proxy keeps the visitor's Host header.
    domain, _ = split_domain_port(request.META.get("HTTP_HOST", ""))
    return domain


def _redirect_to_survey_domain(request: HttpRequest, domain: str, survey_id: str) -> HttpResponse:
    query = request.META.get("QUERY_STRING")
    return HttpResponseRedirect(f"https://{domain}/{survey_id}" + (f"?{query}" if query else ""))


def _is_posthog_survey_domain(domain: str) -> bool:
    return domain == _POSTHOG_SURVEY_DOMAIN or domain.endswith(f".{_POSTHOG_SURVEY_DOMAIN}")


def _is_another_organizations_proxy_domain(request: HttpRequest, survey: Survey) -> bool:
    domain = _request_domain(request)
    # Every organization's surveys live on PostHog's survey domain. A row registered before it was reserved can't own it.
    if _is_posthog_survey_domain(domain):
        return False
    return (
        ProxyRecord.objects.filter(domain__iexact=domain).exclude(organization_id=survey.team.organization_id).exists()
    )


@csrf_exempt
@axes_dispatch
@ip_restrictions_exempt
def public_survey_page(request: HttpRequest, survey_id: str) -> HttpResponse:
    """
    Server-side rendered public survey page with security and performance optimizations
    """
    if request.method == "OPTIONS":
        return _isolate_public_survey_response(request, cors_response(request, HttpResponse("")))

    # Input validation
    if not UUIDT.is_valid_uuid(survey_id):
        logger.warning("survey_page_invalid_id", survey_id=survey_id)
        return _survey_error_response(
            request,
            error_title="Invalid request",
            error_message="The requested survey is not available.",
            status=400,
        )

    # Database query with minimal fields and timeout protection
    try:
        # nosemgrep: idor-lookup-without-team (public survey page, intentionally unauthenticated)
        survey = Survey.objects.select_related("team").get(id=survey_id)
        is_another_organizations_proxy_domain = _is_another_organizations_proxy_domain(request, survey)
    except Survey.DoesNotExist:
        if survey_domain := _SURVEY_DOMAIN_FOR_MISSING_SURVEY.get(_request_domain(request)):
            return _redirect_to_survey_domain(request, survey_domain, survey_id)
        logger.info("survey_page_not_found", survey_id=survey_id)
        return _survey_not_available_response(request)
    except Exception as e:
        logger.exception("survey_page_db_error", error=str(e), survey_id=survey_id)
        capture_exception(e)
        return _survey_error_response(
            request,
            error_title="Service unavailable",
            error_message="The service is temporarily unavailable. Please try again later.",
            status=503,
        )

    if is_another_organizations_proxy_domain:
        logger.info("survey_page_foreign_proxy_domain", survey_id=survey_id, host=request.META.get("HTTP_HOST"))
        return _survey_not_available_response(request)

    survey_is_running = (
        survey.start_date is not None and survey.start_date <= datetime.now(UTC) and survey.end_date is None
    )

    # Check survey availability (combine checks for consistent error message)
    if survey.archived or survey.type != Survey.SurveyType.EXTERNAL_SURVEY or not survey_is_running:
        logger.info(
            "survey_page_access_denied",
            survey_id=survey_id,
            archived=survey.archived,
            survey_type=survey.type,
        )
        # Pass appearance so the error page still shows the customer's brand.
        # Use 404 instead of 403 to prevent information leakage.
        return _survey_error_response(
            request,
            error_title="Feels quiet in here",
            error_message="This survey isn't taking responses right now. It might be closed, expired, or not live yet.",
            status=404,
            appearance=survey.appearance or {},
        )

    # Build project config
    project_config = {
        "token": survey.team.api_token,
    }

    if hasattr(survey.team, "ui_host") and survey.team.ui_host:
        project_config["ui_host"] = survey.team.ui_host

    serializer = SurveyAPISerializer(survey)
    survey_data = serializer.data
    if survey_data.get("appearance") is None:
        survey_data["appearance"] = thank_you_screen_defaults(survey.team)
    context = {
        "name": survey.name,
        "survey_id": survey_id,
        "survey_data": survey_data,
        "project_config": project_config,
        "display_language": get_hosted_survey_display_language(request),
        "debug": settings.DEBUG,
        "embed_mode": request.GET.get("embed") == "true",
    }

    logger.info("survey_page_rendered", survey_id=survey_id, team_id=survey.team.id)

    response = render(request, "surveys/public_survey.html", context)

    if survey.enable_iframe_embedding:
        response.xframe_options_exempt = True
    else:
        response["X-Frame-Options"] = "DENY"

    # Cache headers
    response["Cache-Control"] = f"public, max-age={CACHE_TIMEOUT_SECONDS}"
    response["Vary"] = "Accept-Encoding"  # Enable compression caching

    return _isolate_public_survey_response(request, response)


@contextmanager
def create_flag_with_survey_errors():
    # context manager to raise error with a different message when flag creation fails
    try:
        yield
    except serializers.ValidationError as e:
        # get the full details of the error to figure out if it's a behavioural cohort error
        error_details = e.get_full_details()
        raw_filters = error_details.get("filters", [{}]) if isinstance(error_details, dict) else [{}]
        filters = raw_filters if isinstance(raw_filters, list) else [raw_filters]
        matching_errors = [
            detail
            for detail in filters
            if isinstance(detail, dict)
            and detail.get("code") in (BEHAVIOURAL_COHORT_FOUND_ERROR_CODE, REALTIME_COHORT_NOT_READY_ERROR_CODE)
        ]
        if not matching_errors:
            raise
        survey_detail = str(matching_errors[0].get("message")).replace("feature flags", "surveys")
        if matching_errors[0].get("code") == REALTIME_COHORT_NOT_READY_ERROR_CODE:
            raise serializers.ValidationError(detail=survey_detail, code=REALTIME_COHORT_NOT_READY_ERROR_CODE)
        raise serializers.ValidationError(
            detail=(
                f"{survey_detail} To show the survey after someone does an event, add an event trigger to the "
                "survey's display conditions. To keep this audience, duplicate the cohort as a static cohort and "
                "target that."
            ),
            code=BEHAVIOURAL_COHORT_FOUND_ERROR_CODE,
        )


def nh3_clean_with_allow_list(to_clean: str):
    return nh3.clean(
        to_clean,
        link_rel="noopener",
        tags={
            "a",
            "abbr",
            "acronym",
            "area",
            "article",
            "aside",
            "b",
            "bdi",
            "bdo",
            "blockquote",
            "br",
            "caption",
            "center",
            "cite",
            "code",
            "col",
            "colgroup",
            "data",
            "dd",
            "del",
            "details",
            "dfn",
            "div",
            "dl",
            "dt",
            "em",
            "figcaption",
            "figure",
            "footer",
            "h1",
            "h2",
            "h3",
            "h4",
            "h5",
            "h6",
            "header",
            "hgroup",
            "hr",
            "i",
            "img",
            "ins",
            "kbd",
            "li",
            "map",
            "mark",
            "nav",
            "ol",
            "p",
            "pre",
            "q",
            "rp",
            "rt",
            "rtc",
            "ruby",
            "s",
            "samp",
            "small",
            "span",
            "strike",
            "strong",
            "sub",
            "summary",
            "sup",
            "table",
            "tbody",
            "td",
            "th",
            "thead",
            "time",
            "tr",
            "tt",
            "u",
            "ul",
            "var",
            "wbr",
        },
        attributes={
            "*": {"style", "lang", "title", "width", "height"},
            # below are mostly defaults to ammonia, but we need to add them explicitly
            # because this python binding doesn't allow additive allowing
            "a": {"href", "hreflang", "target"},
            "bdo": {"dir"},
            "blockquote": {"cite"},
            "col": {"align", "char", "charoff", "span"},
            "colgroup": {"align", "char", "charoff", "span"},
            "del": {"cite", "datetime"},
            "hr": {"align", "size", "width"},
            "img": {"align", "alt", "height", "src", "width"},
            "ins": {"cite", "datetime"},
            "ol": {"start", "type"},
            "q": {"cite"},
            "table": {
                "align",
                "bgcolor",
                "border",
                "cellpadding",
                "cellspacing",
                "frame",
                "rules",
                "summary",
                "width",
            },
            "tbody": {"align", "char", "charoff", "valign"},
            "td": {
                "abbr",
                "align",
                "axis",
                "bgcolor",
                "char",
                "charoff",
                "colspan",
                "headers",
                "height",
                "nowrap",
                "rowspan",
                "scope",
                "valign",
                "width",
            },
            "tfoot": {"align", "char", "charoff", "valign"},
            "th": {
                "abbr",
                "align",
                "axis",
                "bgcolor",
                "char",
                "charoff",
                "colspan",
                "headers",
                "height",
                "nowrap",
                "rowspan",
                "scope",
                "valign",
                "width",
            },
            "thead": {"align", "char", "charoff", "valign"},
            "tr": {"align", "bgcolor", "char", "charoff", "valign"},
        },
    )
