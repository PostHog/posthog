from typing import Any, cast

from drf_spectacular.utils import OpenApiResponse
from rest_framework import serializers, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.request import Request
from rest_framework.response import Response

from posthog.api.mixins import validated_request
from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.auth import (
    IDJagAccessTokenAuthentication,
    OAuthAccessTokenAuthentication,
    PersonalAPIKeyAuthentication,
    SessionAuthentication,
)
from posthog.event_usage import report_user_action
from posthog.helpers.impersonation import is_impersonated
from posthog.models.user import User

from products.cohorts.backend.facade.realtime_join import RealtimeCohortsJoinState, join_state, request_join


class RealtimeCohortsJoinStateSerializer(serializers.Serializer):
    state = serializers.ChoiceField(
        choices=RealtimeCohortsJoinState.choices,
        help_text="Where this project stands in joining the real-time cohorts beta. `serving`: the project has "
        "real-time cohorts. `setting_up`: a join is in progress. `available`: a POST to `join` starts one. "
        "`not_open`: this region takes no new projects. `refused`: the project cannot join by itself, and support "
        "can turn real-time cohorts on for it. `failed`: the last join did not finish, and a join an hour later "
        "tries again.",
    )


class RealtimeCohortsViewSet(TeamAndOrgViewSetMixin, viewsets.GenericViewSet):
    scope_object = "cohort"
    # A join acts on the whole project, so access to a single cohort is not enough.
    requires_resource_level_access = True
    request_dependent_scope_actions = frozenset({"start_join"})

    def dangerously_get_required_scopes(self, request: Request, view: Any) -> list[str] | None:
        # The scope also sets the access level that access control requires on cohorts. A `:write` scope requires
        # editor access, and a `:read` scope requires viewer access. A join turns realtime on for no cohort, so viewer
        # access is enough in the app. A token needs the write scope, so that a read-only token cannot start a join,
        # which resaves cohorts.
        if self.action == "start_join" and not isinstance(request.successful_authenticator, SessionAuthentication):
            return ["cohort:write"]
        return ["cohort:read"]

    # No `required_scopes` here, because DRF gives the action's arguments to the mapped POST too, and `required_scopes`
    # takes precedence over `dangerously_get_required_scopes`. With `cohort:read` here, a read-only token could join.
    @validated_request(
        responses={200: OpenApiResponse(response=RealtimeCohortsJoinStateSerializer)},
        description="Where this project stands in joining the real-time cohorts beta.",
    )
    @action(methods=["GET"], detail=False)
    def join(self, request: Request, **kwargs: Any) -> Response:
        return self._join_state_response()

    @validated_request(
        responses={200: OpenApiResponse(response=RealtimeCohortsJoinStateSerializer)},
        description="Join the real-time cohorts beta for this project when it can join by itself, and return where "
        "it stands. A repeated call starts nothing more.",
    )
    @join.mapping.post
    def start_join(self, request: Request, **kwargs: Any) -> Response:
        if is_impersonated(request):
            raise PermissionDenied("Impersonated sessions cannot join the real-time cohorts beta.")
        # A background job's JWT has no scopes and passes the scope check, so only these credentials may join.
        if not isinstance(
            request.successful_authenticator,
            SessionAuthentication
            | PersonalAPIKeyAuthentication
            | OAuthAccessTokenAuthentication
            | IDJagAccessTokenAuthentication,
        ):
            raise PermissionDenied(
                "Join the real-time cohorts beta from the PostHog app, or with a personal API key or OAuth token."
            )
        user = cast(User, request.user)
        if request_join(self._root_team_id, requested_by_id=user.id):
            # The root project, because the task reports the join's outcome against it.
            root_team = self.team.parent_team or self.team
            report_user_action(user, "realtime cohorts join requested", team=root_team, request=request)
        return self._join_state_response()

    @property
    def _root_team_id(self) -> int:
        # Cohorts and access rows live on the root team, so a child environment joins through it.
        return self.team.parent_team_id or self.team.id

    def _join_state_response(self) -> Response:
        return Response(RealtimeCohortsJoinStateSerializer({"state": join_state(self._root_team_id)}).data)
