from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from django.db.models import QuerySet

from posthog.models.jsonb_path import jsonb_path_exists
from posthog.resource_references.contracts import EventMatch, ReferencingResource

from products.access_control.backend.facade.user_access_control import UserAccessControl
from products.surveys.backend.desktop_feedback import (
    DesktopFeedbackUnavailable,
    read_desktop_feedback_media,
    submit_desktop_feedback,
)
from products.surveys.backend.models import Survey
from products.surveys.backend.responses.linked import (
    LinkedResponseUnavailable,
    LinkedSurveyAnswer,
    LinkedSurveyResponse,
    LinkedSurveyResponses,
    RatingScale,
    SurveyRef,
    UnansweredSurvey,
    get_survey_responses_linked_to,
)

__all__ = [
    "DesktopFeedbackUnavailable",
    "existing_survey_ids",
    "surveys_referencing_event",
    "survey_summaries",
    "SurveySummary",
    "LinkedResponseUnavailable",
    "LinkedSurveyAnswer",
    "LinkedSurveyResponse",
    "LinkedSurveyResponses",
    "RatingScale",
    "SurveyRef",
    "UnansweredSurvey",
    "get_survey_responses_linked_to",
    "read_desktop_feedback_media",
    "submit_desktop_feedback",
]


@dataclass(frozen=True)
class SurveySummary:
    id: UUID
    name: str
    created_at: datetime
    start_date: datetime | None
    end_date: datetime | None
    linked_flag_id: int | None
    archived: bool


def existing_survey_ids(
    survey_ids: Collection[UUID],
    *,
    team_id: int,
    access_control: UserAccessControl | None = None,
) -> set[UUID]:
    return set(
        _linkable_surveys(survey_ids, team_id=team_id, access_control=access_control).values_list("id", flat=True)
    )


def survey_summaries(
    survey_ids: Collection[UUID], *, team_id: int, access_control: UserAccessControl
) -> list[SurveySummary]:
    rows = _linkable_surveys(survey_ids, team_id=team_id, access_control=access_control).values(
        "id", "name", "created_at", "start_date", "end_date", "linked_flag_id", "archived"
    )
    return [SurveySummary(**row) for row in rows]


# A survey shows on its trigger events, `events.values[].name`, and a pending survey stops on its cancel events,
# `cancelEvents.values[].name`. It can also show on its trigger actions, `actions.values[].id`.
_CONDITIONS_EVENT_JSONPATH = (
    "$ ? (exists(@.events.values[*] ? (@.name == $event))"
    " || exists(@.cancelEvents.values[*] ? (@.name == $event))"
    " || exists(@.actions.values[*] ? (@.id == $action_ids[*] || @.id == $action_id_strs[*])))"
)


def surveys_referencing_event(*, project_id: int, match: EventMatch, limit: int) -> list[ReferencingResource]:
    """Up to `limit` surveys of the project, not archived, that the event or one of its actions shows or cancels.

    Newest first.
    """
    rows = (
        Survey.objects.filter(team__project_id=project_id, archived=False)
        .filter(jsonb_path_exists("conditions", _CONDITIONS_EVENT_JSONPATH, match.jsonpath_vars()))
        .order_by("-created_at", "id")
        .values("id", "team_id", "name", "created_at", "created_by_id")
    )
    return [
        ReferencingResource(
            id=str(row["id"]),
            url_id=str(row["id"]),
            team_id=row["team_id"],
            name=row["name"],
            created_at=row["created_at"],
            created_by_id=row["created_by_id"],
        )
        for row in rows[:limit]
    ]


def _linkable_surveys(
    survey_ids: Collection[UUID], *, team_id: int, access_control: UserAccessControl | None
) -> QuerySet[Survey]:
    queryset = Survey.objects.filter(team_id=team_id, id__in=list(survey_ids)).exclude(product_tour__isnull=False)
    if access_control is not None:
        queryset = access_control.filter_queryset_by_access_level(queryset, include_all_if_admin=True)
    return queryset
