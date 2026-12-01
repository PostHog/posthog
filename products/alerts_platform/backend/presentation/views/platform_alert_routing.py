"""Team-wide receivers, and the routes that send an alert to them by its labels.

Routing runs alongside an alert's own destinations, for every alert on the team whose labels a route
matches. Both endpoints answer only while the routing flag is on for the team.
"""

from typing import Any, Literal, cast

from django.db import models, transaction

from drf_spectacular.utils import OpenApiResponse, extend_schema
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.permissions import SAFE_METHODS, BasePermission
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.event_usage import report_user_action
from posthog.exceptions import as_drf_validation_error
from posthog.models import User
from posthog.permissions import FEATURE_FLAG_REQUIRED_ERROR_CODE
from posthog.scopes.catalog import APIScopeObject

from products.alerts_platform.backend.facade import api as platform_api
from products.alerts_platform.backend.facade.api import redact_destination_data
from products.alerts_platform.backend.facade.contracts import (
    INCIDENT_IO_ALERT_SOURCE_CONFIG_ID_RE,
    ROUTABLE_DESTINATION_TYPES,
    ROUTING_FLAG,
    AlertDestinationValidationError,
    AlertEventKind,
    AlertReceiverEdit,
    AlertRouteEdit,
    RouteMatcher,
    StoredAlertReceiver,
    StoredAlertRoute,
    UnknownAlertRouting,
)
from products.alerts_platform.backend.presentation.views.platform_alert import (
    PLATFORM_ALERTS_FLAG,
    SOURCE_KIND_RESOURCE,
    platform_flag_enabled,
    resource_permitted,
)
from products.alerts_platform.backend.presentation.views.platform_alert_destinations import (
    PagerDutyRegionChoices,
    PagerDutySeverityChoices,
    PlatformAlertDestinationEventKind,
    check_pagerduty_routing_key,
    check_slack_workspace,
    destination_data,
)

# TextChoices supports this functional API at runtime, but its type stubs only describe member
# construction. The OpenAPI enum is named after this class. It must not list the same types as the
# destinations' own choices class, or the two collide in the OpenAPI enum names.
AlertReceiverType = cast(Any, models.TextChoices)(
    "AlertReceiverType",
    [(member.name, (member.value, member.label)) for member in ROUTABLE_DESTINATION_TYPES],
)
_DESTINATION_FIELDS = (
    "type",
    "slack_workspace_id",
    "slack_channel_id",
    "slack_channel_name",
    "webhook_url",
    "pagerduty_routing_key",
    "pagerduty_severity",
    "pagerduty_region",
    "incident_io_alert_source_config_id",
    "incident_io_secret",
)


class PlatformAlertRoutingFlagPermission(BasePermission):
    message = f"This action requires feature flags {PLATFORM_ALERTS_FLAG!r} and {ROUTING_FLAG!r}."
    code = FEATURE_FLAG_REQUIRED_ERROR_CODE

    def has_permission(self, request: Request, view: APIView) -> bool:
        assert isinstance(view, TeamAndOrgViewSetMixin)
        return all(platform_flag_enabled(request, view.team, flag) for flag in (PLATFORM_ALERTS_FLAG, ROUTING_FLAG))


class PlatformAlertRoutingSourceAccessPermission(BasePermission):
    """A route can send any alert on the project to its receiver, so changing routing needs an organization admin,
    the only role that object-level access rules (such as a deny on one insight) never restrict. Reading routing shows
    no alert data, so it needs view access to every alert source. A token also needs the scope for every source."""

    message = "Only organization admins can change alert routing. Reading it needs access to every alert source."
    _RESOURCES: tuple[APIScopeObject, ...] = tuple(sorted(set(SOURCE_KIND_RESOURCE.values())))

    def has_permission(self, request: Request, view: APIView) -> bool:
        assert isinstance(view, TeamAndOrgViewSetMixin)
        reads = request.method in SAFE_METHODS or getattr(view, "action", None) in getattr(
            view, "scope_object_read_actions", ()
        )
        if not reads and not view.user_access_control.is_organization_admin:
            return False
        return all(
            resource_permitted(
                request,
                view.user_access_control,
                resource,
                "viewer" if reads else "editor",
                "read" if reads else "write",
            )
            for resource in self._RESOURCES
        )


class AlertReceiverSerializer(serializers.Serializer):
    id = serializers.UUIDField(help_text="ID of the receiver. Routes name it in receiver_id.")
    name = serializers.CharField(help_text="Name of the receiver, unique in the project.")
    type = serializers.ChoiceField(choices=AlertReceiverType.choices, help_text="Notification destination type.")
    enabled = serializers.BooleanField(
        help_text="Whether routes send to this receiver. A disabled receiver gets nothing."
    )
    route_count = serializers.IntegerField(
        help_text="How many routes send to this receiver. Deleting the receiver deletes them."
    )
    slack_workspace_id = serializers.IntegerField(
        required=False, help_text="Integration ID of the Slack workspace. Set when type=slack."
    )
    slack_channel_id = serializers.CharField(required=False, help_text="Slack channel ID. Set when type=slack.")
    slack_channel_name = serializers.CharField(
        required=False, help_text="Human-readable Slack channel name. Set when type=slack."
    )
    webhook_url = serializers.CharField(
        required=False,
        help_text="Webhook endpoint reduced to scheme and host. The path, query and userinfo carry the secret.",
    )
    pagerduty_routing_key = serializers.CharField(
        required=False, help_text="PagerDuty integration key reduced to its last four characters."
    )
    pagerduty_severity = serializers.ChoiceField(
        choices=PagerDutySeverityChoices.choices,
        required=False,
        help_text="Severity of the PagerDuty incident. Unset means critical.",
    )
    pagerduty_region = serializers.ChoiceField(
        choices=PagerDutyRegionChoices.choices,
        required=False,
        help_text="PagerDuty service region the events go to. Unset means us.",
    )
    incident_io_alert_source_config_id = serializers.CharField(
        required=False, help_text="ID of the incident.io HTTP alert source the events go to."
    )
    incident_io_secret = serializers.CharField(
        required=False, help_text="incident.io alert source secret reduced to its last four characters."
    )


class AlertReceiverWriteSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=255, help_text="Name of the receiver, unique in the project.")
    enabled = serializers.BooleanField(
        required=False, help_text="Whether routes send to this receiver. Defaults to true."
    )
    type = serializers.ChoiceField(choices=AlertReceiverType.choices, help_text="Notification destination type.")
    slack_workspace_id = serializers.IntegerField(
        required=False, help_text="Integration ID for the Slack workspace. Required when type=slack."
    )
    slack_channel_id = serializers.CharField(required=False, help_text="Slack channel ID. Required when type=slack.")
    slack_channel_name = serializers.CharField(
        required=False, allow_blank=True, help_text="Human-readable channel name for display."
    )
    webhook_url = serializers.URLField(
        required=False,
        help_text="HTTPS endpoint to post to. Required for webhook, teams and discord. Send it again on every "
        "update that changes the destination, because reads return it redacted.",
    )
    # No defaults: a default would arrive on a rename too, and replace the stored destination.
    pagerduty_routing_key = serializers.CharField(
        required=False,
        trim_whitespace=True,
        help_text="Integration key of a PagerDuty Events API v2 integration. Required when type=pagerduty. Send it "
        "again on every update that changes the destination, because reads return it redacted.",
    )
    pagerduty_severity = serializers.ChoiceField(
        choices=PagerDutySeverityChoices.choices,
        required=False,
        help_text="Severity PagerDuty records on the incident. Used when type=pagerduty. Defaults to critical.",
    )
    pagerduty_region = serializers.ChoiceField(
        choices=PagerDutyRegionChoices.choices,
        required=False,
        help_text="PagerDuty service region of the account. Used when type=pagerduty. Defaults to us.",
    )
    incident_io_alert_source_config_id = serializers.RegexField(
        INCIDENT_IO_ALERT_SOURCE_CONFIG_ID_RE,
        required=False,
        error_messages={"invalid": "Enter the 26-character ID of an incident.io HTTP alert source."},
        help_text="ID of an incident.io HTTP alert source, the last part of its URL. Required when type=incident_io.",
    )
    incident_io_secret = serializers.CharField(
        required=False,
        trim_whitespace=True,
        help_text="Secret of the incident.io HTTP alert source, sent as a bearer token. Required when "
        "type=incident_io. Send it again on every update that changes the destination, because reads return it "
        "redacted.",
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        sent = [key for key in _DESTINATION_FIELDS if key in attrs]
        if sent and "type" not in attrs:
            raise ValidationError({"type": "Send the type with the destination fields it goes with."})
        data = destination_data(attrs) if sent else None
        if data is not None:
            check_pagerduty_routing_key(data)
        return {"name": attrs.get("name"), "enabled": attrs.get("enabled"), "data": data}


class AlertRouteMatcherSerializer(serializers.Serializer):
    # The wire name matches the stored matcher shape. It shadows `Field.label`, the field's display title.
    label = serializers.CharField(help_text="Name of an alert label, such as team.")  # type: ignore[assignment]  # ty: ignore[invalid-assignment]
    value = serializers.CharField(help_text="The value the label must equal, such as checkout.")


_MATCHERS_HELP = (
    "Label conditions, all of which must hold for an alert to match. An empty list matches every alert in the project."
)
_EVENT_KINDS_HELP = (
    "The alert transitions the receiver hears about through this route. An incident receiver, PagerDuty or "
    "incident.io, hears the trigger and resolve of every firing, whatever this lists."
)


class AlertRouteSerializer(serializers.Serializer):
    id = serializers.UUIDField(help_text="ID of the route.")
    receiver_id = serializers.UUIDField(help_text="ID of the receiver this route sends to.")
    matchers = AlertRouteMatcherSerializer(many=True, help_text=_MATCHERS_HELP)
    event_kinds = serializers.ListField(
        child=serializers.ChoiceField(choices=PlatformAlertDestinationEventKind.choices), help_text=_EVENT_KINDS_HELP
    )
    enabled = serializers.BooleanField(help_text="Whether this route sends.")


class AlertRouteWriteSerializer(serializers.Serializer):
    receiver_id = serializers.UUIDField(help_text="ID of the receiver this route sends to.")
    matchers = AlertRouteMatcherSerializer(many=True, required=False, help_text=_MATCHERS_HELP)
    event_kinds = serializers.ListField(
        child=serializers.ChoiceField(choices=PlatformAlertDestinationEventKind.choices),
        required=False,
        min_length=1,
        help_text=f"{_EVENT_KINDS_HELP} Defaults to every kind.",
    )
    enabled = serializers.BooleanField(required=False, help_text="Whether this route sends. Defaults to true.")


class AlertRouteMatchingRequestSerializer(serializers.Serializer):
    labels = serializers.DictField(
        child=serializers.CharField(allow_blank=True),
        help_text='The alert\'s labels, by name, such as {"team": "checkout"}. Unsaved labels work too.',
    )


class AlertRouteMatchSerializer(serializers.Serializer):
    route = AlertRouteSerializer(help_text="A route these labels match.")
    receiver = AlertReceiverSerializer(help_text="The receiver the route sends to.")


def _serialized_receiver(receiver: StoredAlertReceiver) -> dict[str, Any]:
    return {
        "id": receiver.id,
        "name": receiver.name,
        "enabled": receiver.enabled,
        "route_count": receiver.route_count,
        **redact_destination_data(receiver.data),
    }


def _serialized_route(route: StoredAlertRoute) -> dict[str, Any]:
    return {
        "id": route.id,
        "receiver_id": route.receiver_id,
        "matchers": [{"label": matcher.label, "value": matcher.value} for matcher in route.matchers],
        "event_kinds": [kind.value for kind in route.event_kinds],
        "enabled": route.enabled,
    }


_NOT_FOUND = OpenApiResponse(description="No receiver or route with this ID in the project.")
_INVALID = OpenApiResponse(description="The settings are invalid.")


class _RoutingViewSet(TeamAndOrgViewSetMixin, viewsets.GenericViewSet):
    scope_object = "alert"
    permission_classes = [PlatformAlertRoutingFlagPermission, PlatformAlertRoutingSourceAccessPermission]
    pagination_class = None

    def _track(self, event: str, properties: dict[str, Any]) -> None:
        # Robust, so an analytics failure, such as a malformed Referer, cannot fail a write that committed.
        transaction.on_commit(
            lambda: report_user_action(
                cast(User, self.request.user), event, properties, team=self.team, request=self.request
            ),
            robust=True,
        )


class PlatformAlertReceiverViewSet(_RoutingViewSet):
    serializer_class = AlertReceiverSerializer

    @extend_schema(responses=AlertReceiverSerializer(many=True), description="List the project's alert receivers.")
    def list(self, request: Request, **kwargs: Any) -> Response:
        receivers = platform_api.list_alert_receivers(team_id=self.team_id)
        return Response(AlertReceiverSerializer([_serialized_receiver(r) for r in receivers], many=True).data)

    @extend_schema(
        request=AlertReceiverWriteSerializer,
        responses={201: AlertReceiverSerializer, 400: _INVALID},
        description="Add a receiver that routes can send alerts to.",
    )
    def create(self, request: Request, **kwargs: Any) -> Response:
        serializer = AlertReceiverWriteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        edit = AlertReceiverEdit(**serializer.validated_data)
        if edit.data is not None:
            check_slack_workspace(self.team_id, edit.data)
        try:
            created = platform_api.create_alert_receiver(team_id=self.team_id, edit=edit)
        except AlertDestinationValidationError as error:
            raise as_drf_validation_error(error)
        self._track("alert receiver created", {"type": created.data["type"]})
        return Response(AlertReceiverSerializer(_serialized_receiver(created)).data, status=status.HTTP_201_CREATED)

    @extend_schema(
        request=AlertReceiverWriteSerializer(partial=True),
        responses={200: AlertReceiverSerializer, 400: _INVALID, 404: _NOT_FOUND},
        description="Change a receiver. Destination fields replace the stored destination and need the type.",
    )
    def partial_update(self, request: Request, pk: str, **kwargs: Any) -> Response:
        receiver_id = serializers.UUIDField().run_validation(pk)
        serializer = AlertReceiverWriteSerializer(data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        edit = AlertReceiverEdit(**serializer.validated_data)
        if edit.data is not None:
            check_slack_workspace(self.team_id, edit.data)
        try:
            updated = platform_api.update_alert_receiver(team_id=self.team_id, receiver_id=receiver_id, edit=edit)
        except UnknownAlertRouting:
            raise NotFound()
        except AlertDestinationValidationError as error:
            raise as_drf_validation_error(error)
        self._track("alert receiver updated", {"type": updated.data["type"]})
        return Response(AlertReceiverSerializer(_serialized_receiver(updated)).data)

    @extend_schema(
        responses={204: OpenApiResponse(description="The receiver and its routes are deleted."), 404: _NOT_FOUND},
        description="Delete a receiver and every route that sends to it.",
    )
    def destroy(self, request: Request, pk: str, **kwargs: Any) -> Response:
        receiver_id = serializers.UUIDField().run_validation(pk)
        try:
            platform_api.delete_alert_receiver(team_id=self.team_id, receiver_id=receiver_id)
        except UnknownAlertRouting:
            raise NotFound()
        self._track("alert receiver deleted", {})
        return Response(status=status.HTTP_204_NO_CONTENT)


class PlatformAlertRouteViewSet(_RoutingViewSet):
    serializer_class = AlertRouteSerializer
    # `matching` is a POST only because labels are a map, which a query string cannot carry. It changes nothing.
    scope_object_read_actions = ["list", "retrieve", "matching"]

    def _edit(self, request: Request, *, partial: bool) -> AlertRouteEdit:
        serializer = AlertRouteWriteSerializer(data=request.data, partial=partial)
        serializer.is_valid(raise_exception=True)
        attrs = serializer.validated_data
        matchers = attrs.get("matchers")
        event_kinds = attrs.get("event_kinds")
        return AlertRouteEdit(
            receiver_id=attrs.get("receiver_id"),
            matchers=None if matchers is None else tuple(RouteMatcher(**matcher) for matcher in matchers),
            event_kinds=None if event_kinds is None else tuple(AlertEventKind(kind) for kind in event_kinds),
            enabled=attrs.get("enabled"),
        )

    def _track_route(self, action: Literal["created", "updated"], route: StoredAlertRoute) -> None:
        self._track(
            f"alert route {action}",
            {"matcher_count": len(route.matchers), "event_kinds": [kind.value for kind in route.event_kinds]},
        )

    @extend_schema(
        responses=AlertRouteSerializer(many=True),
        description="List the project's alert routes, in the order delivery reads them.",
    )
    def list(self, request: Request, **kwargs: Any) -> Response:
        routes = platform_api.list_alert_routes(team_id=self.team_id)
        return Response(AlertRouteSerializer([_serialized_route(r) for r in routes], many=True).data)

    @extend_schema(
        request=AlertRouteMatchingRequestSerializer,
        responses=AlertRouteMatchSerializer(many=True),
        description="List the routes, and their receivers, that an alert with these labels sends through, in "
        "the order delivery reads them. Changes nothing.",
    )
    @action(detail=False, methods=["post"])
    def matching(self, request: Request, **kwargs: Any) -> Response:
        serializer = AlertRouteMatchingRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        routes = platform_api.matching_alert_routes(team_id=self.team_id, labels=serializer.validated_data["labels"])
        if not routes:
            return Response([])
        receivers = {
            receiver.id: receiver
            for receiver in platform_api.list_alert_receivers(
                team_id=self.team_id, ids={route.receiver_id for route in routes}
            )
        }
        matches = [
            {"route": _serialized_route(route), "receiver": _serialized_receiver(receivers[route.receiver_id])}
            for route in routes
            if route.receiver_id in receivers
        ]
        return Response(AlertRouteMatchSerializer(matches, many=True).data)

    @extend_schema(
        request=AlertRouteWriteSerializer,
        responses={201: AlertRouteSerializer, 400: _INVALID},
        description="Add a route. Every alert whose labels match it also sends to its receiver.",
    )
    def create(self, request: Request, **kwargs: Any) -> Response:
        edit = self._edit(request, partial=False)
        try:
            created = platform_api.create_alert_route(team_id=self.team_id, edit=edit)
        except AlertDestinationValidationError as error:
            raise as_drf_validation_error(error)
        self._track_route("created", created)
        return Response(AlertRouteSerializer(_serialized_route(created)).data, status=status.HTTP_201_CREATED)

    @extend_schema(
        request=AlertRouteWriteSerializer(partial=True),
        responses={200: AlertRouteSerializer, 400: _INVALID, 404: _NOT_FOUND},
        description="Change a route. Fields left out keep their stored value.",
    )
    def partial_update(self, request: Request, pk: str, **kwargs: Any) -> Response:
        route_id = serializers.UUIDField().run_validation(pk)
        edit = self._edit(request, partial=True)
        try:
            updated = platform_api.update_alert_route(team_id=self.team_id, route_id=route_id, edit=edit)
        except UnknownAlertRouting:
            raise NotFound()
        except AlertDestinationValidationError as error:
            raise as_drf_validation_error(error)
        self._track_route("updated", updated)
        return Response(AlertRouteSerializer(_serialized_route(updated)).data)

    @extend_schema(
        responses={204: OpenApiResponse(description="The route is deleted."), 404: _NOT_FOUND},
        description="Delete a route.",
    )
    def destroy(self, request: Request, pk: str, **kwargs: Any) -> Response:
        route_id = serializers.UUIDField().run_validation(pk)
        try:
            platform_api.delete_alert_route(team_id=self.team_id, route_id=route_id)
        except UnknownAlertRouting:
            raise NotFound()
        self._track("alert route deleted", {})
        return Response(status=status.HTTP_204_NO_CONTENT)
