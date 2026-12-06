from typing import Any, cast

from drf_spectacular.utils import OpenApiResponse, extend_schema
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import APIException, NotFound, ValidationError
from rest_framework.permissions import BasePermission
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.throttling import UserRateThrottle
from rest_framework.views import APIView

from posthog.api.mixins import ValidatedRequest, validated_request
from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.exceptions import Conflict
from posthog.models import User

from products.surveys.backend.facade.api import (
    MemberResponseAnonymity,
    MemberResponseAnswer,
    MemberResponseInvalid,
    MemberResponseRefusal,
    MemberResponseRefused,
    MemberResponseUnavailable,
    MemberResultsRefusal,
    MembersOnlySurveyNotFound,
    MemberSurveyResults,
    get_member_results,
    get_member_survey_state,
    members_only_enabled,
    submit_member_response,
)

REFUSAL_MESSAGES: dict[MemberResponseRefusal, str] = {
    MemberResponseRefusal.NOT_RUNNING: "This survey is not taking responses.",
    MemberResponseRefusal.ALREADY_RESPONDED: "You have already responded to this survey.",
    MemberResponseRefusal.ANONYMOUS_NOT_ALLOWED: "This survey does not take anonymous responses.",
    MemberResponseRefusal.NAMED_NOT_ALLOWED: "This survey takes anonymous responses only.",
}


class MembersOnlySurveysEnabled(BasePermission):
    message = "Members-only surveys are not available for this organization."

    def has_permission(self, request: Request, view: APIView) -> bool:
        user = request.user
        if not isinstance(user, User):
            return False
        return members_only_enabled(user=user, organization=cast(Any, view).organization)


class MemberResponseServiceUnavailable(APIException):
    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    default_detail = "Could not save your response. Try again."


class MemberResponseConflict(Conflict):
    default_detail = "This response was not accepted."


class MemberResponseThrottle(UserRateThrottle):
    rate = "30/minute"


class MemberResponseErrorSerializer(serializers.Serializer):
    type = serializers.CharField(help_text="Error category.")
    code = serializers.CharField(help_text="Machine-readable error code.")
    detail = serializers.CharField(help_text="Human-readable error detail.")
    attr = serializers.CharField(allow_null=True, help_text="Request field associated with the error, if any.")


class MemberSurveyStateSerializer(serializers.Serializer):
    survey_id = serializers.UUIDField(help_text="Survey identifier.")
    anonymity = serializers.ChoiceField(
        choices=MemberResponseAnonymity.choices,
        help_text=(
            "Who a response is attributed to. `named` stores the respondent, `anonymous` never does, "
            "and `respondent_choice` lets each respondent decide."
        ),
    )
    allow_multiple_responses = serializers.BooleanField(help_text="Whether one person can respond more than once.")
    show_results_to_respondents = serializers.BooleanField(
        help_text="Whether a person who has responded can see the aggregated results."
    )
    is_running = serializers.BooleanField(help_text="Whether the survey takes responses now.")
    has_responded = serializers.BooleanField(help_text="Whether the current user has responded.")
    can_manage = serializers.BooleanField(help_text="Whether the current user can edit or stop the survey.")
    respondent_count = serializers.IntegerField(help_text="Number of people who have responded.")


class MemberResponseAnswerSerializer(serializers.Serializer):
    question_id = serializers.CharField(max_length=100, help_text="Identifier of the question this answers.")
    value = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=4000,
        help_text="Answer to an open, rating or single_choice question. Send a rating as a whole number.",
    )
    values = serializers.ListField(
        child=serializers.CharField(max_length=4000),
        required=False,
        max_length=50,
        help_text="Selected choices of a multiple_choice question.",
    )


class MemberResponseRequestSerializer(serializers.Serializer):
    answers = MemberResponseAnswerSerializer(many=True, help_text="One entry for each answered question.")
    anonymous = serializers.BooleanField(
        required=False,
        allow_null=True,
        default=None,
        help_text=(
            "Whether to respond anonymously. Only read when the survey's anonymity is `respondent_choice`, "
            "where an omitted value means anonymous."
        ),
    )


class MemberResponseResultSerializer(serializers.Serializer):
    accepted = serializers.BooleanField(help_text="Whether the response was stored.")
    anonymous = serializers.BooleanField(help_text="Whether the response was stored without its author.")


class MemberSurveyQuestionResultSerializer(serializers.Serializer):
    question_id = serializers.CharField(help_text="Identifier of the question.")
    question_text = serializers.CharField(help_text="Question text.")
    question_type = serializers.CharField(help_text="Question type.")
    response_count = serializers.IntegerField(help_text="Number of responses that answered this question.")
    distribution = serializers.DictField(
        child=serializers.IntegerField(),
        help_text="Number of responses for each rating or choice. Empty for open questions.",
    )
    average = serializers.FloatField(allow_null=True, help_text="Mean rating, for rating questions.")


class MemberSurveyResultsSerializer(serializers.Serializer):
    respondent_count = serializers.IntegerField(help_text="Number of people who have responded.")
    hidden_reason = serializers.ChoiceField(
        choices=MemberResultsRefusal.choices,
        allow_null=True,
        help_text="Why the results are hidden from the current user, or null when they are shown.",
    )
    questions = MemberSurveyQuestionResultSerializer(
        many=True, help_text="Aggregated results for each question. Empty when the results are hidden."
    )


def _results_payload(results: MemberSurveyResults) -> dict[str, Any]:
    return {
        "respondent_count": results.respondent_count,
        "hidden_reason": results.refusal.value if results.refusal else None,
        "questions": [
            {
                "question_id": stats.question_id,
                "question_text": stats.question_text,
                "question_type": stats.question_type,
                "response_count": stats.response_count,
                "distribution": stats.distribution,
                "average": stats.average,
            }
            for stats in results.questions
        ],
    }


class SurveyMemberResponseViewSet(TeamAndOrgViewSetMixin, viewsets.GenericViewSet):
    scope_object = "survey"
    permission_classes = [MembersOnlySurveysEnabled]
    serializer_class = MemberSurveyStateSerializer
    pagination_class = None
    lookup_field = "id"

    def handle_exception(self, exc: Exception) -> Response:
        if isinstance(exc, MembersOnlySurveyNotFound):
            exc = NotFound()
        return super().handle_exception(exc)

    @extend_schema(
        responses={200: MemberSurveyStateSerializer, 404: OpenApiResponse(response=MemberResponseErrorSerializer)},
        summary="Get the response state of a members-only survey",
        description=(
            "Returns the members-only settings of a survey and whether the current user has responded. "
            "Returns 404 for a survey that anyone with the link can answer."
        ),
    )
    def retrieve(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        state = get_member_survey_state(
            project_id=self.team.project_id,
            survey_id=self.kwargs["id"],
            user=cast(User, request.user),
            access_control=self.user_access_control,
        )
        return Response(MemberSurveyStateSerializer(state).data)

    @validated_request(
        request_serializer=MemberResponseRequestSerializer,
        responses={
            201: OpenApiResponse(response=MemberResponseResultSerializer),
            400: OpenApiResponse(response=MemberResponseErrorSerializer),
            409: OpenApiResponse(response=MemberResponseErrorSerializer),
            503: OpenApiResponse(response=MemberResponseErrorSerializer),
        },
        summary="Respond to a members-only survey",
        description=(
            "Stores the current user's response. An anonymous response is stored without the user, "
            "and the record that the user responded holds no answer and no time."
        ),
    )
    @action(
        methods=["POST"],
        detail=True,
        required_scopes=["survey:write"],
        throttle_classes=[MemberResponseThrottle],
    )
    def respond(self, request: ValidatedRequest, *args: Any, **kwargs: Any) -> Response:
        data = request.validated_data
        answers = [
            MemberResponseAnswer(
                question_id=entry["question_id"],
                value=entry.get("value"),
                values=tuple(entry["values"]) if "values" in entry else None,
            )
            for entry in data["answers"]
        ]
        try:
            submitted = submit_member_response(
                project_id=self.team.project_id,
                survey_id=self.kwargs["id"],
                team=self.team,
                user=cast(User, request.user),
                answers=answers,
                anonymous_requested=data["anonymous"],
            )
        except MemberResponseInvalid as error:
            raise ValidationError(
                {"answers": [f"{problem.question_id}: {problem.reason}" for problem in error.problems]}
            ) from error
        except MemberResponseRefused as error:
            raise MemberResponseConflict(detail=REFUSAL_MESSAGES[error.refusal], code=error.refusal.value) from error
        except MemberResponseUnavailable as error:
            raise MemberResponseServiceUnavailable from error

        return Response(
            MemberResponseResultSerializer({"accepted": True, "anonymous": submitted.anonymous}).data,
            status=status.HTTP_201_CREATED,
        )

    @extend_schema(
        responses={
            200: MemberSurveyResultsSerializer,
            404: OpenApiResponse(response=MemberResponseErrorSerializer),
        },
        summary="Get the results of a members-only survey",
        description=(
            "Returns aggregated answers for each question. The results are hidden, with a reason, until the "
            "current user is allowed to see them."
        ),
    )
    @action(methods=["GET"], detail=True, required_scopes=["survey:read"])
    def results(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        results = get_member_results(
            project_id=self.team.project_id,
            survey_id=self.kwargs["id"],
            team=self.team,
            user=cast(User, request.user),
            access_control=self.user_access_control,
        )
        return Response(MemberSurveyResultsSerializer(_results_payload(results)).data)
