"""Interactive OAuth consent for existing users.

The orchestrator redirects the user to GET /api/agentic/authorize; on approval
(automatic for trusted partners, via the in-app consent page otherwise) we
issue an auth code and redirect back to the orchestrator callback. The
pending/confirm endpoints back the in-app consent page, so unlike the rest of
this package they authenticate the browser session and speak the frontend's
plain error shapes, not the partner envelopes.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import contextmanager
from functools import partial
from typing import Any, cast
from urllib.parse import urlencode

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import HttpResponseRedirect
from django.http.response import HttpResponseBase

from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from posthog.caching.signed_provisioning_records import ProvisioningRecordType, get_signed_record
from posthog.exceptions_capture import capture_exception
from posthog.helpers.two_factor_session import enforce_two_factor, missing_two_factor_step
from posthog.helpers.verified_domain_enforcement import VERIFIED_DOMAIN_REQUIRED_ERROR
from posthog.ip_restrictions import enforce_ip_restrictions
from posthog.middleware import organization_block_page
from posthog.models.oauth import OAuthApplication
from posthog.models.organization import Organization, OrganizationMembership
from posthog.models.organization_domain import OrganizationDomain
from posthog.models.team.team import Team
from posthog.models.user import User

from ee.api.agentic_provisioning.accounts import (
    PartnerOrganizationChanged,
    find_partner_organization,
    get_callback_url,
    get_or_create_partner_organization_team,
    mint_pending_auth_code,
    resolve_pending_partner,
)
from ee.api.agentic_provisioning.analytics import capture_provisioning_event
from ee.api.agentic_provisioning.constants import (
    AUTH_CODE_CACHE_PREFIX,
    PENDING_AUTH_CACHE_PREFIX,
    SAFE_STATE_RE,
    provisioning_cache,
)
from ee.api.agentic_provisioning.teams import ProjectCreationRefusedError, assert_user_can_create_project
from ee.api.agentic_provisioning.tokens import user_can_access_team


def _sanitize_state(state: str) -> str:
    return re.sub(r"[^A-Za-z0-9_\-]", "", state)


def _claim_pending_auth_code(
    pending: dict[str, Any], pending_key: str, *, user_id: int, org_id: str, team_id: int
) -> str | None:
    # Mint the auth code BEFORE deleting pending state so a cache hiccup
    # between the two doesn't leave the user with no recovery path. Two concurrent
    # approvals both mint, so only the one whose delete removes the state keeps its code.
    code = mint_pending_auth_code(pending, user_id=user_id, org_id=org_id, team_id=team_id)
    if provisioning_cache.delete(pending_key):
        return code
    provisioning_cache.delete(f"{AUTH_CODE_CACHE_PREFIX}{code}")
    return None


def _claim_or_roll_back(pending: dict[str, Any], pending_key: str, *, user_id: int, team: Team) -> str | None:
    code = _claim_pending_auth_code(
        pending, pending_key, user_id=user_id, org_id=str(team.organization_id), team_id=team.id
    )
    if code is None:
        transaction.set_rollback(True)
    return code


@contextmanager
def _atomic_surviving_commit_hooks() -> Iterator[None]:
    # The claim deletes the pending consent before this transaction commits, so an on_commit hook
    # that raises afterwards must not turn a committed confirm into a 500 the user cannot retry.
    committed = False

    def mark_committed() -> None:
        nonlocal committed
        committed = True

    try:
        with transaction.atomic():
            transaction.on_commit(mark_committed)
            yield
    except Exception as error:
        if not committed:
            raise
        capture_exception(error)


def _partner_deactivated_redirect(pending_key: str) -> HttpResponseRedirect:
    provisioning_cache.delete(pending_key)
    capture_provisioning_event("authorize", "partner_deactivated")
    return HttpResponseRedirect(f"{settings.SITE_URL}?error=partner_deactivated")


def _consent_page_url(params: dict[str, str]) -> str:
    return f"{settings.SITE_URL.rstrip('/')}/agentic/authorize?{urlencode(params)}"


def _consent_page_redirect(state: str) -> HttpResponseRedirect:
    capture_provisioning_event("authorize", "selection_required")

    return HttpResponseRedirect(_consent_page_url({"state": _sanitize_state(state)}))


def _project_creation_refused_redirect(state: str, refused: ProjectCreationRefusedError) -> HttpResponseRedirect:
    capture_provisioning_event("authorize", "project_creation_refused", error_code=refused.code)

    return HttpResponseRedirect(_consent_page_url({"state": _sanitize_state(state), "error": refused.code}))


def _paying_partner(partner: OAuthApplication | None) -> OAuthApplication | None:
    return partner if partner is not None and partner.provisioning.pays_for_customers else None


def _consent_changed_response(partner: OAuthApplication | None) -> Response:
    capture_provisioning_event("authorize_confirm", "consent_changed", partner=partner)
    return Response({"error": "consent_changed"}, status=409)


def _reachable_teams_or_new_project(user: User, memberships: list[OrganizationMembership]) -> list[Team]:
    """The non-demo teams the user can reach, or a new project in their first organization when there are none.

    Raises ProjectCreationRefusedError when a new project is needed and the user may not create it.
    """
    # Only teams the user can actually reach are eligible: the auto-approve path
    # mints a code for the first one without further checks.
    org_ids = [m.organization_id for m in memberships]
    non_demo_teams = [
        team
        for team in Team.objects.filter(organization_id__in=org_ids, is_demo=False)
        if user_can_access_team(user, team)
    ]
    if non_demo_teams:
        return non_demo_teams

    organization = memberships[0].organization
    assert_user_can_create_project(user, organization)
    team = Team.objects.create_with_data(initiating_user=user, organization=organization)
    capture_provisioning_event("authorize", "auto_created_project", team_id=team.id)
    return [team]


def _login_policy_unmet(request: Any, user: User, organization: Organization) -> bool:
    try:
        enforce_ip_restrictions(request, user, organization_id=str(organization.id))
    except PermissionDenied:
        return True
    return missing_two_factor_step(
        request, user, organization
    ) is not None or OrganizationDomain.objects.is_user_blocked_by_domain_enforcement(user, organization)


def _authorize_organization(request: Request, user: User, organization: Organization) -> None:
    enforce_ip_restrictions(request, user, request.successful_authenticator, organization_id=str(organization.id))
    # Session auth checks only the current organization's policies, and the code meets no check later.
    enforce_two_factor(request, user, organization)
    if OrganizationDomain.objects.is_user_blocked_by_domain_enforcement(user, organization):
        raise PermissionDenied(detail=VERIFIED_DOMAIN_REQUIRED_ERROR, code="verified_domain_required")


def _partner_team_refused_response(
    partner: OAuthApplication | None, refused: PartnerOrganizationChanged | ProjectCreationRefusedError
) -> Response:
    if isinstance(refused, PartnerOrganizationChanged):
        return _consent_changed_response(partner)

    capture_provisioning_event(
        "authorize_confirm", "project_creation_refused", partner=partner, error_code=refused.code
    )
    return Response({"error": refused.code}, status=403)


@login_required
def agentic_authorize(request: Any) -> HttpResponseBase:
    state = request.GET.get("state", "")
    if not state or not SAFE_STATE_RE.match(state):
        capture_provisioning_event("authorize", "missing_state")
        return HttpResponseRedirect(f"{settings.SITE_URL}?error=missing_state")

    pending_key = f"{PENDING_AUTH_CACHE_PREFIX}{state}"
    pending = get_signed_record(provisioning_cache, ProvisioningRecordType.AGENTIC_PENDING_CONSENT, pending_key)
    if pending is None:
        capture_provisioning_event("authorize", "expired_state")
        return HttpResponseRedirect(f"{settings.SITE_URL}?error=expired_or_invalid_state")

    if request.user.email != pending["email"]:
        capture_provisioning_event("authorize", "email_mismatch")
        mismatch_params = urlencode(
            {
                "expected_email": pending["email"],
                "current_email": request.user.email,
                "partner_name": pending.get("partner_name", ""),
                "state": state,
            }
        )
        return HttpResponseRedirect(f"{settings.SITE_URL.rstrip('/')}/agentic/account-mismatch?{mismatch_params}")

    user = request.user
    partner_app = resolve_pending_partner(pending.get("partner_id", ""))
    paying_partner = _paying_partner(partner_app)
    if paying_partner is not None:
        # The confirm step puts this partner's project in an organization the partner pays
        # for, so no project of the user's is created, picked, or auto-approved here, and a
        # user without an organization can still connect.
        if not paying_partner.provisioning_allowed:
            return _partner_deactivated_redirect(pending_key)
        return _consent_page_redirect(state)

    memberships = list(user.organization_memberships.select_related("organization").all())
    if not memberships:
        capture_provisioning_event("authorize", "no_organization")
        return HttpResponseRedirect(f"{settings.SITE_URL}?error=no_organization")

    # A plain Django view skips session auth's 2FA and domain checks, and the IP middleware checks only
    # the current organization. The consent page enforces all three, so nothing is created or approved here.
    organization = memberships[0].organization
    if _login_policy_unmet(request, user, organization):
        return _consent_page_redirect(state)

    try:
        non_demo_teams = _reachable_teams_or_new_project(user, memberships)
    except ProjectCreationRefusedError as refused:
        return _project_creation_refused_redirect(state, refused)

    # Re-check partner is still active (could have been deactivated since account_requests)
    is_trusted_partner = False
    if partner_app is not None:
        if not partner_app.provisioning_allowed:
            return _partner_deactivated_redirect(pending_key)
        # Fail closed: a partner-identified pending state missing the flag (e.g. created by an
        # older pod mid-deploy) must still require consent, never silently auto-approve.
        is_trusted_partner = partner_app.provisioning.skip_existing_user_consent and not pending.get(
            "consent_required", True
        )

    if is_trusted_partner and len(memberships) == 1 and len(non_demo_teams) == 1:
        team = non_demo_teams[0]

        callback_url = get_callback_url(partner_app)
        if callback_url is None:
            capture_provisioning_event("authorize", "missing_callback")
            return HttpResponseRedirect(f"{settings.SITE_URL}?error=missing_callback")

        code = _claim_pending_auth_code(
            pending, pending_key, user_id=user.id, org_id=str(organization.id), team_id=team.id
        )
        if code is None:
            capture_provisioning_event("authorize", "expired_state")
            return HttpResponseRedirect(f"{settings.SITE_URL}?error=expired_or_invalid_state")

        capture_provisioning_event("authorize", "auto_redirect", team_id=team.id)

        params = urlencode({"code": code, "state": _sanitize_state(state)})
        return HttpResponseRedirect(f"{callback_url}?{params}")

    return _consent_page_redirect(state)


class AuthorizePendingView(APIView):
    """Return server-verified partner name, scopes and billing for a pending auth state.

    The frontend calls this instead of reading from URL params, preventing
    an attacker from spoofing the partner identity on the consent page.
    """

    permission_classes = [IsAuthenticated]

    def get(self, request: Request) -> Response:
        state = request.query_params.get("state", "")
        if not state or not SAFE_STATE_RE.match(state):
            return Response({"error": "invalid_state"}, status=400)

        pending = get_signed_record(
            provisioning_cache, ProvisioningRecordType.AGENTIC_PENDING_CONSENT, f"{PENDING_AUTH_CACHE_PREFIX}{state}"
        )
        if pending is None:
            return Response({"error": "expired_or_invalid_state"}, status=400)

        user = cast(User, request.user)
        if user.email != pending["email"]:
            return Response({"error": "email_mismatch"}, status=403)

        paying_partner = _paying_partner(resolve_pending_partner(pending.get("partner_id", "")))
        partner_organization = find_partner_organization(user, paying_partner) if paying_partner is not None else None

        return Response(
            {
                "partner_name": pending.get("partner_name", "the requesting app"),
                "scopes": pending.get("scopes", []),
                "pays_for_customers": paying_partner is not None,
                "partner_organization_id": str(partner_organization.id) if partner_organization is not None else None,
                "partner_organization_name": partner_organization.name if partner_organization is not None else None,
            }
        )


class AuthorizeConfirmView(APIView):
    _ip_restrictions_use_view_scope = True
    permission_classes = [IsAuthenticated]

    def post(self, request: Request) -> Response:
        state = request.data.get("state", "")
        if not state or not SAFE_STATE_RE.match(state):
            capture_provisioning_event("authorize_confirm", "invalid_request")
            return Response({"error": "state and team_id are required"}, status=400)

        pending_key = f"{PENDING_AUTH_CACHE_PREFIX}{state}"
        pending = get_signed_record(provisioning_cache, ProvisioningRecordType.AGENTIC_PENDING_CONSENT, pending_key)
        if pending is None:
            capture_provisioning_event("authorize_confirm", "expired_state")
            return Response({"error": "expired_or_invalid_state"}, status=400)

        user = cast(User, request.user)

        if user.email != pending["email"]:
            capture_provisioning_event("authorize_confirm", "email_mismatch")
            return Response({"error": "email_mismatch"}, status=403)

        confirm_partner = resolve_pending_partner(pending.get("partner_id", ""))
        paying_partner = _paying_partner(confirm_partner)

        if (request.data.get("pays_for_customers") is True) != (paying_partner is not None):
            return _consent_changed_response(confirm_partner)

        # A paying partner's consent page has no project picker, so it sends no team_id, and
        # a team_id sent anyway is ignored.
        team_id = request.data.get("team_id")
        if team_id is None and paying_partner is None:
            capture_provisioning_event("authorize_confirm", "invalid_request")
            return Response({"error": "state and team_id are required"}, status=400)

        authorize_organization = partial(_authorize_organization, request, user)

        if paying_partner is None:
            try:
                team = Team.objects.get(id=team_id, is_demo=False)
            except Team.DoesNotExist:
                capture_provisioning_event("authorize_confirm", "team_not_found", team_id=team_id)
                return Response({"error": "team_not_found"}, status=404)

            # The user picks the team here, so consent does not imply access: check
            # team level too, or an org member excluded from a private project could
            # approve a code scoped to it.
            in_org = user.organization_memberships.filter(organization_id=team.organization_id).exists()
            if (
                not in_org
                or not user_can_access_team(user, team)
                or organization_block_page(team.organization) is not None
            ):
                capture_provisioning_event("authorize_confirm", "team_not_accessible", team_id=team_id)
                return Response({"error": "team_not_accessible"}, status=403)

            authorize_organization(team.organization)

        if confirm_partner is not None and not confirm_partner.provisioning_allowed:
            provisioning_cache.delete(pending_key)
            capture_provisioning_event("authorize_confirm", "partner_deactivated", partner=confirm_partner)
            return Response({"error": "partner_deactivated"}, status=403)

        callback_url = get_callback_url(confirm_partner)
        if callback_url is None:
            capture_provisioning_event("authorize_confirm", "missing_callback", partner=confirm_partner)
            return Response({"error": "missing_callback"}, status=400)

        success_properties: dict[str, object] = {}
        try:
            # The claim runs inside this transaction, so a confirm that loses the pending state to
            # another tab, an expiry or a newer consent commits no organization or project.
            with _atomic_surviving_commit_hooks():
                if paying_partner is not None:
                    # Resolved only once every check above has passed, so a refused confirm leaves no
                    # organization behind.
                    team, created = get_or_create_partner_organization_team(
                        user,
                        paying_partner,
                        approved_organization_id=request.data.get("partner_organization_id"),
                        authorize_organization=authorize_organization,
                    )
                    success_properties["partner_organization"] = "created" if created else "reused"

                code = _claim_or_roll_back(pending, pending_key, user_id=user.id, team=team)
        except (PartnerOrganizationChanged, ProjectCreationRefusedError) as refused:
            return _partner_team_refused_response(confirm_partner, refused)

        if code is None:
            capture_provisioning_event("authorize_confirm", "expired_state")
            return Response({"error": "expired_or_invalid_state"}, status=400)

        params = urlencode({"code": code, "state": _sanitize_state(state)})
        redirect_url = f"{callback_url}?{params}"

        capture_provisioning_event(
            "authorize_confirm", "success", partner=confirm_partner, team_id=team.id, **success_properties
        )

        return Response({"redirect_url": redirect_url})
