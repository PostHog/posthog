import re
import json
from typing import Any, Optional, Union, cast, get_args, get_origin

from django.conf import settings
from django.db import models

import structlog
from drf_spectacular.utils import extend_schema
from rest_framework import exceptions, mixins, permissions, serializers, viewsets
from rest_framework.decorators import action
from rest_framework.request import Request
from rest_framework.response import Response

from posthog.helpers.impersonation import is_impersonated
from posthog.models import User
from posthog.models.activity_logging.activity_log import Change, Detail, log_activity
from posthog.models.instance_setting import (
    InstanceSetting,
    get_instance_setting as get_instance_setting_raw,
    set_instance_setting as set_instance_setting_raw,
)
from posthog.permissions import IsStaffUser
from posthog.settings import (
    CONSTANCE_CONFIG,
    CONSTANCE_DATABASE_PREFIX,
    SECRET_SETTINGS,
    SETTINGS_ALLOWING_API_OVERRIDE,
    SETTINGS_MOVED_TO_ENV,
)
from posthog.utils import str_to_bool

logger = structlog.get_logger(__name__)

REDACTED = "<redacted>"
RAW_VALUE_MAX_LENGTH = cast(int, InstanceSetting._meta.get_field("raw_value").max_length)
UNSET = "<unset>"


def _redact_if_secret(key: str, value: Any) -> Any:
    if key not in SECRET_SETTINGS:
        return value
    if value is None or value == "":
        return UNSET
    return REDACTED


def cast_str_to_desired_type(value: Any, target_type: type) -> Any:
    if target_type is int:
        return int(value)

    if target_type is bool:
        return str_to_bool(value)

    if get_origin(target_type) is list:
        return _parse_list_value(value, target_type)

    return value


def _parse_for_storage(key: str, value: Any) -> Any:
    target_type: type = CONSTANCE_CONFIG[key][2]
    if target_type is bool and isinstance(value, bool):
        return value
    return cast_str_to_desired_type(value, target_type)


def _parse_list_value(value: Any, target_type: type) -> list:
    args = get_args(target_type)
    item_type: type = args[0] if args else str

    if isinstance(value, list):
        items = value
    elif isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return []
        if stripped.startswith("["):
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError as e:
                raise ValueError(f"Invalid JSON array: {e}") from e
            if not isinstance(parsed, list):
                raise ValueError(f"Expected a JSON array, got {type(parsed).__name__}")
            items = parsed
        else:
            items = [v.strip() for v in stripped.split(",") if v.strip()]
    else:
        raise ValueError(f"Cannot convert {type(value).__name__!r} to {target_type}")

    try:
        return [item_type(item) for item in items]
    except (ValueError, TypeError) as e:
        raise ValueError(f"All items must be of type {item_type.__name__}: {e}") from e


class InstanceSettingHelper:
    key: str = ""
    value: Union[str, bool, int, None] = None
    value_type: str = ""
    description: str = ""
    editable: bool = False
    is_secret: bool = False

    def __init__(self, **kwargs):
        for field in (
            "key",
            "value",
            "value_type",
            "description",
            "editable",
            "is_secret",
        ):
            setattr(self, field, kwargs.get(field, None))


def get_instance_setting(key: str, setting_config: Optional[tuple] = None) -> InstanceSettingHelper:
    setting_config = setting_config or CONSTANCE_CONFIG[key]
    is_secret = key in SECRET_SETTINGS
    value = get_instance_setting_raw(key)

    return InstanceSettingHelper(
        key=key,
        value=value if not is_secret or not value else "*****",
        value_type=re.sub(r"<class '(\w+)'>", r"\1", str(setting_config[2])),
        description=setting_config[1],
        editable=key in SETTINGS_ALLOWING_API_OVERRIDE,
        is_secret=is_secret,
    )


class InstanceSettingsSerializer(serializers.Serializer):
    key = serializers.CharField(read_only=True)
    value = serializers.JSONField()  # value can be bool, int, or str
    value_type = serializers.CharField(read_only=True)
    description = serializers.CharField(read_only=True)
    editable = serializers.BooleanField(read_only=True)
    is_secret = serializers.BooleanField(read_only=True)

    def validate_value(self, value: Any) -> Any:
        if self.instance is not None and self.instance.key == "CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA_TEAMS":
            # Every query parses this list, so a value that fails to parse would fail every query on the instance.
            if not isinstance(value, str) or not re.fullmatch(r"\s*(\d+\s*(,\s*\d+\s*)*)?", value):
                raise serializers.ValidationError(
                    "Enter project IDs separated by commas, or leave it empty to switch no project."
                )
        if self.instance is not None and self.instance.key == "TRENDS_RANKED_BREAKDOWN_QUERY_SIGNATURES":
            if not isinstance(value, str) or not re.fullmatch(r"\s*([0-9a-f]{16}\s*(,\s*[0-9a-f]{16}\s*)*)?", value):
                raise serializers.ValidationError(
                    "Enter 16-character query signatures separated by commas, or leave it empty to approve none."
                )
        stored_value = value
        if self.instance is not None and self.instance.key in SETTINGS_ALLOWING_API_OVERRIDE and value is not None:
            try:
                stored_value = _parse_for_storage(self.instance.key, value)
            except (ValueError, TypeError) as e:
                raise serializers.ValidationError(str(e))
        if len(json.dumps(stored_value)) > RAW_VALUE_MAX_LENGTH:
            raise serializers.ValidationError(
                f"This value is too long. Stored values can be at most {RAW_VALUE_MAX_LENGTH} characters."
            )
        return value

    def update(self, instance: InstanceSettingHelper, validated_data: dict[str, Any]) -> InstanceSettingHelper:
        if instance.key not in SETTINGS_ALLOWING_API_OVERRIDE:
            raise serializers.ValidationError("This setting cannot be updated from the API.", code="no_api_override")

        if validated_data["value"] is None:
            raise serializers.ValidationError({"value": "This field is required."}, code="required")

        request = self.context.get("request")

        before_value = get_instance_setting_raw(instance.key)

        try:
            new_value_parsed = _parse_for_storage(instance.key, validated_data["value"])
        except (ValueError, TypeError) as e:
            raise serializers.ValidationError({"value": str(e)})

        set_instance_setting_raw(instance.key, new_value_parsed)
        instance.value = new_value_parsed

        if request is not None:
            self._log_setting_change(request, instance.key, before_value, new_value_parsed)


        return instance

    def _log_setting_change(self, request: Request, key: str, before_value: Any, new_value: Any) -> None:
        if before_value == new_value:
            return

        # IsAuthenticated + IsStaffUser permission classes guarantee this is a real User.
        user = cast(User, request.user)
        organization = user.organization
        if organization is None:
            logger.warning(
                "instance_settings_audit_log_skipped_no_organization",
                user_id=user.id,
                key=key,
            )
            return

        log_activity(
            organization_id=organization.id,
            team_id=None,
            user=user,
            was_impersonated=is_impersonated(request),
            item_id=key,
            scope="InstanceSetting",
            activity="updated",
            detail=Detail(
                name=key,
                changes=[
                    Change(
                        type="InstanceSetting",
                        field=key,
                        action="changed",
                        before=_redact_if_secret(key, before_value),
                        after=_redact_if_secret(key, new_value),
                    )
                ],
            ),
        )


class MovedSettingStatus(models.TextChoices):
    ENV_VAR_NOT_SET = "env_var_not_set", "Env var not set"
    ENV_VAR_DIFFERS = "env_var_differs", "Env var differs"


class MovedInstanceSettingSerializer(serializers.Serializer):
    key = serializers.CharField(help_text="Name of the setting and of the env var to set.")
    status = serializers.ChoiceField(
        choices=MovedSettingStatus.choices,
        help_text="Whether the env var is missing, or set to a value other than the one stored in the database.",
    )


def _same_value(current: Any, stored: Any) -> bool:
    if isinstance(current, bool):
        return str(current).lower() == str(stored).lower()
    return str(current) == str(stored)


def moved_settings_needing_env_vars() -> list[dict[str, str]]:
    rows = InstanceSetting.objects.filter(key__in=[CONSTANCE_DATABASE_PREFIX + key for key in SETTINGS_MOVED_TO_ENV])
    results = []
    for row in rows:
        stored = row.value
        if stored is None or stored == "":
            continue
        key = row.key.removeprefix(CONSTANCE_DATABASE_PREFIX)
        current = getattr(settings, key, None)
        if current is None or current == "":
            status = MovedSettingStatus.ENV_VAR_NOT_SET
        elif not _same_value(current, stored):
            status = MovedSettingStatus.ENV_VAR_DIFFERS
        else:
            continue
        results.append({"key": key, "status": status})
    return sorted(results, key=lambda result: result["key"])


class InstanceSettingsViewset(
    viewsets.GenericViewSet,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.UpdateModelMixin,
):
    permission_classes = [permissions.IsAuthenticated, IsStaffUser]
    serializer_class = InstanceSettingsSerializer
    lookup_field = "key"

    def get_queryset(self):
        output = []
        for key, setting_config in CONSTANCE_CONFIG.items():
            output.append(get_instance_setting(key, setting_config))
        return output

    def get_object(self) -> InstanceSettingHelper:
        # Perform the lookup filtering.
        lookup_url_kwarg = self.lookup_url_kwarg or self.lookup_field
        key = self.kwargs[lookup_url_kwarg]

        if key not in CONSTANCE_CONFIG:
            raise exceptions.NotFound(f"Setting with key `{key}` does not exist.")

        return get_instance_setting(key)

    @extend_schema(responses=MovedInstanceSettingSerializer(many=True))
    @action(methods=["GET"], detail=False, pagination_class=None)
    def moved(self, request: Request) -> Response:
        return Response(MovedInstanceSettingSerializer(moved_settings_needing_env_vars(), many=True).data)
