from typing import Any

from django.conf import settings
from django.http import HttpRequest

from drf_spectacular.utils import OpenApiResponse, extend_schema
from loginas.utils import is_impersonated_session
from rest_framework import permissions, serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.request import Request
from rest_framework.response import Response

from posthog.api.documentation import PostHogAutoSchema
from posthog.auth import SessionAuthentication
from posthog.dataclasses import frozen
from posthog.ip_restrictions import get_ip_restriction_denial, get_restriction_client_ip
from posthog.models import User
from posthog.models.activity_logging.signal_handlers import log_account_switch_activity
from posthog.ph_client import feature_enabled_or_false
from posthog.rate_limit import IPThrottle
from posthog.session.account_switching import (
    MAX_SIGNED_IN_ACCOUNTS,
    AccountSet,
    ParkedAccount,
    ParkedAccounts,
    account_set_unlocked,
    accounts_cookie_name,
    activate_parked_session,
    end_sessions,
    load_parked_accounts,
    park_active_session,
    read_account_set,
    store_account_set,
    without_session,
    write_accounts_cookie,
)
from posthog.session.activity import session_public_id
from posthog.session.risk import RiskTier, evaluate_session_risk

ACCOUNT_SWITCHING_FLAG = "account-switching"


class SignedInAccountSerializer(serializers.Serializer):
    id = serializers.UUIDField(
        help_text="Identifies this account's session on this browser. Pass it to the switch action."
    )
    email = serializers.EmailField(help_text="The account's email address.")
    first_name = serializers.CharField(help_text="The account's first name.")
    last_name = serializers.CharField(help_text="The account's last name.")
    is_current = serializers.BooleanField(help_text="Whether this is the account the browser uses now.")
    requires_sign_in = serializers.BooleanField(
        help_text="Whether switching to this account needs a sign-in first, as after a logout on this browser."
    )


class SignedInAccountsSerializer(serializers.Serializer):
    accounts = SignedInAccountSerializer(
        many=True, help_text="The accounts signed in on this browser, the current account first."
    )
    max_accounts = serializers.IntegerField(help_text="How many accounts can be signed in on one browser at a time.")


class SwitchAccountSerializer(serializers.Serializer):
    account_id = serializers.UUIDField(help_text="The `id` of a signed-in account that is not the current one.")


class RemoveAccountSerializer(serializers.Serializer):
    account_id = serializers.UUIDField(help_text="The `id` of a signed-in account that is not the current one.")


class LoginAccountsThrottle(IPThrottle):
    # Always on, unlike the global API throttles: the list reads session rows for anonymous callers.
    scope = "login_accounts"
    rate = "60/minute"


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


def _serialize_account(user: User, *, session_key: str, is_current: bool, requires_sign_in: bool) -> dict[str, Any]:
    return {
        "id": session_public_id(session_key),
        "email": user.email,
        "first_name": user.first_name,
        "last_name": user.last_name,
        "is_current": is_current,
        "requires_sign_in": requires_sign_in,
    }


def _ip_denial(request: Request, user: User) -> str | None:
    # A parked account answers to its organization's IP policy before its identity is shown or used,
    # the same as a request made with its session.
    if user.current_organization_id is None:
        return None
    return get_ip_restriction_denial(user, get_restriction_client_ip(request), str(user.current_organization_id))


def _find_account(parked: ParkedAccounts, account_id: str) -> ParkedAccount | None:
    return next((account for account in parked.usable if account.public_id == account_id), None)


def _not_on_this_browser(account_set: AccountSet) -> Response:
    response = Response(
        {"detail": "This account is not signed in on this browser any more."}, status=status.HTTP_404_NOT_FOUND
    )
    write_accounts_cookie(response, account_set)
    return response


def _account_count(active_user: User | None, parked: ParkedAccounts) -> int:
    return len(parked.usable) + (1 if active_user is not None else 0)


@frozen
class _BrowserAccounts:
    active_user: User | None
    account_set: AccountSet
    parked: ParkedAccounts


# `x-internal` keeps this browser-only API out of the public docs, but in the codegen build that gives
# the login page its generated client.
@extend_schema(tags=["login"], extensions={"x-product": "core", "x-internal": True})
class LoginAccountsViewSet(viewsets.ViewSet):
    """The accounts signed in on this browser, and switching between them."""

    include_in_api_docs = True
    permission_classes = (permissions.AllowAny,)
    throttle_classes = [LoginAccountsThrottle]
    schema = _AccountListSchema()

    def _load(self, request: Request) -> _BrowserAccounts:
        http_request: HttpRequest = request._request
        active_user = _session_user(request)
        account_set = read_account_set(http_request)
        parked = load_parked_accounts(account_set.session_keys, active_user=active_user)
        if parked.unusable_keys:
            end_sessions(parked.unusable_keys)
            account_set = store_account_set(
                AccountSet(key=account_set.key, session_keys=parked.usable_keys, user_ids=account_set.user_ids)
            )
        return _BrowserAccounts(active_user=active_user, account_set=account_set, parked=parked)

    @extend_schema(responses={200: SignedInAccountsSerializer})
    def list(self, request: Request) -> Response:
        loaded = self._load(request)
        unlocked = account_set_unlocked(request._request, loaded.account_set, loaded.active_user)

        accounts: list[dict[str, Any]] = []
        active_key = request.session.session_key
        if loaded.active_user is not None and active_key is not None:
            accounts.append(
                _serialize_account(loaded.active_user, session_key=active_key, is_current=True, requires_sign_in=False)
            )
        accounts.extend(
            _serialize_account(
                account.user, session_key=account.session_key, is_current=False, requires_sign_in=not unlocked
            )
            for account in loaded.parked.usable
            if _ip_denial(request, account.user) is None
        )

        response = Response(
            SignedInAccountsSerializer({"accounts": accounts, "max_accounts": MAX_SIGNED_IN_ACCOUNTS}).data
        )
        if accounts_cookie_name() in request.COOKIES:
            write_accounts_cookie(response, loaded.account_set)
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

        loaded = self._load(request)
        if _account_count(active_user, loaded.parked) >= MAX_SIGNED_IN_ACCOUNTS:
            raise ValidationError(
                f"You can sign in to at most {MAX_SIGNED_IN_ACCOUNTS} accounts on one browser.",
                code="account_limit",
            )

        account_set = park_active_session(request._request, active_user, loaded.account_set, loaded.parked)

        response = Response(status=status.HTTP_204_NO_CONTENT)
        write_accounts_cookie(response, account_set)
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

        loaded = self._load(request)
        account = _find_account(loaded.parked, str(serializer.validated_data["account_id"]))
        if account is None:
            return _not_on_this_browser(loaded.account_set)

        if not account_set_unlocked(request._request, loaded.account_set, loaded.active_user):
            raise PermissionDenied("Sign in to this account to use it again.", code="sign_in_required")

        ip_denial = _ip_denial(request, account.user)
        if ip_denial is not None:
            raise PermissionDenied(ip_denial)

        account_set = activate_parked_session(request._request, account, loaded.account_set, loaded.parked)

        if settings.SESSION_RISK_ENABLED and evaluate_session_risk(request._request) == RiskTier.HIGH:
            request._request.session.flush()
            response = Response(
                {"detail": "Sign in to this account again.", "code": "sign_in_required"},
                status=status.HTTP_403_FORBIDDEN,
            )
            write_accounts_cookie(response, account_set)
            return response

        log_account_switch_activity(account.user, request._request)

        response = Response(status=status.HTTP_204_NO_CONTENT)
        write_accounts_cookie(response, account_set)
        return response

    @extend_schema(
        request=RemoveAccountSerializer,
        responses={
            204: OpenApiResponse(description="The account is logged out on this browser."),
            404: OpenApiResponse(description="The account is not signed in on this browser any more."),
        },
    )
    @action(detail=False, methods=["post"])
    def remove(self, request: Request) -> Response:
        """Log out of an account that is signed in on this browser but is not the current one."""
        _enforce_csrf(request)

        serializer = RemoveAccountSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        loaded = self._load(request)
        account = _find_account(loaded.parked, str(serializer.validated_data["account_id"]))
        if account is None:
            return _not_on_this_browser(loaded.account_set)

        end_sessions([account.session_key])
        account_set = store_account_set(without_session(loaded.account_set, account))

        response = Response(status=status.HTTP_204_NO_CONTENT)
        write_accounts_cookie(response, account_set)
        return response
