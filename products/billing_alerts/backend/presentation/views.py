from __future__ import annotations

from collections.abc import Callable
from typing import Any, TypeVar, cast
from uuid import UUID

import structlog
from drf_spectacular.utils import OpenApiResponse, extend_schema
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import APIException, NotFound, ValidationError
from rest_framework.pagination import LimitOffsetPagination
from rest_framework.request import Request
from rest_framework.response import Response

from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.event_usage import report_user_action
from posthog.exceptions import as_drf_validation_error
from posthog.models.user import User
from posthog.permissions import OrganizationAdminReadPermissions, PostHogFeatureFlagPermission

from products.alerts_platform.backend.facade.contracts import AlertDestinationValidationError, InvalidPlatformAlertEdit
from products.billing_alerts.backend.facade import api as billing_alerts_api
from products.billing_alerts.backend.facade.contracts import (
    BillingAlertCheckFailed,
    BillingAlertDestinationChanges,
    BillingAlertDestinationRefused,
    BillingAlertHomeTeamUnavailable,
    BillingAlertNewDestination,
    BillingAlertNotFound,
    BillingAlertWrite,
)
from products.billing_alerts.backend.presentation.serializers import (
    BillingAlertCheckNowResponseSerializer,
    BillingAlertConfigurationSerializer,
    BillingAlertDestinationSerializer,
    BillingAlertEventKind,
    BillingAlertEventSerializer,
    BillingAlertMuteSerializer,
)
from products.billing_alerts.backend.presentation.throttles import BillingAlertCheckNowThrottle

MAX_EVENTS = 100

logger = structlog.get_logger(__name__)

T = TypeVar("T")


class ServiceUnavailable(APIException):
    status_code = status.HTTP_503_SERVICE_UNAVAILABLE


class BillingAlertPagination(LimitOffsetPagination):
    default_limit = 30
    max_limit = 100


def _write_errors(write: Callable[[], T]) -> T:
    """Runs a platform write, turning its refusals into the responses the page shows."""
    try:
        return write()
    except BillingAlertNotFound:
        raise NotFound()
    except InvalidPlatformAlertEdit as error:
        raise ValidationError({error.field_name: str(error)})
    except AlertDestinationValidationError as error:
        raise as_drf_validation_error(error)
    except (BillingAlertDestinationRefused, BillingAlertHomeTeamUnavailable, BillingAlertCheckFailed) as error:
        raise ValidationError(str(error))


def _new_destinations(changes: dict[str, Any]) -> tuple[BillingAlertNewDestination, ...]:
    return tuple(BillingAlertNewDestination(**destination) for destination in changes.get("create", []))


# x-internal removes these operations from the public API docs because the API is behind the
# `billing-alerts` flag. Codegen still includes them, so the frontend types stay.
@extend_schema(tags=["billing"], extensions={"x-internal": True})
class BillingAlertViewSet(TeamAndOrgViewSetMixin, viewsets.ViewSet):
    scope_object = "organization"
    lookup_field = "id"
    serializer_class = BillingAlertConfigurationSerializer
    pagination_class = BillingAlertPagination
    # Server-side rollout boundary: the flag is a hard boundary, not just a UI toggle.
    posthog_feature_flag = "billing-alerts"
    permission_classes = [OrganizationAdminReadPermissions, PostHogFeatureFlagPermission]

    def _alert_id(self) -> UUID:
        return serializers.UUIDField().run_validation(self.kwargs["id"])

    def _user(self) -> User:
        return cast(User, self.request.user)

    @extend_schema(
        responses={200: BillingAlertConfigurationSerializer(many=True)},
        description="List the organization's billing alerts, newest first.",
    )
    def list(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        paginator = BillingAlertPagination()
        limit = paginator.get_limit(request) or BillingAlertPagination.default_limit
        offset = paginator.get_offset(request)
        page = billing_alerts_api.list_alerts(organization_id=self.organization.id, limit=limit, offset=offset)
        paginator.limit, paginator.offset, paginator.count, paginator.request = limit, offset, page.total, request
        return paginator.get_paginated_response(BillingAlertConfigurationSerializer(page.alerts, many=True).data)

    @extend_schema(responses={200: BillingAlertConfigurationSerializer}, description="Get one billing alert.")
    def retrieve(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        alert = _write_errors(
            lambda: billing_alerts_api.get_alert(organization_id=self.organization.id, alert_id=self._alert_id())
        )
        return Response(BillingAlertConfigurationSerializer(alert).data)

    @extend_schema(
        request=BillingAlertConfigurationSerializer,
        responses={201: BillingAlertConfigurationSerializer},
        description="Create a billing alert. It is checked every hour against the organization's billing-period "
        "total. Billing data can lag, because usage reports settle once a day.",
    )
    def create(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        serializer = BillingAlertConfigurationSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        user = self._user()
        alert = _write_errors(
            lambda: billing_alerts_api.create_alert(
                organization_id=self.organization.id,
                preferred_team_id=user.current_team_id,
                name=data["name"],
                enabled=data["enabled"],
                metric=data["metric"],
                threshold_value=data["threshold_value"],
                destinations=_new_destinations(data.get("destination_changes", {})),
                created_by_id=user.id,
            )
        )
        report_user_action(user, "billing alert created", request=request)
        return Response(BillingAlertConfigurationSerializer(alert).data, status=status.HTTP_201_CREATED)

    @extend_schema(
        request=BillingAlertConfigurationSerializer(partial=True),
        responses={200: BillingAlertConfigurationSerializer},
        description="Change the supplied fields of a billing alert, and add or remove destinations in the same "
        "transaction.",
    )
    def partial_update(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        serializer = BillingAlertConfigurationSerializer(data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        changes = data.get("destination_changes", {})
        alert = _write_errors(
            lambda: billing_alerts_api.update_alert(
                organization_id=self.organization.id,
                alert_id=self._alert_id(),
                write=BillingAlertWrite(
                    name=data.get("name"),
                    enabled=data.get("enabled"),
                    metric=data.get("metric"),
                    threshold_value=data.get("threshold_value"),
                ),
                destination_changes=BillingAlertDestinationChanges(
                    create=_new_destinations(changes), delete=tuple(changes.get("delete", []))
                ),
            )
        )
        report_user_action(self._user(), "billing alert updated", request=request)
        return Response(BillingAlertConfigurationSerializer(alert).data)

    @extend_schema(responses={204: None}, description="Delete a billing alert and its destinations.")
    def destroy(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        alert_id = self._alert_id()
        _write_errors(lambda: billing_alerts_api.delete_alert(organization_id=self.organization.id, alert_id=alert_id))
        report_user_action(self._user(), "billing alert deleted", {"alert_id": str(alert_id)}, request=request)
        return Response(status=status.HTTP_204_NO_CONTENT)

    @extend_schema(
        request=BillingAlertMuteSerializer,
        responses={200: BillingAlertConfigurationSerializer},
        description="Mute a billing alert until a time, or clear the mute. A firing ends when the mute starts.",
    )
    @action(detail=True, methods=["POST"], url_path="mute", required_scopes=["organization:write"])
    def mute(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        serializer = BillingAlertMuteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        until = serializer.validated_data["until"]
        alert = _write_errors(
            lambda: billing_alerts_api.mute_alert(
                organization_id=self.organization.id, alert_id=self._alert_id(), until=until
            )
        )
        report_user_action(
            self._user(),
            "billing alert muted",
            {"alert_id": str(alert.configuration.id), "unmute": until is None},
            request=request,
        )
        return Response(BillingAlertConfigurationSerializer(alert).data)

    @extend_schema(
        responses={200: BillingAlertDestinationSerializer(many=True)},
        description="List the notification destinations of a billing alert.",
    )
    @action(
        detail=True,
        methods=["GET"],
        url_path="destinations",
        pagination_class=None,
        required_scopes=["organization:read"],
    )
    def destinations(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        destinations = _write_errors(
            lambda: billing_alerts_api.list_alert_destinations(
                organization_id=self.organization.id, alert_id=self._alert_id()
            )
        )
        return Response(BillingAlertDestinationSerializer(destinations, many=True).data)

    @extend_schema(
        responses={
            200: BillingAlertEventSerializer(many=True),
            503: OpenApiResponse(description="The alert's history could not be read. Try again shortly."),
        },
        description="List the last 30 days of checks that moved this billing alert's state or failed, and the "
        "changes people made to it, newest first.",
    )
    @action(
        detail=True, methods=["GET"], url_path="events", pagination_class=None, required_scopes=["organization:read"]
    )
    def events(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        alert_id = self._alert_id()
        try:
            read = _write_errors(
                lambda: billing_alerts_api.alert_events(
                    organization_id=self.organization.id, alert_id=alert_id, limit=MAX_EVENTS
                )
            )
        except APIException:
            raise
        except Exception as error:
            logger.exception("Billing alert history read failed", alert_id=str(alert_id))
            raise ServiceUnavailable("The alert's history could not be read. Try again shortly.") from error
        events: list[dict[str, Any]] = [
            *(
                {
                    "occurred_at": check.occurred_at,
                    "kind": BillingAlertEventKind.CHECK,
                    "previous_state": check.previous_state,
                    "state": check.state,
                    "value": check.value,
                    "error_message": check.error_message,
                }
                for check in read.checks.events
            ),
            *(
                {
                    "occurred_at": change.occurred_at,
                    "kind": change.kind.value,
                    "previous_state": change.previous_state,
                    "state": change.state,
                    "value": None,
                    "error_message": None,
                }
                for change in read.changes.changes
            ),
        ]
        events.sort(key=lambda event: event["occurred_at"], reverse=True)
        return Response(BillingAlertEventSerializer(events[:MAX_EVENTS], many=True).data)

    @extend_schema(
        request=None,
        responses={200: BillingAlertCheckNowResponseSerializer},
        description="Read the organization's billing-period total now and compare it with this alert's threshold. "
        "It records nothing and sends no notifications, whether the alert is on or paused.",
    )
    @action(
        detail=True,
        methods=["POST"],
        url_path="check_now",
        required_scopes=["organization:write"],
        throttle_classes=[BillingAlertCheckNowThrottle],
    )
    def check_now(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        alert_id = self._alert_id()
        check = _write_errors(
            lambda: billing_alerts_api.check_alert(organization_id=self.organization.id, alert_id=alert_id)
        )
        report_user_action(self._user(), "billing alert checked now", {"alert_id": str(alert_id)}, request=request)
        return Response(
            BillingAlertCheckNowResponseSerializer(
                {"current_value": check.current_value, "threshold_breached": check.threshold_breached}
            ).data
        )
