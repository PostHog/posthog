"""Serializers and endpoints for stored credentials."""

from __future__ import annotations

import uuid
import dataclasses
from enum import StrEnum
from typing import Any, cast
from urllib.parse import quote

from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db.models import QuerySet
from django.utils import timezone

from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers, status
from rest_framework.request import Request
from rest_framework.response import Response

from posthog.api.utils import action
from posthog.event_usage import get_event_source, report_user_action
from posthog.models.user import User

from products.warehouse_sources.backend.connector_gateway.executor import get_executor
from products.warehouse_sources.backend.facade import warehouse_migration as migrations
from products.warehouse_sources.backend.facade.models import PendingSourceCredential
from products.warehouse_sources.backend.facade.source_management import known_source_key
from products.warehouse_sources.backend.presentation.views.external_data_source.source_type_field import (
    SourceTypeField,
    resolve_known_source_key,
)

from . import base
from .setup_errors import SourceSetupErrorCode, setup_error_response

# pinned: the connect page reads this value of its return_to query parameter.
CONNECT_RETURN_TO_INDEX = "index"


class SourceConnectLinkSerializer(serializers.Serializer):
    source_type = serializers.CharField(help_text="The source type the link is for.")
    auth_method = serializers.ChoiceField(
        choices=["oauth", "credentials"],
        help_text=(
            "What the user will do on the connect page: 'oauth' = authorize an account in their browser; "
            "'credentials' = enter connection details (or pick OAuth where the source offers both). Either "
            "way secrets never pass through the agent, and the result is always a stored credential id."
        ),
    )
    connect_url = serializers.CharField(
        help_text=(
            "Full URL to share with the user. It opens the source's connection form in PostHog — "
            "credentials never pass through the agent or the chat."
        )
    )
    index_url = serializers.CharField(
        help_text=(
            "URL of the project's connect page without a source picked. It lists the sources PostHog found in "
            "the project's code and lets the user connect several in a row. Share it instead of one connect_url "
            "per source when the user has several to connect."
        )
    )
    instructions = serializers.CharField(help_text="Next steps for the agent to relay to the user.")


class SourceCredentialCreateSerializer(serializers.Serializer):
    source_type = SourceTypeField(
        help_text="The source type these credentials are for (e.g. 'Stripe', 'Postgres').",
    )
    payload = serializers.DictField(
        help_text=(
            "Connection details as flat keys for the source_type — the same fields the create flow accepts "
            "(host, port, password, API key, …). Checked against a live connection before being stored."
        ),
    )
    migration_item_id = serializers.UUIDField(
        required=False,
        help_text=(
            "The migration item whose prefilled settings the connect page showed. Every prefilled setting must "
            "keep its value, or the request is rejected before PostHog connects anywhere."
        ),
    )


class SourceCredentialSerializer(serializers.Serializer):
    credential_id = serializers.UUIDField(
        help_text=(
            "Stored credential id. Pass it as {'credential_id': <id>} in the payload of the setup endpoint to "
            "create a source, or of a source update to reconnect an existing source."
        )
    )
    source_type = serializers.CharField(help_text="The source type the stored credentials are for.")
    created_at = serializers.DateTimeField(help_text="When the credentials were stored.")
    expires_at = serializers.DateTimeField(
        help_text="When the stored credentials expire. Unconsumed credentials are unusable past this time."
    )


def _find_unresolved_secret_refs(payload: Any) -> list[str]:
    """Return payload keys whose value is an unresolved secret reference.

    The wizard CLI's `wizard_ask` returns sensitive answers as `{"secretRef": "..."}` objects that the
    caller must resolve to real values before they reach PostHog. If one slips through, source creation
    fails downstream with a confusing "invalid credentials"/"invalid API key" error — detect it up front
    so the agent gets an actionable message instead.
    """
    if not isinstance(payload, dict):
        return []
    return [key for key, value in payload.items() if isinstance(value, dict) and "secretRef" in value]


def _unresolved_secret_ref_response(payload: Any) -> Response | None:
    offenders = _find_unresolved_secret_refs(payload)
    if not offenders:
        return None
    return setup_error_response(
        SourceSetupErrorCode.UNRESOLVED_SECRET_REF,
        f"Unresolved secret reference(s) for: {', '.join(sorted(offenders))}. These fields are still "
        "`{'secretRef': ...}` objects — PostHog cannot resolve them. Resolve the secret to its real "
        "value before calling (or collect credentials via data-warehouse-source-connect-link and pass "
        "the resulting credential_id instead).",
    )


def _find_top_level_oauth_field(config: dict) -> dict | None:
    """Find a top-level OAuth field ({type: 'oauth', kind, name, ...}) in a source config dump.

    Only a top-level OAuth field makes a source OAuth-only (e.g. Hubspot). An OAuth option
    nested inside a select (e.g. Stripe's auth_method) coexists with credential options, so
    those sources route to the credentials connect page — its form still offers the OAuth
    choice alongside API keys.
    """
    for field in config.get("fields") or []:
        if isinstance(field, dict) and field.get("type") == "oauth" and field.get("kind"):
            return field
    return None


class DatabaseSchemaRequestSerializer(serializers.Serializer):
    """Validate credentials and preview available tables from a remote database.

    The request body contains source_type plus flat source-specific credential fields
    (e.g. host, port, database, user, password, schema for Postgres). The credential
    fields vary per source_type and are validated dynamically by the source registry.

    For source_type "Custom" (a user-defined REST API) the body carries `manifest_json`
    (a stringified RESTAPIConfig describing client.base_url, auth, and resources) plus the
    credential for the manifest's declared auth type — `auth_token` (bearer), `auth_api_key`
    (api_key), or `auth_password` (http_basic); keep secrets in these auth_* keys, never
    inline in manifest_json. The returned tables mirror the manifest's resources, with
    detected primary keys and incremental cursors.
    """

    source_type = SourceTypeField(
        help_text="The source type to validate against.",
    )


class SourceUpdatePayloadSerializer(serializers.Serializer):
    credential_id = serializers.UUIDField(
        help_text=(
            "Id of a stored credential to reconnect this source with. The user enters new connection details on the "
            "page that data-warehouse-source-connect-link returns, and the id comes from the stored_credentials list. "
            "Only the user who stored the credential can use it, and it must be for this source's source_type and "
            "not expired. Its values replace the source's connection details, then the connection is checked. An SSH "
            "tunnel or connection host that the user did not enter on the page is not kept. The stored credential is "
            "deleted when the update succeeds."
        ),
    )


class StoredCredentialProblem(StrEnum):
    NOT_FOUND = "not_found"
    EXPIRED = "expired"
    SOURCE_TYPE_MISMATCH = "source_type_mismatch"


class StoredCredentialUnavailableError(Exception):
    def __init__(
        self, message: str, *, problem: StoredCredentialProblem, stored_source_type: str | None = None
    ) -> None:
        super().__init__(message)
        self.problem = problem
        # Set when the credential exists but is for another source type.
        self.stored_source_type = stored_source_type


def find_stored_credential(
    *, team_id: int, user: User, credential_id: Any, source_type: str
) -> PendingSourceCredential:
    """Return the unexpired stored credential that `user` stored in the team for `source_type`.

    Only the user who stored a credential can use it. Ids are listable within a team, so without the
    owner check any member could put a teammate's stored secrets into a source they control.
    Raises `StoredCredentialUnavailableError`, whose `problem` tells the caller which check failed.
    """
    try:
        credential = PendingSourceCredential.objects.for_team(team_id).get(id=credential_id, created_by=user)
    except (PendingSourceCredential.DoesNotExist, ValueError, TypeError, DjangoValidationError):
        raise StoredCredentialUnavailableError(
            f"Stored credential '{credential_id}' not found or expired. "
            "List your valid stored credentials with data-warehouse-stored-credentials-list.",
            problem=StoredCredentialProblem.NOT_FOUND,
        )
    if credential.expires_at <= timezone.now():
        raise StoredCredentialUnavailableError(
            f"Stored credential '{credential_id}' not found or expired. Ask the user to fill in a new connect link "
            "from data-warehouse-source-connect-link.",
            problem=StoredCredentialProblem.EXPIRED,
        )
    if credential.source_type != source_type:
        raise StoredCredentialUnavailableError(
            f"Stored credential '{credential_id}' is for '{credential.source_type}', not '{source_type}'.",
            problem=StoredCredentialProblem.SOURCE_TYPE_MISMATCH,
            stored_source_type=credential.source_type,
        )
    return credential


@dataclasses.dataclass(frozen=True, kw_only=True, slots=True)
class ResolvedStoredCredential:
    payload: dict = dataclasses.field(repr=False)
    credential: PendingSourceCredential | None
    error_response: Response | None


class ExternalDataSourceCredentialStoreMixin(base.ExternalDataSourceViewSetBase):
    @extend_schema(
        request=SourceCredentialCreateSerializer,
        responses={201: SourceCredentialSerializer},
    )
    @action(methods=["POST"], detail=False)
    def store_credentials(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """Validate and store credentials for a data warehouse source without creating the source.

        Backs the source connect page: the user enters credentials directly in PostHog, they are
        checked against a live connection, then stashed encrypted in a temporary store. The returned
        credential id can be passed to `setup` as {'credential_id': <id>} to create the source — so
        secrets never travel through an agent conversation. The stash is single-use: it is deleted
        as soon as `setup` consumes it, and expires after 24 hours if never consumed.
        """
        serializer = SourceCredentialCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        source_type = serializer.validated_data["source_type"]
        payload = dict(serializer.validated_data["payload"])

        for key, value in payload.items():
            if isinstance(value, str):
                payload[key] = value.strip()

        migration_item_id = serializer.validated_data.get("migration_item_id")
        if migration_item_id is not None:
            # Checked before the live connection test, which sends the secret to the payload's host.
            changed = migrations.prefill_mismatches(self.team_id, migration_item_id, payload)
            if changed is None:
                return Response(
                    status=status.HTTP_400_BAD_REQUEST, data={"message": "This migration item doesn't exist."}
                )
            if changed:
                return Response(
                    status=status.HTTP_400_BAD_REQUEST,
                    data={
                        "message": (
                            f"These settings no longer match the migration: {', '.join(changed)}. "
                            "Reload this link to see the current ones, or set up a new source instead."
                        )
                    },
                )

        source_type_model = known_source_key(source_type)
        source = base.SourceRegistry.get_source(source_type_model)

        error_response, _ = self._validate_source_config_and_credentials(
            source, source_type_model, payload, get_executor(self.team_id)
        )
        if error_response is not None:
            return error_response

        # Opportunistically purge expired stashes — there is no separate cleanup job.
        PendingSourceCredential.objects.for_team(self.team_id).filter(expires_at__lte=timezone.now()).delete()

        credential = PendingSourceCredential.objects.create(
            team_id=self.team_id,
            source_type=source_type,
            payload=payload,
            created_by=cast(User, request.user),
        )

        return Response(
            status=status.HTTP_201_CREATED,
            data=SourceCredentialSerializer(
                {
                    "credential_id": credential.id,
                    "source_type": source_type,
                    "created_at": credential.created_at,
                    "expires_at": credential.expires_at,
                }
            ).data,
        )

    @extend_schema(
        parameters=[
            OpenApiParameter(
                name="source_type",
                type=str,
                location=OpenApiParameter.QUERY,
                required=False,
                description="Only return stored credentials for this source type (e.g. 'Stripe', 'Postgres').",
            )
        ],
        responses=SourceCredentialSerializer(many=True),
    )
    @action(methods=["GET"], detail=False, pagination_class=None)
    def stored_credentials(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """List credentials the requesting user stored via the source connect page that haven't been consumed yet.

        Returns metadata only (id, source type, timestamps) — never the secrets themselves. Stored
        credentials are scoped to their creator: only the user who filled the connect page can list
        or consume them. They are temporary too: they disappear once consumed by `setup` or when
        they expire. Newest first, so after a user confirms they've finished the connect page, the
        first entry for the source type is the one to pass to `setup`.
        """
        user = cast(User, request.user)
        unexpired = PendingSourceCredential.objects.for_team(self.team_id).filter(expires_at__gt=timezone.now())
        queryset = unexpired.filter(created_by=user).order_by("-created_at")
        source_type = request.query_params.get("source_type")
        if source_type:
            queryset = queryset.filter(source_type=source_type)

        data = [
            {
                "credential_id": credential.id,
                "source_type": credential.source_type,
                "created_at": credential.created_at,
                "expires_at": credential.expires_at,
            }
            for credential in queryset
        ]
        self._report_stored_credentials_listed(request, user, unexpired, source_type, len(data))
        return Response(status=status.HTTP_200_OK, data=SourceCredentialSerializer(data, many=True).data)

    def _report_stored_credentials_listed(
        self,
        request: Request,
        user: User,
        unexpired: QuerySet[PendingSourceCredential],
        source_type: str | None,
        credential_count: int,
    ) -> None:
        # An agent that finds no credential cannot tell a skipped page from one filled under another
        # kind spelling or by another user, so the event records both near misses. Kinds and counts only.
        other_source_types: list[str] = []
        other_user_credential_count = 0
        if source_type:
            other_source_types = sorted(
                set(
                    unexpired.filter(created_by=user)
                    .exclude(source_type=source_type)
                    .values_list("source_type", flat=True)
                )
            )
            other_user_credential_count = unexpired.filter(source_type=source_type).exclude(created_by=user).count()
        report_user_action(
            user,
            "data warehouse stored credentials listed",
            {
                "source_type": source_type or None,
                "credential_count": credential_count,
                "other_source_types": other_source_types,
                "other_user_credential_count": other_user_credential_count,
            },
            team=self.team,
            request=request,
        )

    @extend_schema(
        parameters=[
            OpenApiParameter(
                name="source_type",
                type=str,
                location=OpenApiParameter.QUERY,
                required=True,
                description="The source type to generate a connect link for (e.g. 'Stripe', 'Postgres', 'Hubspot').",
            ),
            OpenApiParameter(
                name="migration_item_id",
                type=str,
                location=OpenApiParameter.QUERY,
                required=False,
                description=(
                    "Optional warehouse migration item. The connect page then shows the item's non-secret settings "
                    "from the vendor, so the user only enters the secret."
                ),
            ),
            OpenApiParameter(
                name="return_to",
                type=str,
                location=OpenApiParameter.QUERY,
                required=False,
                enum=[CONNECT_RETURN_TO_INDEX],
                description=(
                    "Optional. 'index' makes the connect page create the source when the user saves, then return "
                    "them to index_url. Can't be combined with migration_item_id."
                ),
            ),
        ],
        responses=SourceConnectLinkSerializer,
    )
    @action(methods=["GET"], detail=False)
    def connect_link(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """Return a secure browser link for connecting a data warehouse source.

        The link opens a minimal connect page rendering the source's full connection form — OAuth options
        included — with no table selection and no source creation. The user authenticates in their browser,
        secrets never pass through the agent, and the agent finishes setup afterwards by passing the stored
        credential id to data-warehouse-source-setup. To reconnect an existing source, the agent passes the
        id in the payload of a source update instead.
        """
        source_type = request.query_params.get("source_type")
        if not source_type:
            return Response(
                status=status.HTTP_400_BAD_REQUEST,
                data={"message": "Missing required parameter: source_type"},
            )
        try:
            source_type_model = resolve_known_source_key(source_type)
        except ValueError:
            return Response(
                status=status.HTTP_400_BAD_REQUEST,
                data={"message": f"Unknown source_type '{source_type}'"},
            )
        source_type = str(source_type_model)

        source = base.SourceRegistry.get_source(source_type_model)
        oauth_field = _find_top_level_oauth_field(source.get_source_config.model_dump())
        action_phrase = (
            f"connect their {source_type} account" if oauth_field else f"enter their {source_type} connection details"
        )

        # utm_source names the surface that made the link, so the connect page can attribute its funnel to it.
        connect_page = f"{settings.SITE_URL}/project/{self.team_id}/data-warehouse/connect"
        link_source = f"utm_source={get_event_source(request).value}"
        connect_url = f"{connect_page}/{quote(str(source_type), safe='')}?{link_source}"
        create_step = 'call data-warehouse-source-setup with {"credential_id": <id>} in the payload'
        reconnect_step = (
            " To reconnect or rotate the credentials of an existing source instead, call "
            'external-data-sources-partial-update with {"payload": {"credential_id": <id>}}.'
        )
        migration_item_id = request.query_params.get("migration_item_id")
        if migration_item_id and not migrations.is_migration_import_enabled(
            self.team, getattr(request.user, "distinct_id", None)
        ):
            return Response(
                status=status.HTTP_400_BAD_REQUEST,
                data={"message": "Importing from Fivetran is not available to this project."},
            )
        return_to_index = request.query_params.get("return_to") == CONNECT_RETURN_TO_INDEX
        if return_to_index and migration_item_id:
            return Response(
                status=status.HTTP_400_BAD_REQUEST,
                data={"message": "return_to can't be combined with migration_item_id."},
            )
        if migration_item_id:
            try:
                item = migrations.find_migration_item(self.team_id, uuid.UUID(migration_item_id))
            except ValueError:
                item = None
            if item is None:
                return Response(
                    status=status.HTTP_400_BAD_REQUEST,
                    data={"message": f"Unknown migration_item_id '{migration_item_id}'"},
                )
            connect_url += f"&migration_id={item.migration_id}&migration_item_id={item.id}"
            # The apply tool creates the source with the planned tables, prefix and schedule.
            create_step = f'call warehouse-migration-item-apply with {{"item_id": "{item.id}", "credential_id": <id>}}'
            reconnect_step = ""

        data = {
            "source_type": source_type,
            "auth_method": "oauth" if oauth_field else "credentials",
            "connect_url": connect_url,
            "index_url": f"{connect_page}?{link_source}",
            "instructions": (
                f"Share this link with the user. They {action_phrase} directly in PostHog — never ask them to "
                "paste credentials or tokens into the chat. The page only stores the connection details; it does "
                "not create the source. Once the user confirms they're done, find the stored credential id via "
                f"data-warehouse-stored-credentials-list (source_type='{source_type}', newest first) and "
                f"{create_step}.{reconnect_step} Stored credentials are "
                "single-use, expire after 24 hours, and are only visible to and consumable by the PostHog user "
                "who entered them — so the page must be filled by the same user this session authenticates as."
            ),
        }
        if return_to_index:
            data["connect_url"] += f"&return_to={CONNECT_RETURN_TO_INDEX}"
            data["instructions"] = (
                f"Share this link with the user. They {action_phrase} directly in PostHog, and never paste "
                "credentials or tokens into the chat. The page creates the source when they save, then returns "
                "them to index_url."
            )
        return Response(status=status.HTTP_200_OK, data=SourceConnectLinkSerializer(data).data)
