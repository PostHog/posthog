from typing import Any

from django.http import HttpRequest

from drf_spectacular.utils import OpenApiResponse, extend_schema
from loginas.utils import is_impersonated_session
from rest_framework import permissions, serializers, status, viewsets
from rest_framework.authentication import SessionAuthentication
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.request import Request
from rest_framework.response import Response

from posthog.api.documentation import PostHogAutoSchema
from posthog.models import User
from posthog.models.activity_logging.signal_handlers import log_account_switch_activity
from posthog.ph_client import feature_enabled_or_false
from posthog.session.account_switching import (
    MAX_SIGNED_IN_ACCOUNTS,
    ParkedAccounts,
    activate_parked_session,
    end_sessions,
    load_parked_accounts,
    park_active_session,
    read_parked_session_keys,
    write_parked_session_keys,
)
from posthog.session.activity import session_public_id

ACCOUNT_SWITCHING_FLAG = "account-switching"


class SignedInAccountSerializer(serializers.Serializer):
    id = serializers.UUIDField(
        help_text="Identifies this account's session on this browser. Pass it to the switch action."
    )
    email = serializers.EmailField(help_text="The account's email address.")
    first_name = serializers.CharField(help_text="The account's first name.")
    last_name = serializers.CharField(help_text="The account's last name.")
    is_current = serializers.BooleanField(help_text="Whether this is the account the browser uses now.")


class SignedInAccountsSerializer(serializers.Serializer):
    accounts = SignedInAccountSerializer(
        many=True, help_text="The accounts signed in on this browser, the current account first."
    )
    max_accounts = serializers.IntegerField(help_text="How many accounts can be signed in on one browser at a time.")


class SwitchAccountSerializer(serializers.Serializer):
    account_id = serializers.UUIDField(help_text="The `id` of a signed-in account that is not the current one.")


class _AccountListSchema(PostHogAutoSchema):
    def _is_list_view(self, serializer: Any = None) -> bool:
        return False


def _enforce_csrf(request: Request) -> None:
    # DRF exempts its views from CSRF and checks it only for an authenticated session. The account
    # list page is anonymous when every account is parked, so these actions check it themselves.
    SessionAuthentication().enforce_csrf(request)


def _session_user(request: Request) -> User | None:
    user = request.user
    return user if isinstance(user, User) and user.is_authenticated else None


def _serialize_account(user: User, *, session_key: str, is_current: bool) -> dict[str, Any]:
    return {
        "id": session_public_id(session_key),
        "email": user.email,
        "first_name": user.first_name,
        "last_name": user.last_name,
        "is_current": is_current,
    }


def _account_count(active_user: User | None, parked: ParkedAccounts) -> int:
    return len(parked.usable) + (1 if active_user is not None else 0)


# `x-internal` keeps this browser-only API out of the public docs, but in the codegen build that gives
# the login page its generated client.
@extend_schema(tags=["login"], extensions={"x-product": "core", "x-internal": True})
class LoginAccountsViewSet(viewsets.ViewSet):
    """The accounts signed in on this browser, and switching between them."""

    include_in_api_docs = True
    permission_classes = (permissions.AllowAny,)
    schema = _AccountListSchema()

    def _load(self, request: Request) -> tuple[User | None, ParkedAccounts]:
        http_request: HttpRequest = request._request
        active_user = _session_user(request)
        parked = load_parked_accounts(read_parked_session_keys(http_request), active_user=active_user)
        return active_user, parked

    @extend_schema(responses={200: SignedInAccountsSerializer})
    def list(self, request: Request) -> Response:
        active_user, parked = self._load(request)

        accounts: list[dict[str, Any]] = []
        active_key = request.session.session_key
        if active_user is not None and active_key is not None:
            accounts.append(_serialize_account(active_user, session_key=active_key, is_current=True))
        accounts.extend(
            _serialize_account(account.user, session_key=account.session_key, is_current=False)
            for account in parked.usable
        )

        response = Response(
            SignedInAccountsSerializer({"accounts": accounts, "max_accounts": MAX_SIGNED_IN_ACCOUNTS}).data
        )
        if parked.unusable_keys:
            write_parked_session_keys(response, parked.usable_keys)
        return response

    @extend_schema(
        request=None,
        responses={
            204: OpenApiResponse(description="The current account is set aside. The browser can sign in again."),
        },
    )
    @action(detail=False, methods=["post"])
    def add(self, request: Request) -> Response:
        """Set the current account aside so that the browser can sign in to another one."""
        _enforce_csrf(request)

        active_user = _session_user(request)
        if active_user is None:
            raise PermissionDenied("Sign in before you add another account.")

        if is_impersonated_session(request._request):
            raise PermissionDenied("You cannot add an account while you impersonate a user.")

        if not feature_enabled_or_false(
            ACCOUNT_SWITCHING_FLAG,
            str(active_user.distinct_id),
            person_properties={"email": active_user.email},
            send_feature_flag_events=False,
        ):
            raise PermissionDenied("Adding another account is not available.")

        _, parked = self._load(request)
        if _account_count(active_user, parked) >= MAX_SIGNED_IN_ACCOUNTS:
            raise ValidationError(
                f"You can sign in to at most {MAX_SIGNED_IN_ACCOUNTS} accounts on one browser.",
                code="account_limit",
            )

        end_sessions(parked.unusable_keys)
        keys = park_active_session(request._request, parked)

        response = Response(status=status.HTTP_204_NO_CONTENT)
        write_parked_session_keys(response, keys)
        return response

    @extend_schema(
        request=SwitchAccountSerializer,
        responses={
            204: OpenApiResponse(description="The browser now uses the chosen account."),
            404: OpenApiResponse(description="The account is not signed in on this browser any more."),
        },
    )
    @action(detail=False, methods=["post"])
    def switch(self, request: Request) -> Response:
        """Make another account that is signed in on this browser the current one."""
        _enforce_csrf(request)

        if is_impersonated_session(request._request):
            raise PermissionDenied("You cannot switch accounts while you impersonate a user.")

        serializer = SwitchAccountSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        account_id = str(serializer.validated_data["account_id"])

        _, parked = self._load(request)
        account = next((account for account in parked.usable if account.public_id == account_id), None)

        end_sessions(parked.unusable_keys)

        if account is None:
            response = Response(
                {"detail": "This account is not signed in on this browser any more."},
                status=status.HTTP_404_NOT_FOUND,
            )
            write_parked_session_keys(response, parked.usable_keys)
            return response

        keys = activate_parked_session(request._request, account, parked)
        log_account_switch_activity(account.user, request._request)

        response = Response(status=status.HTTP_204_NO_CONTENT)
        write_parked_session_keys(response, keys)
        return response
