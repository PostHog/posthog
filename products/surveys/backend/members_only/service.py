from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction

import structlog
import posthoganalytics

from posthog.api.capture import CaptureInternalError, capture_internal
from posthog.clickhouse.query_tagging import Feature, Product, tag_queries, tags_context
from posthog.dataclasses import frozen
from posthog.models import Organization, Team, User

from products.access_control.backend.facade.user_access_control import UserAccessControl
from products.surveys.backend.members_only.decisions import (
    Anonymity,
    Answer,
    InvalidAnswer,
    ResponseRefusal,
    ResultsRefusal,
    check_answers,
    decide_response,
    decide_results_access,
)
from products.surveys.backend.models import Survey, SurveyMemberParticipation, SurveyMembersOnlyConfig
from products.surveys.backend.responses.per_question_stats import PerQuestionStats, fetch_per_question_stats

logger = structlog.get_logger(__name__)

CAPTURE_EVENT_SOURCE = "surveys_member_response"
MEMBERS_ONLY_FLAG = "surveys-members-only"


class MembersOnlySurveyNotFound(Exception):
    pass


class MemberResponseRefused(Exception):
    def __init__(self, refusal: ResponseRefusal) -> None:
        super().__init__(refusal.value)
        self.refusal = refusal


class MemberResponseInvalid(Exception):
    def __init__(self, problems: list[InvalidAnswer]) -> None:
        super().__init__("invalid answers")
        self.problems = problems


class MemberResponseUnavailable(Exception):
    pass


@frozen
class SubmittedMemberResponse:
    anonymous: bool


@frozen
class MemberSurveyResults:
    respondent_count: int
    refusal: ResultsRefusal | None
    questions: tuple[PerQuestionStats, ...] = ()


@frozen
class MembersOnlySettings:
    anonymity: Anonymity
    allow_multiple_responses: bool = False
    show_results_to_respondents: bool = True


@frozen
class MemberSurveyState:
    survey_id: str
    anonymity: Anonymity
    allow_multiple_responses: bool
    show_results_to_respondents: bool
    is_running: bool
    has_responded: bool
    can_manage: bool
    respondent_count: int


def members_only_enabled(*, user: User, organization: Organization) -> bool:
    return bool(
        posthoganalytics.feature_enabled(
            MEMBERS_ONLY_FLAG,
            str(user.distinct_id),
            groups={"organization": str(organization.id)},
            group_properties={"organization": {"id": str(organization.id)}},
        )
    )


def set_members_only(*, survey: Survey, settings: MembersOnlySettings | None) -> None:
    """Store the settings, or with None remove them so that anyone with the link can respond again."""
    configs = SurveyMembersOnlyConfig.objects.for_team(survey.team_id)
    if settings is None:
        configs.filter(survey=survey).delete()
        survey._state.fields_cache["members_only_config"] = None
        return
    config, _ = configs.update_or_create(
        survey=survey,
        defaults={
            "anonymity": settings.anonymity,
            "allow_multiple_responses": settings.allow_multiple_responses,
            "show_results_to_respondents": settings.show_results_to_respondents,
        },
        create_defaults={
            "team_id": survey.team_id,
            "anonymity": settings.anonymity,
            "allow_multiple_responses": settings.allow_multiple_responses,
            "show_results_to_respondents": settings.show_results_to_respondents,
        },
    )
    survey._state.fields_cache["members_only_config"] = config


def _members_only_survey(*, project_id: int, survey_id: str) -> Survey:
    try:
        return (
            Survey.objects.filter(team__project_id=project_id, members_only_config__isnull=False)
            .select_related("members_only_config")
            .get(id=survey_id)
        )
    except (Survey.DoesNotExist, ValueError, ValidationError) as error:
        raise MembersOnlySurveyNotFound from error


def _can_manage(survey: Survey, access_control: UserAccessControl) -> bool:
    return access_control.check_access_level_for_object(survey, "editor")


def get_member_survey_state(
    *, project_id: int, survey_id: str, user: User, access_control: UserAccessControl
) -> MemberSurveyState:
    survey = _members_only_survey(project_id=project_id, survey_id=survey_id)
    config = survey.members_only_config
    return MemberSurveyState(
        survey_id=str(survey.id),
        anonymity=Anonymity(config.anonymity),
        allow_multiple_responses=config.allow_multiple_responses,
        show_results_to_respondents=config.show_results_to_respondents,
        is_running=is_running(survey),
        has_responded=has_responded(survey=survey, user=user),
        can_manage=_can_manage(survey, access_control),
        respondent_count=respondent_count(survey),
    )


def is_running(survey: Survey) -> bool:
    return survey.start_date is not None and survey.end_date is None and not survey.archived


def has_responded(*, survey: Survey, user: User) -> bool:
    return SurveyMemberParticipation.objects.for_team(survey.team_id).filter(survey=survey, user=user).exists()


def respondent_count(survey: Survey) -> int:
    return SurveyMemberParticipation.objects.for_team(survey.team_id).filter(survey=survey).count()


def _record_participation(*, survey: Survey, user: User) -> bool:
    """Return whether this call created the record. The unique constraint decides a race."""
    try:
        with transaction.atomic():
            SurveyMemberParticipation.objects.create(team_id=survey.team_id, survey=survey, user=user)
    except IntegrityError:
        return False
    return True


def _response_properties(*, survey: Survey, answers: dict[str, str | list[str]], anonymous: bool) -> dict[str, Any]:
    properties: dict[str, Any] = {
        "$survey_id": str(survey.id),
        "$survey_name": survey.name,
        "$survey_questions": [
            {"id": str(question["id"]), "question": question.get("question", "")}
            for question in (survey.questions or [])
        ],
        "$survey_submission_id": str(uuid4()),
        "$survey_completed": True,
        "$survey_members_only": True,
        "$survey_anonymous": anonymous,
        "$geoip_disable": True,
    }
    for question_id, value in answers.items():
        properties[f"$survey_response_{question_id}"] = value
    return properties


def _capture_response(
    *, survey: Survey, team: Team, user: User, answers: dict[str, str | list[str]], anonymous: bool
) -> None:
    now = datetime.now(UTC)
    try:
        result = capture_internal(
            token=team.api_token,
            event_name="survey sent",
            event_source=CAPTURE_EVENT_SOURCE,
            # An anonymous answer gets an identity that nothing else uses, so no query joins it to a person.
            distinct_id=str(uuid4()) if anonymous else str(user.distinct_id),
            # The exact time of an anonymous answer would match the author's request in a server log.
            timestamp=now.replace(minute=0, second=0, microsecond=0) if anonymous else now,
            properties=_response_properties(survey=survey, answers=answers, anonymous=anonymous),
            # The default event id is a UUIDv7, which carries the time of the request.
            event_uuid=str(uuid4()),
            process_person_profile=not anonymous,
        )
    except CaptureInternalError as error:
        raise MemberResponseUnavailable("capture refused the response") from error
    if not result.succeeded():
        raise MemberResponseUnavailable("capture did not store the response")


def submit_member_response(
    *,
    project_id: int,
    survey_id: str,
    team: Team,
    user: User,
    answers: list[Answer],
    anonymous_requested: bool | None,
) -> SubmittedMemberResponse:
    survey = _members_only_survey(project_id=project_id, survey_id=survey_id)
    config = survey.members_only_config
    decision = decide_response(
        anonymity=Anonymity(config.anonymity),
        allow_multiple_responses=config.allow_multiple_responses,
        is_running=is_running(survey),
        has_responded=has_responded(survey=survey, user=user),
        anonymous_requested=anonymous_requested,
    )
    if decision.refusal is not None:
        raise MemberResponseRefused(decision.refusal)

    accepted, problems = check_answers(list(survey.questions or []), answers)
    if problems:
        raise MemberResponseInvalid(problems)

    created = _record_participation(survey=survey, user=user)
    if not created and not config.allow_multiple_responses:
        raise MemberResponseRefused(ResponseRefusal.ALREADY_RESPONDED)

    try:
        _capture_response(survey=survey, team=team, user=user, answers=accepted, anonymous=decision.anonymous)
    except MemberResponseUnavailable:
        # The answer was not stored, so the user must be able to send it again.
        if created:
            SurveyMemberParticipation.objects.for_team(survey.team_id).filter(survey=survey, user=user).delete()
        raise

    return SubmittedMemberResponse(anonymous=decision.anonymous)


def get_member_results(
    *, project_id: int, survey_id: str, team: Team, user: User, access_control: UserAccessControl
) -> MemberSurveyResults:
    survey = _members_only_survey(project_id=project_id, survey_id=survey_id)
    config = survey.members_only_config
    count = respondent_count(survey)
    refusal = decide_results_access(
        anonymity=Anonymity(config.anonymity),
        show_results_to_respondents=config.show_results_to_respondents,
        can_manage=_can_manage(survey, access_control),
        has_responded=has_responded(survey=survey, user=user),
        respondent_count=count,
    )
    if refusal is not None:
        return MemberSurveyResults(respondent_count=count, refusal=refusal)
    with tags_context(product=Product.SURVEYS, feature=Feature.QUERY):
        tag_queries(name="survey_member_results")
        questions = tuple(fetch_per_question_stats(survey=survey, team=team))
    return MemberSurveyResults(respondent_count=count, refusal=None, questions=questions)
