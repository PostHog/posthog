import uuid
from datetime import datetime
from enum import Enum
from typing import Literal, cast

from django.db import transaction
from django.utils import timezone

import posthoganalytics
from drf_spectacular.utils import extend_schema, extend_schema_field
from rest_framework import response, serializers, status, viewsets
from rest_framework.permissions import BasePermission, IsAuthenticated

from posthog.accessible_teams import AccessibleTeams, CredentialScopeDenied
from posthog.api.utils import action
from posthog.auth import PersonalAPIKeyAuthentication, SessionAuthentication
from posthog.helpers.dev_api_key import get_local_dev_api_key_value
from posthog.helpers.two_factor_session import enforce_credential_two_factor
from posthog.ip_restrictions import enforce_credential_ip_restrictions
from posthog.models import PersonalAPIKey, User
from posthog.models.oauth import has_live_third_party_oauth_access
from posthog.models.personal_api_key import LEGACY_HASH_PREFIX, max_personal_api_keys_for_user
from posthog.models.utils import generate_random_token_personal, hash_key_value, mask_key_value
from posthog.permissions import TimeSensitiveActionPermission
from posthog.personal_api_key_minting import mint_personal_api_key
from posthog.scopes.catalog import API_SCOPE_ACTIONS, translate_renamed_scopes
from posthog.scopes.exposure import GRANTABLE_API_SCOPE_OBJECTS
from posthog.tasks.email import PERSONAL_API_KEY_EXPOSED_TEXT, send_personal_api_key_exposed
from posthog.user_permissions import UserPermissions

SCOPED_TEAMS_ACCESS_ERROR = "You must be a member of all teams that you are scoping the key to."
SCOPE_ACCESS_ERROR = "You must be a member of all teams and organizations that you are scoping the key to."


def _is_grantable_scope(scope: str) -> bool:
    scope_object, _, action = scope.partition(":")
    return scope_object in GRANTABLE_API_SCOPE_OBJECTS and action in API_SCOPE_ACTIONS


def _drop_retired_scopes(scopes: list[str], existing_scopes: list[str] | None) -> list[str]:
    """Drop the scopes a key already held that are no longer grantable, so retiring a scope never blocks saving a key."""
    held = set(existing_scopes or [])
    return [scope for scope in scopes if scope == "*" or scope not in held or _is_grantable_scope(scope)]


def validate_personal_api_key_scopes(
    scopes: list[str],
    requesting_user: User,
    *,
    existing_scopes: list[str] | None = None,
    allowed_scopes: frozenset[str] | None = None,
) -> None:
    for scope in scopes:
        if scope == "*":
            if allowed_scopes is None:
                continue
            raise serializers.ValidationError(f"Invalid scope: {scope}")

        if not _is_grantable_scope(scope):
            raise serializers.ValidationError(f"Invalid scope: {scope}")

        if allowed_scopes is not None and scope not in allowed_scopes:
            raise serializers.ValidationError(f"Invalid scope: {scope}")

        # Check feature flag for llm_gateway scope - block if newly adding this scope
        if scope.startswith("llm_gateway:"):
            existing_has_llm_gateway = existing_scopes is not None and any(
                s.startswith("llm_gateway:") for s in existing_scopes
            )
            if not existing_has_llm_gateway:
                organization_id = requesting_user.current_organization_id
                if organization_id is None:
                    raise serializers.ValidationError("Unable to verify feature access.")
                if not posthoganalytics.feature_enabled(
                    "gateway-personal-api-key",
                    str(requesting_user.distinct_id),
                    groups={"organization": str(organization_id)},
                    group_properties={"organization": {"id": str(organization_id)}},
                    only_evaluate_locally=False,
                    send_feature_flag_events=False,
                ):
                    raise serializers.ValidationError(
                        "LLM gateway scope is not available. Contact support to enable this feature."
                    )


def normalize_personal_api_key_scopes(
    scopes: list[str], requesting_user: User, *, existing_scopes: list[str] | None = None
) -> list[str]:
    """Translate renamed scopes, drop the retired ones the key already holds, and validate the rest."""
    if existing_scopes is not None:
        existing_scopes = translate_renamed_scopes(existing_scopes)
    scopes = _drop_retired_scopes(translate_renamed_scopes(scopes), existing_scopes)
    validate_personal_api_key_scopes(scopes, requesting_user, existing_scopes=existing_scopes)
    return scopes


class _KeepExpiry(Enum):
    """Default for `roll(expires_at=...)`, so "not passed" differs from `None` (never expires)."""

    KEEP = "keep"


def validate_future_expiry(expires_at: datetime | None) -> datetime | None:
    if expires_at is not None and expires_at <= timezone.now():
        raise serializers.ValidationError("Expiry date must be in the future.")
    return expires_at


def validate_expiry_change(expires_at: datetime | None, key: PersonalAPIKey) -> datetime | None:
    # Leaving an already-expired value untouched on edit must not block saving other fields
    if expires_at == key.expires_at:
        return expires_at
    return validate_future_expiry(expires_at)


class PersonalAPIKeyRollSerializer(serializers.Serializer):
    expires_at = serializers.DateTimeField(
        required=False,
        allow_null=True,
        help_text=(
            "When the rolled key stops working. Null means the key never expires. "
            "Omit it to keep the key's current expiry."
        ),
    )

    def validate_expires_at(self, expires_at: datetime | None) -> datetime | None:
        return validate_future_expiry(expires_at)


class PersonalAPIKeySerializer(serializers.ModelSerializer):
    # Specifying method name because the serializer class already has a get_value method
    value = serializers.SerializerMethodField(method_name="get_key_value", read_only=True)
    local_dev_value = serializers.SerializerMethodField(
        read_only=True,
        help_text=(
            "Full value of the deterministic local-development key seeded by "
            "`manage.py setup_local_api_key`, so that it can be recovered without rerunning the "
            "command. Only populated when the instance runs with DEBUG and ALLOW_DEV_API_KEY_REVEAL "
            "outside a cloud deployment, and only for that one key. Null in every other case."
        ),
    )
    is_legacy_hashing = serializers.SerializerMethodField(
        help_text="Whether this key uses legacy PBKDF2 hashing and should be rolled to upgrade."
    )
    description = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        max_length=1000,
        help_text="Optional description of what the key is used for and where",
    )
    expires_at = serializers.DateTimeField(
        required=False,
        allow_null=True,
        help_text="When the key stops working. Null means the key never expires.",
    )
    scopes = serializers.ListField(child=serializers.CharField(required=True), allow_empty=False)
    scoped_teams = serializers.ListField(child=serializers.IntegerField(required=False))
    scoped_organizations = serializers.ListField(child=serializers.CharField(required=False))
    user_distinct_id = serializers.SerializerMethodField(
        help_text="Distinct ID of the user who owns the key, for attributing analytics to that user."
    )
    current_organization_id = serializers.SerializerMethodField(
        help_text="ID of the organization the key's owner last had open in the app. Null if they have none."
    )
    current_team_id = serializers.SerializerMethodField(
        help_text="ID of the project the key's owner last had open in the app. Null if they have none."
    )
    provisioned_by_name = serializers.CharField(
        source="provisioned_by.name",
        read_only=True,
        allow_null=True,
        help_text=(
            "Name of the partner application that created this key while provisioning a project for the "
            "owner. Null for keys the owner created."
        ),
    )

    class Meta:
        model = PersonalAPIKey
        fields = [
            "id",
            "label",
            "description",
            "value",
            "is_legacy_hashing",
            "mask_value",
            "local_dev_value",
            "created_at",
            "last_used_at",
            "user_id",
            "scopes",
            "scoped_teams",
            "scoped_organizations",
            "last_rolled_at",
            "expires_at",
            "user_distinct_id",
            "current_organization_id",
            "current_team_id",
            "provisioned_by_name",
        ]
        read_only_fields = [
            "id",
            "value",
            "is_legacy_hashing",
            "mask_value",
            "local_dev_value",
            "created_at",
            "last_used_at",
            "user_id",
            "last_rolled_at",
            "user_distinct_id",
            "current_organization_id",
            "current_team_id",
            "provisioned_by_name",
        ]

    def _owner(self, obj: PersonalAPIKey) -> User:
        request = self.context.get("request")
        if request is not None and request.user.id == obj.user_id:
            return request.user
        return obj.user

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_user_distinct_id(self, obj: PersonalAPIKey) -> str | None:
        return self._owner(obj).distinct_id

    @extend_schema_field(serializers.UUIDField(allow_null=True))
    def get_current_organization_id(self, obj: PersonalAPIKey) -> str | None:
        organization = self._owner(obj).organization
        return str(organization.id) if organization else None

    @extend_schema_field(serializers.IntegerField(allow_null=True))
    def get_current_team_id(self, obj: PersonalAPIKey) -> int | None:
        team = self._owner(obj).team
        return team.id if team else None

    def get_key_value(self, obj: PersonalAPIKey) -> str:
        return getattr(obj, "_value", None)  # type: ignore

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_local_dev_value(self, obj: PersonalAPIKey) -> str | None:
        return get_local_dev_api_key_value(obj)

    def get_is_legacy_hashing(self, obj: PersonalAPIKey) -> bool:
        # Keys created before 2024-02 use PBKDF2 hashing, which is significantly slower per request
        return bool(obj.secure_value and obj.secure_value.startswith(LEGACY_HASH_PREFIX))

    def validate_description(self, description: str | None) -> str | None:
        # Normalize "" to None so an absent description has a single canonical representation
        return description or None

    def validate_expires_at(self, expires_at: datetime | None) -> datetime | None:
        if self.instance is not None:
            return validate_expiry_change(expires_at, self.instance)
        return validate_future_expiry(expires_at)

    def validate_scopes(self, scopes: list[str]) -> list[str]:
        return normalize_personal_api_key_scopes(
            scopes,
            self.context["request"].user,
            existing_scopes=self.instance.scopes or [] if self.instance is not None else None,
        )

    def validate_scoped_teams(self, scoped_teams):
        try:
            AccessibleTeams.for_request(self.context["request"], scoped_teams or None)
        except CredentialScopeDenied:
            raise serializers.ValidationError(SCOPED_TEAMS_ACCESS_ERROR) from None

        return list(dict.fromkeys(scoped_teams))

    def validate_scoped_organizations(self, scoped_organizations):
        requesting_user: User = self.context["request"].user
        user_permissions = UserPermissions(requesting_user)
        org_memberships = user_permissions.organization_memberships

        try:
            organization_uuids = [uuid.UUID(organization_id) for organization_id in scoped_organizations]

            for organization_id in organization_uuids:
                if organization_id not in org_memberships or not org_memberships[organization_id].effective_level:
                    raise serializers.ValidationError(
                        f"You must be a member of all organizations that you are scoping the key to."
                    )
        except ValueError:
            raise serializers.ValidationError("Invalid organization UUID")

        return scoped_organizations

    def create(self, validated_data: dict, **kwargs) -> PersonalAPIKey:
        request = self.context["request"]
        user = request.user
        count = PersonalAPIKey.objects.filter(user=user).count()
        limit = max_personal_api_keys_for_user(user)
        if count >= limit:
            raise serializers.ValidationError(
                f"You can only have {limit} personal API keys. Remove an existing key before creating a new one."
            )
        try:
            enforce_credential_ip_restrictions(
                request, validated_data.get("scoped_organizations"), validated_data.get("scoped_teams")
            )
            enforce_credential_two_factor(
                request, validated_data.get("scoped_organizations"), validated_data.get("scoped_teams")
            )
            minted = mint_personal_api_key(
                user,
                label=validated_data["label"],
                description=validated_data.get("description"),
                scopes=validated_data["scopes"],
                teams=AccessibleTeams.for_request(request, validated_data.get("scoped_teams") or None),
                organization_ids=validated_data.get("scoped_organizations") or [],
                expires_at=validated_data.get("expires_at"),
            )
        except CredentialScopeDenied:
            raise serializers.ValidationError(SCOPE_ACCESS_ERROR) from None
        personal_api_key = minted.key
        personal_api_key._value = minted.value  # type: ignore
        # User created their FIRST PAT themselves through a session, so the credential
        # review interstitial has nothing partner-issued to surface for them - mark it
        # acknowledged. Four gates, all load-bearing:
        #   - count == 0: no pre-existing PATs, so this is the user's first. If they
        #     already had keys, those might be partner-issued and still awaiting review,
        #     so don't stamp.
        #   - SessionAuthentication: PAT-bearer auth would let an attacker holding a
        #     partner-issued PAT mint another PAT to silently dismiss the victim's
        #     review screen. Same constraint as credentials_review_complete.
        #   - credentials_reviewed_at IS NULL: don't clobber a real review timestamp.
        #   - no live third-party OAuth access: a partner-provisioned account has access
        #     to disclose even with no partner-issued PAT, and stamping here would retire
        #     the interstitial before the user was ever shown that connection.
        if (
            count == 0
            and user.credentials_reviewed_at is None
            and isinstance(getattr(request, "successful_authenticator", None), SessionAuthentication)
            and not has_live_third_party_oauth_access(user)
        ):
            user.credentials_reviewed_at = timezone.now()
            user.save(update_fields=["credentials_reviewed_at"])
        return personal_api_key

    def update(self, instance: PersonalAPIKey, validated_data: dict) -> PersonalAPIKey:
        if {"scopes", "scoped_teams", "scoped_organizations", "expires_at"}.intersection(validated_data):
            enforce_credential_ip_restrictions(
                self.context["request"],
                validated_data.get("scoped_organizations", instance.scoped_organizations),
                validated_data.get("scoped_teams", instance.scoped_teams),
            )
            enforce_credential_two_factor(
                self.context["request"],
                validated_data.get("scoped_organizations", instance.scoped_organizations),
                validated_data.get("scoped_teams", instance.scoped_teams),
            )
        return super().update(instance, validated_data)

    def roll(
        self,
        personal_api_key: PersonalAPIKey,
        *,
        expires_at: datetime | None | Literal[_KeepExpiry.KEEP] = _KeepExpiry.KEEP,
    ) -> PersonalAPIKey:
        value = generate_random_token_personal()
        mask_value = mask_key_value(value)
        secure_value = hash_key_value(value)

        updates: dict[str, object] = {
            "secure_value": secure_value,
            "mask_value": mask_value,
            "last_rolled_at": timezone.now(),
        }
        if expires_at is not _KeepExpiry.KEEP:
            updates["expires_at"] = expires_at

        personal_api_key = super().update(personal_api_key, updates)
        personal_api_key._value = value  # type: ignore
        return personal_api_key


def rolled_since(personal_api_key: PersonalAPIKey, since: datetime | None) -> bool:
    return (
        since is not None and personal_api_key.last_rolled_at is not None and personal_api_key.last_rolled_at >= since
    )


def roll_personal_api_key_and_notify(
    personal_api_key: PersonalAPIKey,
    more_info: str,
    *,
    exposure_text: str = PERSONAL_API_KEY_EXPOSED_TEXT,
    notify: bool = True,
    wait_for_delivery: bool = False,
    skip_if_rolled_since: datetime | None = None,
) -> bool:
    """Roll a key whose value is no longer secret, then email its owner.

    Returns False, and changes nothing, when the key was rolled at or after `skip_if_rolled_since`.
    The roll commits before the email is sent, so a failed email leaves the key rolled.
    """
    with transaction.atomic():
        # The roll saves every field, so the lock keeps an owner's edit from landing between the read and the save
        # and being undone.
        personal_api_key.refresh_from_db(from_queryset=PersonalAPIKey.objects.select_for_update())
        if rolled_since(personal_api_key, skip_if_rolled_since):
            return False
        old_mask_value = personal_api_key.mask_value
        PersonalAPIKeySerializer(instance=personal_api_key).roll(personal_api_key)
    if notify:
        send_personal_api_key_exposed(
            personal_api_key.user_id,
            personal_api_key.id,
            old_mask_value,
            more_info,
            exposure_text=exposure_text,
            wait_for_delivery=wait_for_delivery,
        )
    return True


class PersonalApiKeySelfAccessPermission(BasePermission):
    """
    Personal API keys can only access their own key and only for retrieval
    """

    message = "This action does not support personal API key access"

    def has_permission(self, request, view) -> bool:
        # This permission check only applies to the personal api key
        if not isinstance(request.successful_authenticator, PersonalAPIKeyAuthentication):
            return True

        return view.action == "retrieve"

    def has_object_permission(self, request, view, item: PersonalAPIKey) -> bool:
        if not isinstance(request.successful_authenticator, PersonalAPIKeyAuthentication):
            return True

        return request.successful_authenticator.personal_api_key == item


@extend_schema(extensions={"x-product": "core"})
class PersonalAPIKeyViewSet(viewsets.ModelViewSet):
    _ip_restrictions_use_view_scope = frozenset({"create", "update", "partial_update", "roll"})
    lookup_field = "id"
    serializer_class = PersonalAPIKeySerializer
    permission_classes = [IsAuthenticated, TimeSensitiveActionPermission, PersonalApiKeySelfAccessPermission]
    authentication_classes = [PersonalAPIKeyAuthentication, SessionAuthentication]
    queryset = PersonalAPIKey.objects.none()

    def get_queryset(self):
        return (
            PersonalAPIKey.objects.filter(user_id=cast(User, self.request.user).id)
            .select_related("provisioned_by")
            .order_by("-created_at")
        )

    def get_object(self) -> PersonalAPIKey:
        lookup_value = self.kwargs[self.lookup_field]
        if lookup_value == "@current":
            authenticator = cast(PersonalAPIKeyAuthentication, self.request.successful_authenticator)
            return authenticator.personal_api_key

        return super().get_object()

    def list(self, request, *args, **kwargs):
        queryset = self.filter_queryset(self.get_queryset())
        serializer = self.get_serializer(queryset, many=True)
        return response.Response(serializer.data)

    @extend_schema(request=PersonalAPIKeyRollSerializer, responses=PersonalAPIKeySerializer)
    @action(methods=["POST"], detail=True, url_path="roll")
    def roll(self, request, *args, **kwargs):
        instance = self.get_object()
        enforce_credential_ip_restrictions(request, instance.scoped_organizations, instance.scoped_teams)
        enforce_credential_two_factor(request, instance.scoped_organizations, instance.scoped_teams)
        roll_serializer = PersonalAPIKeyRollSerializer(data=request.data)
        roll_serializer.is_valid(raise_exception=True)
        serializer = cast(PersonalAPIKeySerializer, self.get_serializer(instance))
        serializer.roll(instance, **roll_serializer.validated_data)
        return response.Response(serializer.data, status=status.HTTP_200_OK)
