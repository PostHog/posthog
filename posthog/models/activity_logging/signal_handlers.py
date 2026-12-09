import sys
import time
import dataclasses
from collections.abc import Callable
from datetime import timedelta
from typing import Literal, Optional, Unpack

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.signals import user_logged_in, user_logged_out
from django.core.signing import TimestampSigner
from django.db.models.signals import pre_delete
from django.dispatch import receiver
from django.http import HttpRequest

import structlog
from loginas import settings as la_settings
from prometheus_client import Counter

from posthog.caching.login_device_cache import check_and_cache_login_device
from posthog.constants import AUTH_BACKEND_DISPLAY_NAMES
from posthog.dataclasses import frozen
from posthog.exceptions_capture import capture_exception
from posthog.helpers.impersonation import (
    get_original_user_from_session,
    get_original_user_id_from_session,
    is_impersonated,
)
from posthog.models import Organization, PersonalAPIKey, Tag, TaggedItem
from posthog.models.activity_logging.activity_log import (
    ActivityContextBase,
    ActivityScope,
    Change,
    Detail,
    LogActivityEntry,
    bulk_log_activity,
    changes_between,
    field_name_overrides,
    log_activity,
    mask_change_values,
    mask_dict_values,
)
from posthog.models.activity_logging.model_activity import (
    get_current_trigger,
    get_current_user,
    get_was_impersonated,
    is_owner_logging_tag_changes,
)
from posthog.models.activity_logging.personal_api_key_utils import (
    log_personal_api_key_activity,
    log_personal_api_key_scope_change,
)
from posthog.models.activity_logging.project_secret_api_key_utils import log_project_secret_api_key_activity
from posthog.models.activity_logging.tag_utils import get_tagged_item_related_object_info
from posthog.models.activity_logging.utils import activity_storage
from posthog.models.identity_provider_config import IdentityProviderConfig
from posthog.models.oauth import OAuthApplication
from posthog.models.organization import OrganizationMembership
from posthog.models.organization_domain import OrganizationDomain
from posthog.models.organization_invite import OrganizationInvite
from posthog.models.organization_ip_restrictions import OrganizationIPRestrictions
from posthog.models.project_secret_api_key import ProjectSecretAPIKey
from posthog.models.signals import model_activity_signal, mutable_receiver
from posthog.models.user import User
from posthog.models.workload_trust_policy import WorkloadTrustPolicy, WorkloadTrustPolicyRequest
from posthog.session.activity import session_activity_credential
from posthog.session.models import Session
from posthog.utils import get_ip_address, get_short_user_agent

logger = structlog.get_logger(__name__)
oidc_logger = structlog.get_logger("posthog.auth.oidc")
OIDC_LOGIN_CONFIG_ATTR = "oidc_login_config"


@dataclasses.dataclass(frozen=True)
class UserLoginContext(ActivityContextBase):
    login_method: str
    ip_address: str
    user_agent: str
    reauth: bool


@frozen(slots=False)
class OIDCUserLoginContext(UserLoginContext):
    identity_provider_config_id: str
    issuer_url: str


@dataclasses.dataclass(frozen=True)
class UserLogoutContext(ActivityContextBase):
    ip_address: str
    user_agent: str


def _get_logout_user_context(user, request):
    """Determine the correct user context and attribution for logout activity logging."""
    was_impersonated = is_impersonated(request)
    log_user = user
    item_id = str(user.id)

    if was_impersonated and hasattr(request, "session") and request.session:
        admin_user = get_original_user_from_session(request)
        if admin_user:
            log_user = admin_user
            item_id = str(user.id)

    return was_impersonated, log_user, item_id


def _detect_impersonation_for_login(user, request):
    """Detect impersonation context for login events using stack inspection and session state."""
    has_impersonation_session = (
        hasattr(request, "session") and request.session and la_settings.USER_SESSION_FLAG in request.session
    )

    # Walk raw frames instead of inspect.stack(): the latter resolves source context for
    # every frame (linecache + sys.modules scans), which costs ~200ms per login.
    frame = sys._getframe().f_back
    while frame is not None:
        if "loginas" in frame.f_code.co_filename:
            try:
                if "original_user_pk" in frame.f_locals:
                    User = get_user_model()
                    original_user_pk = frame.f_locals["original_user_pk"]
                    admin_user = User.objects.get(pk=original_user_pk)
                    return True, admin_user, str(user.id), "impersonation"
            except Exception:
                pass

            return True, user, str(user.id), "impersonation"
        frame = frame.f_back

    if has_impersonation_session:
        try:
            original_user_pk = TimestampSigner().unsign(
                request.session.get(la_settings.USER_SESSION_FLAG),
                max_age=timedelta(days=la_settings.USER_SESSION_DAYS_TIMESTAMP),
            )
            User = get_user_model()
            admin_user = User.objects.get(pk=original_user_pk)
            return True, admin_user, str(user.id), "impersonation"
        except Exception:
            pass

    return False, user, str(user.id), "normal"


def _determine_login_method(request, was_impersonated):
    """Determine the login method based on the request and impersonation status."""

    if was_impersonated:
        return "Impersonation"

    backend = request.session.get("_auth_user_backend", "django.contrib.auth.backends.ModelBackend")
    login_method = AUTH_BACKEND_DISPLAY_NAMES.get(backend, "Unknown")

    return login_method


def _record_current_session_credential(request: HttpRequest, *, impersonated_by_id: int | None = None) -> None:
    """Record the session that the login leaves behind.

    The session resolver of `ActivityLoggingMiddleware` does not cover a login. A fresh sign-in was
    anonymous when the middleware ran, so the middleware set no resolver. A login that switches
    users fails the resolver's user check, so the resolver returns no credential.
    """
    if not activity_storage.is_request_scoped():
        return
    activity_storage.set_credential(
        session_activity_credential(request, impersonated_by_id or get_original_user_id_from_session(request))
    )


def log_login_activity(
    user: User,
    request: HttpRequest,
    *,
    login_method: str,
    reauth: bool,
    was_impersonated: bool = False,
    log_user: User | None = None,
    item_id: str | None = None,
) -> None:
    """Write the `logged_in` audit entry.

    Also called directly for an SSO step-up re-auth, which keeps its session and so never fires
    `user_logged_in` (see `posthog.api.authentication.social_reauth`).
    """
    # `login_as` fires `user_logged_in` before it stores the staff user in the session, so on the
    # row that starts an impersonation only the detected staff user can name the impersonator.
    impersonated_by_id = log_user.pk if was_impersonated and log_user is not None and log_user.pk != user.pk else None
    _record_current_session_credential(request, impersonated_by_id=impersonated_by_id)

    organization_id = user.current_organization_id

    if login_method == "OIDC":
        oidc_logger.info(
            "oidc_sign_in_succeeded",
            user_id=user.id,
            identity_provider_config_id=request.session.get("oidc_config_id"),
            organization_id=request.session.get("oidc_organization_id"),
            reauth=reauth,
        )

    if organization_id is None:
        logger.info("Skipping login activity log - user has no organization", user_id=user.id)
        return

    context = UserLoginContext(
        login_method=login_method,
        ip_address=get_ip_address(request),
        user_agent=get_short_user_agent(request),
        reauth=reauth,
    )
    oidc_config = getattr(request, OIDC_LOGIN_CONFIG_ATTR, None)
    if login_method == "OIDC" and isinstance(oidc_config, IdentityProviderConfig):
        # Login rows belong to the user's current organization, which can differ from the provider's.
        if oidc_config.organization_id == organization_id:
            context = OIDCUserLoginContext(
                **dataclasses.asdict(context),
                identity_provider_config_id=str(oidc_config.id),
                issuer_url=oidc_config.oidc_issuer_url,
            )

    log_activity(
        organization_id=organization_id,
        team_id=None,
        user=log_user or user,
        item_id=item_id or str(user.id),
        scope="User",
        activity="logged_in",
        detail=Detail(
            name=user.email,
            changes=[],
            context=context,
        ),
        was_impersonated=was_impersonated,
    )


@receiver(user_logged_in)
def log_user_login_activity(sender, user, request: HttpRequest, **kwargs):  # noqa: ARG001
    try:
        was_impersonated, log_user, item_id, _ = _detect_impersonation_for_login(user, request)

        log_login_activity(
            user,
            request,
            login_method=_determine_login_method(request, was_impersonated),
            reauth=request.session.get("reauth") == "true",
            was_impersonated=was_impersonated,
            log_user=log_user,
            item_id=item_id,
        )
    except Exception as e:
        logger.exception("Failed to log user login activity", user_id=user.id, error=e)
        capture_exception(e)


@receiver(user_logged_out)
def log_user_logout_activity(sender, user, request: HttpRequest, **kwargs):  # noqa: ARG001
    if not user:
        return

    try:
        was_impersonated, log_user, item_id = _get_logout_user_context(user, request)

        ip_address = get_ip_address(request)
        user_agent = get_short_user_agent(request)

        organization_id = user.current_organization_id

        if organization_id is None:
            logger.info("Skipping logout activity log - user has no organization", user_id=user.id)
            return

        log_activity(
            organization_id=organization_id,
            team_id=None,
            user=log_user,
            item_id=item_id,
            scope="User",
            activity="logged_out",
            detail=Detail(
                name=user.email,
                changes=[],
                context=UserLogoutContext(
                    ip_address=ip_address,
                    user_agent=user_agent,
                ),
            ),
            was_impersonated=was_impersonated,
        )
    except Exception as e:
        logger.exception("Failed to log user logout activity", user_id=user.id, error=e)
        capture_exception(e)


@mutable_receiver(model_activity_signal, sender=User)
def log_user_change_activity(
    sender: type[User],
    scope: ActivityScope,
    before_update: User | None,
    after_update: User | None,
    activity: str,
    user: User | None,
    was_impersonated: bool = False,
    **kwargs,
) -> None:
    """
    Handle User model activity signals for create and update events.

    Unlike other models that log to a single organization, User activity is logged to ALL
    organizations the user belongs to.
    """
    try:
        target_user = after_update or before_update

        if not target_user:
            return

        memberships = list(target_user.organization_memberships.all())

        if not memberships:
            logger.info(
                "Skipping user activity log - user has no organization memberships",
                user_id=target_user.id,
                activity=activity,
            )
            return

        changes = changes_between(scope, previous=before_update, current=after_update)
        user_name = f"{target_user.first_name} {target_user.last_name}".strip() or target_user.email

        log_entries: list[LogActivityEntry] = []
        for membership in memberships:
            log_entries.append(
                LogActivityEntry(
                    organization_id=membership.organization_id,
                    team_id=None,
                    user=user,
                    item_id=target_user.id,
                    scope=scope,
                    activity=activity,
                    detail=Detail(
                        changes=changes,
                        name=user_name,
                    ),
                    was_impersonated=was_impersonated,
                )
            )

        if log_entries:
            bulk_log_activity(log_entries)

    except Exception as e:
        logger.exception(
            "Failed to log user activity",
            user_id=target_user.id if target_user else None,
            activity=activity,
            error=e,
        )
        capture_exception(e)


@mutable_receiver(model_activity_signal, sender=OrganizationIPRestrictions)
def handle_organization_ip_restrictions_change(
    sender: type[OrganizationIPRestrictions],
    scope: ActivityScope,
    before_update: OrganizationIPRestrictions | None,
    after_update: OrganizationIPRestrictions | None,
    activity: str,
    user: User | None,
    was_impersonated: bool = False,
    **kwargs: object,
) -> None:
    instance = after_update or before_update
    if instance is None:
        return
    changes = changes_between(scope, previous=before_update, current=after_update)
    if before_update is None and after_update is not None:
        changes = [
            Change(
                type=scope,
                field=field_name_overrides[scope][field],
                action="created",
                after=getattr(after_update, field),
            )
            for field in ("ip_restrictions", "enabled")
        ]
    log_activity(
        organization_id=instance.organization_id,
        team_id=None,
        user=user,
        was_impersonated=was_impersonated,
        item_id=instance.id,
        scope=scope,
        activity=activity,
        detail=Detail(
            changes=changes,
            name="Organization IP restrictions",
        ),
    )


@dataclasses.dataclass(frozen=True)
class OrganizationDomainContext(ActivityContextBase):
    organization_id: str
    organization_name: str
    domain: str


@mutable_receiver(model_activity_signal, sender=OrganizationDomain)
def handle_organization_domain_change(
    sender, scope, before_update, after_update, activity, user, was_impersonated=False, **kwargs
):
    domain_instance = after_update or before_update

    if not domain_instance:
        return

    context = OrganizationDomainContext(
        organization_id=str(domain_instance.organization_id),
        organization_name=domain_instance.organization.name,
        domain=domain_instance.domain,
    )

    if activity == "created":
        detail_name = f"Domain {domain_instance.domain} added to {domain_instance.organization.name}"
    elif activity == "deleted":
        detail_name = f"Domain {domain_instance.domain} removed from {domain_instance.organization.name}"
    else:
        detail_name = f"Domain {domain_instance.domain} updated in {domain_instance.organization.name}"

    log_activity(
        organization_id=domain_instance.organization_id,
        team_id=None,
        user=user,
        was_impersonated=was_impersonated,
        item_id=domain_instance.id,
        scope=scope,
        activity=activity,
        detail=Detail(
            changes=changes_between(scope, previous=before_update, current=after_update),
            name=detail_name,
            context=context,
        ),
    )


@dataclasses.dataclass(frozen=True)
class IdentityProviderConfigContext(ActivityContextBase):
    organization_id: str
    organization_name: str


@mutable_receiver(model_activity_signal, sender=IdentityProviderConfig)
def handle_identity_provider_config_change(
    sender, scope, before_update, after_update, activity, user, was_impersonated=False, **kwargs
):
    config_instance = after_update or before_update

    if not config_instance:
        return

    context = IdentityProviderConfigContext(
        organization_id=str(config_instance.organization_id),
        organization_name=config_instance.organization.name,
    )

    config_name = config_instance.name or str(config_instance.id)
    if activity == "created":
        detail_name = f"Identity provider config {config_name} added to {config_instance.organization.name}"
    elif activity == "deleted":
        detail_name = f"Identity provider config {config_name} removed from {config_instance.organization.name}"
    else:
        detail_name = f"Identity provider config {config_name} updated in {config_instance.organization.name}"

    log_activity(
        organization_id=config_instance.organization_id,
        team_id=None,
        user=user,
        was_impersonated=was_impersonated,
        item_id=config_instance.id,
        scope=scope,
        activity=activity,
        detail=Detail(
            changes=changes_between(scope, previous=before_update, current=after_update),
            name=detail_name,
            context=context,
        ),
    )


@dataclasses.dataclass(frozen=True)
class OAuthApplicationScopesContext(ActivityContextBase):
    client_id: str
    is_cimd_client: bool
    is_dcr_client: bool
    is_first_party: bool


@mutable_receiver(model_activity_signal, sender=OAuthApplication)
def handle_oauth_application_scopes_change(
    sender: type[OAuthApplication],
    scope: ActivityScope,
    before_update: OAuthApplication | None,
    after_update: OAuthApplication | None,
    activity: str,
    user: User | None,
    was_impersonated: bool = False,
    **kwargs,
) -> None:
    application = after_update or before_update
    if application is None:
        return

    if activity == "created":
        if not application.scopes:
            return
        changes = [Change(type=scope, action="created", field="scopes", after=list(application.scopes or []))]
    else:
        if before_update is None or after_update is None:
            return
        # Only the scope ceiling and the provisioning config (capabilities and rate-limit
        # overrides) are audited for OAuth apps; other fields changed in the same save are
        # deliberately left out of the entry. `scopes` is an ordered ArrayField but
        # semantically a set (a permission ceiling), so a pure reorder is not auditable.
        scopes_changed = set(before_update.scopes or []) != set(after_update.scopes or [])
        # Changes carry the display name, not the column name.
        provisioning_field = field_name_overrides.get("OAuthApplication", {}).get(
            "_provisioning_config", "_provisioning_config"
        )
        changes = [
            change
            for change in changes_between(scope, previous=before_update, current=after_update)
            if (change.field == "scopes" and scopes_changed) or change.field == provisioning_field
        ]
        if not changes:
            return

    organization_id = application.organization_id or (user.current_organization_id if user else None)
    if organization_id is None:
        # ActivityLog rows must carry an organization or team. Apps registered anonymously
        # (e.g. DCR) have neither until they are linked to an organization — and without an
        # organization there is nobody who could view the entry anyway.
        logger.warning(
            "oauth_application_scopes_change_not_logged",
            application_id=str(application.pk),
            activity=activity,
        )
        return

    log_activity(
        organization_id=organization_id,
        team_id=None,
        user=user,
        was_impersonated=was_impersonated,
        item_id=application.pk,
        scope=scope,
        activity=activity,
        detail=Detail(
            name=application.name,
            changes=changes,
            context=OAuthApplicationScopesContext(
                client_id=application.client_id,
                is_cimd_client=application.is_cimd_client,
                is_dcr_client=application.is_dcr_client,
                is_first_party=application.is_first_party,
            ),
        ),
    )


def _log_workload_trust_activity(
    scope: ActivityScope,
    before_update: WorkloadTrustPolicy | WorkloadTrustPolicyRequest | None,
    after_update: WorkloadTrustPolicy | WorkloadTrustPolicyRequest | None,
    activity: str,
    user: User | None,
    was_impersonated: bool,
) -> None:
    instance = after_update or before_update
    if instance is None:
        return
    changes = changes_between(scope, previous=before_update, current=after_update)
    if instance.provider == _custom_oidc_provider_key():
        # A custom issuer's URL, subject and claims can hold personal data or account identifiers, such as an email
        # address. Project members can read the activity log, while only organization admins can read the policy,
        # so the log keeps that these fields changed, and for conditions which claims, without their values.
        changes = [_masked_custom_policy_change(change) for change in changes]
    log_activity(
        organization_id=instance.team.organization_id,
        team_id=instance.team_id,
        user=user,
        was_impersonated=was_impersonated,
        item_id=instance.pk,
        scope=scope,
        activity=activity,
        detail=Detail(name=instance.name, changes=changes),
    )


def _masked_custom_policy_change(change: Change) -> Change:
    if change.field == "conditions":
        masked = mask_dict_values(change.before, change.after)
    elif change.field in ("issuer", "subject", "subject_name"):
        masked = mask_change_values(str(change.type), change.field, change.before, change.after)
    else:
        return change
    return dataclasses.replace(change, before=masked.before, after=masked.after)


def _custom_oidc_provider_key() -> str:
    # Deferred, because the providers module imports egress code that loads models while this module registers.
    from posthog.workload_identity.providers import WorkloadProviderKey  # noqa: PLC0415

    return WorkloadProviderKey.CUSTOM_OIDC


@mutable_receiver(model_activity_signal, sender=WorkloadTrustPolicy)
def handle_workload_trust_policy_change(
    sender: type[WorkloadTrustPolicy],
    scope: ActivityScope,
    before_update: WorkloadTrustPolicy | None,
    after_update: WorkloadTrustPolicy | None,
    activity: str,
    user: User | None,
    was_impersonated: bool = False,
    **kwargs,
) -> None:
    _log_workload_trust_activity(scope, before_update, after_update, activity, user, was_impersonated)


@mutable_receiver(model_activity_signal, sender=WorkloadTrustPolicyRequest)
def handle_workload_trust_policy_request_change(
    sender: type[WorkloadTrustPolicyRequest],
    scope: ActivityScope,
    before_update: WorkloadTrustPolicyRequest | None,
    after_update: WorkloadTrustPolicyRequest | None,
    activity: str,
    user: User | None,
    was_impersonated: bool = False,
    **kwargs,
) -> None:
    if activity == "updated":
        # A request is immutable apart from its resolution, so an update is an approval or a rejection.
        if before_update is None or after_update is None or before_update.status == after_update.status:
            return
        activity = after_update.status
    _log_workload_trust_activity(scope, before_update, after_update, activity, user, was_impersonated)


# --- Receivers relocated from posthog.api viewset modules ---------------------------------
# These used to live next to their viewsets and wired in as an import side effect of the
# eager API router. With the lazy router, AppConfig.ready() imports this module instead, so
# they connect in every process — importing a 400+ line DRF module at setup just for its
# receivers proved rot-prone (the module gains heavy imports, setup silently inherits them).


@dataclasses.dataclass(frozen=True)
class TagContext(ActivityContextBase):
    team_id: int
    name: str


@dataclasses.dataclass(frozen=True)
class TaggedItemContext(ActivityContextBase):
    tag_name: str
    tag_id: str
    team_id: int
    related_object_type: Optional[str] = None
    related_object_id: Optional[str] = None
    related_object_name: Optional[str] = None


@mutable_receiver(model_activity_signal, sender=Tag)
def handle_tag_change(sender, scope, before_update, after_update, activity, user, was_impersonated=False, **kwargs):
    context = TagContext(
        team_id=after_update.team_id,
        name=after_update.name,
    )

    log_activity(
        organization_id=after_update.team.organization_id if after_update.team else None,
        team_id=after_update.team_id,
        user=user,
        was_impersonated=was_impersonated,
        item_id=after_update.id,
        scope=scope,
        activity=activity,
        detail=Detail(
            changes=changes_between(scope, previous=before_update, current=after_update),
            name=after_update.name,
            context=context,
        ),
    )


@dataclasses.dataclass(frozen=True)
class RelatedObjectActivityLogger:
    """How to mirror a TaggedItem activity onto a related object's activity stream.

    `scope` is used as both the `log_activity(scope=...)` and `Change.type` value.
    `resolve_name` derives the display name for the activity row; the default
    just returns the precomputed `related_object_name`.
    """

    scope: str
    resolve_name: Callable[[TaggedItem, Optional[str]], Optional[str]] = lambda tagged_item, default_name: default_name


RELATED_OBJECT_ACTIVITY_LOGGERS: dict[str, RelatedObjectActivityLogger] = {
    "ticket": RelatedObjectActivityLogger(
        scope="Ticket",
        resolve_name=lambda tagged_item, default_name: (
            f"Ticket #{number}"
            if (number := getattr(tagged_item.content_object, "ticket_number", None)) is not None
            else default_name
        ),
    ),
    "account": RelatedObjectActivityLogger(scope="Account"),
    "endpoint": RelatedObjectActivityLogger(scope="Endpoint"),
    "hog_flow": RelatedObjectActivityLogger(scope="HogFlow"),
}


@mutable_receiver(model_activity_signal, sender=TaggedItem)
def handle_tagged_item_change(
    sender: type[TaggedItem],
    scope: ActivityScope,
    before_update: TaggedItem | None,
    after_update: TaggedItem | None,
    activity: str,
    user: User | None,
    was_impersonated: bool = False,
    log_entries: list[LogActivityEntry] | None = None,
    **kwargs: object,
) -> None:
    def record_activity(**entry: Unpack[LogActivityEntry]) -> None:
        if log_entries is not None:
            log_entries.append(entry)
        else:
            log_activity(**entry)

    # Use after_update for create/update, before_update for delete
    tagged_item = after_update or before_update

    if not tagged_item or not tagged_item.tag:
        return

    related_object = get_tagged_item_related_object_info(tagged_item)

    context = TaggedItemContext(
        tag_name=tagged_item.tag.name,
        tag_id=str(tagged_item.tag.id),
        team_id=tagged_item.tag.team_id,
        related_object_type=related_object.type,
        related_object_id=related_object.id,
        related_object_name=related_object.name,
    )

    team = tagged_item.tag.team
    organization_id = team.organization_id if team else None
    team_id = tagged_item.tag.team_id
    # Set by ActivityTriggerContext when the change comes from an automated source (e.g. a workflow)
    trigger = get_current_trigger()

    changes = changes_between(scope, previous=before_update, current=after_update)
    if (
        before_update is not None
        and after_update is not None
        and before_update.tag_id == after_update.tag_id
        and before_update.tag.name != after_update.tag.name
    ):
        changes.append(
            Change(
                type=scope, field="tag", action="changed", before=before_update.tag.name, after=after_update.tag.name
            )
        )

    record_activity(
        organization_id=organization_id,
        team_id=team_id,
        user=user,
        was_impersonated=was_impersonated,
        item_id=tagged_item.id,
        scope=scope,
        activity=activity,
        detail=Detail(
            changes=changes,
            name=tagged_item.tag.name,
            context=context,
            trigger=trigger,
        ),
    )

    # Mirror the tag change onto the related object's own activity stream
    # (e.g. so a tag added to a Ticket shows up on that ticket's timeline).
    related_logger = RELATED_OBJECT_ACTIVITY_LOGGERS.get(related_object.type or "")
    if related_logger and related_object.id and not is_owner_logging_tag_changes():
        tag_action: Literal["created", "deleted", "changed"] = (
            "created" if activity == "created" else "changed" if activity == "updated" else "deleted"
        )
        record_activity(
            organization_id=organization_id,
            team_id=team_id,
            user=user,
            was_impersonated=was_impersonated,
            item_id=related_object.id,
            scope=related_logger.scope,
            activity="updated",
            detail=Detail(
                name=related_logger.resolve_name(tagged_item, related_object.name),
                changes=[
                    Change(
                        type=related_logger.scope,
                        field="tag",
                        action=tag_action,
                        after=after_update.tag.name if after_update is not None else None,
                        before=before_update.tag.name if before_update is not None else None,
                    )
                ],
                trigger=trigger,
            ),
        )


@mutable_receiver(model_activity_signal, sender=Organization)
def handle_organization_change(
    sender, scope, before_update, after_update, activity, user, was_impersonated=False, **kwargs
):
    # The organization reads its own log, so a staff member who deactivates it for abuse stays unnamed there.
    deactivated_from_outside = (
        activity == "updated"
        and user is not None
        and before_update is not None
        and before_update.is_active is not False
        and after_update.is_active is False
        and not after_update.memberships.filter(user_id=user.id).exists()
    )
    log_activity(
        organization_id=after_update.id,
        team_id=None,
        user=user,
        was_impersonated=was_impersonated,
        item_id=after_update.id,
        scope=scope,
        activity=activity,
        detail=Detail(
            changes=changes_between(scope, previous=before_update, current=after_update),
            name=after_update.name,
        ),
        external_actor=deactivated_from_outside,
    )


@dataclasses.dataclass(frozen=True)
class OrganizationMembershipContext(ActivityContextBase):
    organization_id: str
    organization_name: str
    user_id: str
    user_email: str
    user_name: str
    user_type: str
    level: str


@dataclasses.dataclass(frozen=True)
class OrganizationInviteContext(ActivityContextBase):
    organization_id: str
    organization_name: str
    target_email: str
    inviter_user_id: str | None
    inviter_user_email: str | None
    inviter_user_name: str | None
    level: str


@mutable_receiver(model_activity_signal, sender=OrganizationMembership)
def handle_organization_membership_change(
    sender, scope, before_update, after_update, activity, user, was_impersonated=False, **kwargs
):
    # Use after_update for create/update, before_update for delete
    membership = after_update or before_update

    if not membership:
        return

    member_user = membership.user
    member_name = f"{member_user.first_name} {member_user.last_name}".strip()

    context = OrganizationMembershipContext(
        organization_id=str(membership.organization_id),
        organization_name=membership.organization.name,
        user_id=str(member_user.id),
        user_email=member_user.email,
        user_name=member_name,
        user_type=member_user.type,
        level=str(OrganizationMembership.Level(membership.level).label),
    )

    if activity == "created":
        detail_name = f"{member_name} ({member_user.email}) joined {membership.organization.name}"
    elif activity == "deleted":
        detail_name = f"{member_name} ({member_user.email}) left {membership.organization.name}"
    else:
        detail_name = f"{member_name} ({member_user.email}) membership updated in {membership.organization.name}"

    log_activity(
        organization_id=membership.organization_id,
        team_id=None,
        user=user,
        was_impersonated=was_impersonated,
        item_id=membership.id,
        scope=scope,
        activity=activity,
        detail=Detail(
            changes=changes_between(scope, previous=before_update, current=after_update),
            name=detail_name,
            context=context,
        ),
    )


@mutable_receiver(model_activity_signal, sender=OrganizationInvite)
def handle_organization_invite_change(
    sender, scope, before_update, after_update, activity, user, was_impersonated=False, **kwargs
):
    # Use after_update for create/update, before_update for delete
    invite = after_update or before_update

    if not invite:
        return

    inviter_user = invite.created_by
    inviter_name = f"{inviter_user.first_name} {inviter_user.last_name}".strip() if inviter_user else None

    context = OrganizationInviteContext(
        organization_id=str(invite.organization_id),
        organization_name=invite.organization.name,
        target_email=invite.target_email,
        inviter_user_id=str(inviter_user.id) if inviter_user else None,
        inviter_user_email=inviter_user.email if inviter_user else None,
        inviter_user_name=inviter_name,
        level=str(OrganizationMembership.Level(invite.level).label),
    )

    if activity == "created":
        if inviter_user:
            detail_name = f"User {inviter_name} ({inviter_user.email}) invited user {invite.target_email} into organization {invite.organization.name}"
        else:
            detail_name = f"User {invite.target_email} was invited to organization {invite.organization.name}"
    elif activity == "deleted":
        detail_name = f"Invite for {invite.target_email} to organization {invite.organization.name} was cancelled"
    else:
        detail_name = f"Invite for {invite.target_email} to organization {invite.organization.name} was updated"

    log_activity(
        organization_id=invite.organization_id,
        team_id=None,
        user=user,
        was_impersonated=was_impersonated,
        item_id=invite.id,
        scope=scope,
        activity=activity,
        detail=Detail(
            changes=changes_between(scope, previous=before_update, current=after_update),
            name=detail_name,
            context=context,
        ),
    )


@mutable_receiver(model_activity_signal, sender=PersonalAPIKey)
def handle_personal_api_key_change(
    sender, scope, before_update, after_update, activity, user, was_impersonated=False, **kwargs
):
    changes = changes_between(scope, previous=before_update, current=after_update)

    # Check if scope changed (scoped_teams or scoped_organizations)
    scope_fields = ["scoped_teams", "scoped_organizations"]
    scope_changed = any(change.field in scope_fields for change in changes if change.field)

    if scope_changed and activity == "updated":
        # Filter out scope fields from changes as we dont want to present them to the user
        filtered_changes = [
            change for change in changes if change.field not in ["scoped_teams", "scoped_organizations"]
        ]
        log_personal_api_key_scope_change(before_update, after_update, user, was_impersonated, filtered_changes)
    else:
        log_personal_api_key_activity(after_update, activity, user, was_impersonated, changes)


@receiver(pre_delete, sender=PersonalAPIKey)
def handle_personal_api_key_delete(sender, instance, **kwargs):
    from posthog.models.activity_logging.model_activity import get_current_user, get_was_impersonated

    log_personal_api_key_activity(instance, "deleted", get_current_user(), get_was_impersonated())


@mutable_receiver(model_activity_signal, sender=ProjectSecretAPIKey)
def handle_project_secret_api_key_change(
    sender, scope, before_update, after_update, activity, user, was_impersonated=False, **kwargs
):
    changes = changes_between(scope, previous=before_update, current=after_update)
    log_project_secret_api_key_activity(after_update, activity, user, was_impersonated, changes, previous=before_update)


@receiver(pre_delete, sender=ProjectSecretAPIKey)
def handle_project_secret_api_key_delete(sender, instance, **kwargs):
    log_project_secret_api_key_activity(instance, "deleted", get_current_user(), get_was_impersonated())


# --- Login session/device bookkeeping, relocated from posthog.api.authentication ---------
# user_logged_in fires wherever login happens; wiring this via the API module meant it only
# connected once the URLconf had been imported — an ordering that web happens to satisfy but
# nothing guarantees.

USER_AUTH_METHOD_MISMATCH = Counter(
    "user_auth_method_mismatches_sso_enforcement",
    "A user successfully authenticated with a different method than the one they're required to use",
    labelnames=["login_method", "sso_enforced_method", "user_uuid"],
)


@receiver(user_logged_in)
def post_login(sender, user, request: HttpRequest, **kwargs):
    """
    Runs after every user login (including tests)
    Sets SESSION_COOKIE_CREATED_AT_KEY in the session to the current time
    """

    if hasattr(request, "backend"):
        sso_enforcement = OrganizationDomain.objects.get_sso_enforcement_for_email_address(user.email)
        if sso_enforcement is not None and sso_enforcement != request.backend.name:
            USER_AUTH_METHOD_MISMATCH.labels(
                login_method=request.backend.name, sso_enforced_method=sso_enforcement, user_uuid=user.uuid
            ).inc()

    request.session[settings.SESSION_COOKIE_CREATED_AT_KEY] = time.time()

    # Every (re)auth refreshes the step-up window and drops any pending step-up requirement, so a
    # fresh password/2FA/SSO login satisfies TimeSensitiveActionPermission.
    request.session[settings.SESSION_LAST_REAUTH_AT_KEY] = time.time()
    request.session.pop(settings.SESSION_STEP_UP_REQUIRED_KEY, None)

    # Defensive risk-baseline reset: login() rotates the session key, so the new row's risk columns
    # are already NULL and this is normally a no-op. It guarantees a clean baseline after a high-tier
    # logout→re-login so the next request re-establishes from the real location instead of oscillating.
    # Only the security baseline is cleared (not last_activity, which is display-only).
    if request.session.session_key:
        Session.objects.filter(session_key=request.session.session_key).update(
            latitude=None, longitude=None, country_code=None, ua_signature=None, baseline_at=None
        )

    # Cache device info on signup to skip login notification for this device
    if user.last_login is None:
        # Deferred: importing posthog.geoip loads the MaxMind DB into memory at import time,
        # which lands on the django.setup() path via this app's ready() and blows the startup
        # import budget. Keep it at call time so only the signup path pays for it.
        from posthog.geoip import get_geoip_properties  # noqa: PLC0415

        short_user_agent = get_short_user_agent(request)
        ip_address = get_ip_address(request)
        country = get_geoip_properties(ip_address).get("$geoip_country_name", "Unknown")
        check_and_cache_login_device(user.id, country, short_user_agent)
