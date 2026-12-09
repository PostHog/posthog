from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from functools import cached_property
from typing import TYPE_CHECKING, Any, NoReturn, Optional, Self, TypedDict, cast

from django.conf import settings
from django.contrib.auth.models import AbstractUser, BaseUserManager
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.management.base import CommandError
from django.db import models, transaction
from django.db.models.functions import Lower
from django.db.models.signals import pre_save
from django.dispatch import receiver
from django.utils.translation import gettext_lazy as _

from rest_framework.exceptions import ValidationError

from posthog.cloud_utils import get_cached_instance_license, is_cloud, is_hobby
from posthog.constants import POSTHOG_INTERNAL_EMAIL_SUFFIX, AvailableFeature, UserType
from posthog.egress.limiter.policies import Priority
from posthog.exceptions_capture import capture_exception
from posthog.helpers.email_utils import (
    GMAIL_CANONICAL_LOCAL_EXPRESSION,
    STRIPPED_EMAIL_EXPRESSION,
    EmailLookupHandler,
    EmailNormalizer,
)
from posthog.migration_helpers import deprecate_field
from posthog.models.activity_logging.model_activity import ModelActivityMixin
from posthog.models.organization_notification_lock import GovernedSetting, effective_notification_settings
from posthog.settings import INSTANCE_TAG, SITE_URL
from posthog.utils import get_instance_realm

from products.authorization.backend.facade.contracts import Resource, Subject
from products.authorization.backend.facade.enums import Action

from .organization import Organization, OrganizationMembership
from .team import Team
from .utils import UUIDTClassicModel, generate_random_token, sane_repr

if TYPE_CHECKING:
    from django.db.models.fields.related_descriptors import RelatedManager

    from social_django.models import UserSocialAuth


# Adding a notification here usually means touching three other places:
# `posthog/models/organization_notification_lock.py` decides whether an organization may set it
# for a member, `frontend/src/scenes/settings/shared/notificationSettingDescriptors.ts` labels it
# for the admin surface, and `frontend/src/scenes/settings/user/UpdateEmailPreferences.tsx` gives
# the member their own control.
class Notifications(TypedDict, total=False):
    plugin_disabled: bool
    error_tracking_issue_assigned: bool
    error_tracking_weekly_digest: bool
    error_tracking_weekly_digest_project_enabled: dict[
        str, Any
    ]  # Maps team_id (str) to enabled status (True = included). None/missing = not configured (auto-select on first digest).
    discussions_mentioned: bool
    task_comments_slack_dm: bool  # Slack DM for task comment mentions, replies, and owned items
    mobile_push_enabled: bool
    mobile_push_tasks_enabled: bool
    mobile_push_reports_enabled: bool
    mobile_push_report_updates_enabled: bool
    mobile_push_chat_enabled: bool
    mobile_push_loops_enabled: bool
    mobile_push_chat_attention_enabled: bool
    mobile_push_chat_mentions_enabled: bool
    mobile_push_chat_replies_enabled: bool
    mobile_push_chat_completions_enabled: bool
    mobile_push_chat_pr_outcomes_enabled: bool
    mobile_push_report_attention_enabled: bool
    mobile_push_report_completions_enabled: bool
    mobile_push_report_pr_ready_enabled: bool
    mobile_push_report_pr_outcomes_enabled: bool
    mobile_push_snooze_enabled: bool
    project_weekly_digest_disabled: dict[str, Any]  # Maps project ID to disabled status, str is the team_id as a string
    all_weekly_digest_disabled: bool
    data_pipeline_error_threshold: (
        float  # Failure rate threshold (0.0 to 1.0) - only notify if failure rate exceeds this
    )
    project_api_key_exposed: bool
    ai_evaluation_disabled: bool  # One email each time an AI observability evaluation is auto-disabled
    workflow_suggestions: bool  # Email when PostHog suggests a change to a workflow the user opted in or created
    materialized_view_sync_failed: bool
    materialized_view_sync_failed_daily: bool  # One digest a day summarizing failing views
    materialized_view_sync_failed_immediate: bool  # One email each time a view starts failing
    web_analytics_weekly_digest: bool
    web_analytics_weekly_digest_project_enabled: dict[str, bool]
    data_catalog_weekly_digest: bool
    approval_requested: bool  # Email to each approver when a change request needs their sign-off
    approval_resolved: bool  # Email to the requester when their change request is decided, expires, or is applied
    organization_member_join_email_disabled: dict[
        str, bool
    ]  # Maps organization ID (str) to disabled status (True = do not email when a new member joins)
    realtime_notifications_disabled: dict[
        str, dict[str, bool]
    ]  # Maps notification_type (str) to {team_id (str) -> disabled (True = muted)}. Absence = enabled (opt-out default).
    pipeline_notifications_disabled: dict[
        str, bool
    ]  # Maps pipeline ID (e.g. "hog_function:<uuid>", "plugin_config:<id>", "batch_export:<uuid>") to disabled status (True = do not email for this pipeline)
    messaging_failures_disabled: dict[
        str, bool
    ]  # Maps team_id (str) to disabled status (True = no messaging failure emails for that project). Absent = on.


NOTIFICATION_DEFAULTS: Notifications = {
    "plugin_disabled": True,  # Catch all for any Pipeline destination issue (plugins, hog functions, batch exports)
    "error_tracking_issue_assigned": True,  # Error tracking issue assignment
    "error_tracking_weekly_digest": True,  # Error tracking weekly digest enabled by default
    "discussions_mentioned": True,  # Mentions in comments enabled by default
    "task_comments_slack_dm": True,
    "mobile_push_enabled": True,
    "mobile_push_tasks_enabled": True,
    "mobile_push_reports_enabled": True,
    "mobile_push_report_updates_enabled": True,
    "mobile_push_chat_enabled": True,
    "mobile_push_loops_enabled": True,
    "mobile_push_chat_attention_enabled": True,
    "mobile_push_chat_mentions_enabled": True,
    "mobile_push_chat_replies_enabled": True,
    "mobile_push_chat_completions_enabled": True,
    "mobile_push_chat_pr_outcomes_enabled": True,
    "mobile_push_report_attention_enabled": True,
    "mobile_push_report_completions_enabled": True,
    "mobile_push_report_pr_ready_enabled": True,
    "mobile_push_report_pr_outcomes_enabled": True,
    "mobile_push_snooze_enabled": True,
    "project_weekly_digest_disabled": {},  # Empty dict by default - no projects disabled
    "all_weekly_digest_disabled": False,  # Weekly digests enabled by default
    "data_pipeline_error_threshold": 0.01,  # Default: notify when failure rate exceeds 1%
    "project_api_key_exposed": True,  # Private project API key (secure API key) exposure alerts enabled by default
    "ai_evaluation_disabled": True,  # Auto-disabled evaluation emails enabled by default
    "workflow_suggestions": True,
    "materialized_view_sync_failed": False,  # Materialized view failure disabled by default
    "materialized_view_sync_failed_daily": True,  # Digest is the default delivery once failures are turned on
    "materialized_view_sync_failed_immediate": False,
    "web_analytics_weekly_digest": True,  # Web analytics weekly digest enabled by default
    "data_catalog_weekly_digest": True,  # Data catalog pending-review digest enabled by default
    "approval_requested": True,
    "approval_resolved": True,
    "organization_member_join_email_disabled": {},  # No per-org opt-out until user configures
    "realtime_notifications_disabled": {},  # No opt-outs by default
    "pipeline_notifications_disabled": {},  # No per-pipeline opt-out until user configures
}

# We don't need the following attributes in most cases, so we defer them by default
DEFERED_ATTRS = ["requested_password_reset_at"]

ROLE_CHOICES = (
    ("engineering", "Engineering"),
    ("data", "Data"),
    ("product", "Product Management"),
    ("founder", "Founder"),
    ("leadership", "Leadership"),
    ("marketing", "Marketing"),
    ("sales", "Sales / Success"),
    ("student", "Student"),
    ("other", "Other"),
)

STAFF_EMAIL_REQUIRED_MESSAGE = "Only users with a posthog.com email address can be staff."
STAFF_REQUIREMENTS_MESSAGE = (
    "Only active accounts with a verified posthog.com email that belong to PostHog's own organization can be staff."
)


def email_allows_staff(email: str) -> bool:
    # A self-hosted install makes its first user staff whatever the email domain, so the rule skips it.
    return is_hobby() or email.lower().endswith(POSTHOG_INTERNAL_EMAIL_SUFFIX)


_join_current_organization: ContextVar[bool] = ContextVar("user_join_current_organization", default=False)


class UserManager(BaseUserManager):
    """Define a model manager for User model with no username field."""

    def get_queryset(self):
        queryset = super().get_queryset().defer(*DEFERED_ATTRS)
        if _join_current_organization.get():
            queryset = queryset.select_related("current_organization")
        return queryset

    def humans(self) -> "models.QuerySet[Any]":
        return self.get_queryset().filter(type=UserType.HUMAN)

    @contextmanager
    def joining_current_organization(self) -> Iterator[None]:
        # Authentication backends load the user through this manager, and we cannot pass them a queryset.
        token = _join_current_organization.set(True)
        try:
            yield
        finally:
            _join_current_organization.reset(token)

    use_in_migrations = True

    def get_by_natural_key(self, username: str | None) -> "User":  # type: ignore[override]
        # Case-insensitive lookup, ModelBackend.authenticate calls this method,
        # is_active filtering happens later in ModelBackend.user_can_authenticate, so we don't filter on it here.
        user = EmailLookupHandler.get_user_by_email(username, is_active=None) if username else None
        if user is None:
            raise User.DoesNotExist("User with that email does not exist.")
        return user

    def create_user(self, email: str, password: Optional[str], first_name: str, **extra_fields) -> "User":
        """Create and save a User with the given email and password."""
        if email is None:
            raise ValueError("Email must be provided!")
        email = EmailNormalizer.normalize(email)
        extra_fields.setdefault("distinct_id", generate_random_token())
        user = cast("User", self.model(email=email, first_name=first_name, **extra_fields))
        if password is not None:
            # nosemgrep: python.django.security.audit.unvalidated-password.unvalidated-password (validation happens at serializer/view layer before reaching this method)
            user.set_password(password)
        user.save()
        return user

    def create_superuser(self, *args: Any, **kwargs: Any) -> NoReturn:
        # PostHog has no superuser concept — the `is_superuser` field was removed in 2020 (PR #2026)
        # and `User.is_superuser` is now a read-only alias for `is_staff`. Django's `createsuperuser`
        # command calls this method, so we shadow it here to fail with guidance instead of a confusing
        # `AttributeError`. (We can't override the command itself: `django.contrib.auth` is listed
        # before `posthog` in INSTALLED_APPS, so its `createsuperuser` always wins resolution.)
        raise CommandError(
            "PostHog doesn't support `createsuperuser`. There's no superuser concept here — "
            "`is_superuser` is a read-only alias for `is_staff`.\n\n"
            "To set up a local admin instead:\n\n"
            "  • Demo environment:  python manage.py generate_demo_data\n"
            "  • Existing account:  sign up in the web app, then grant staff access:\n"
            '      python manage.py shell -c "from posthog.models import User; '
            "u = User.objects.get(email='you@posthog.com'); u.is_staff = True; u.save()\""
        )

    def bootstrap(
        self,
        organization_name: str,
        email: str,
        password: Optional[str],
        first_name: str = "",
        organization_fields: Optional[dict[str, Any]] = None,
        team_fields: Optional[dict[str, Any]] = None,
        create_team: Optional[Callable[["Organization", "User"], "Team"]] = None,
        is_staff: bool = False,
        **user_fields,
    ) -> tuple["Organization", "Team", "User"]:
        """Instead of doing the legwork of creating a user from scratch, delegate the details with bootstrap."""
        with transaction.atomic():
            organization_fields = organization_fields or {}
            organization_fields.setdefault("name", organization_name)
            organization = Organization.objects.create(**organization_fields)
            user = self.create_user(
                email=email,
                password=password,
                first_name=first_name,
                is_staff=is_staff,
                **user_fields,
            )
            if create_team:
                team = create_team(organization, user)
            else:
                team = Team.objects.create_with_data(
                    initiating_user=user, organization=organization, **(team_fields or {})
                )
            user.join(organization=organization, level=OrganizationMembership.Level.OWNER)
            return organization, team, user

    def create_and_join(
        self,
        organization: Organization,
        email: str,
        password: Optional[str],
        first_name: str = "",
        level: OrganizationMembership.Level = OrganizationMembership.Level.MEMBER,
        **extra_fields,
    ) -> "User":
        with transaction.atomic():
            user = self.create_user(email=email, password=password, first_name=first_name, **extra_fields)
            user.join(organization=organization, level=level)
            return user


def events_column_config_default() -> dict[str, Any]:
    return {"active": "DEFAULT"}


class ThemeMode(models.TextChoices):
    LIGHT = "light", "Light"
    DARK = "dark", "Dark"
    SYSTEM = "system", "System"


class ShortcutPosition(models.TextChoices):
    ABOVE = "above", "Above"
    BELOW = "below", "Below"
    HIDDEN = "hidden", "Hidden"


class OnboardingSkippedReason(models.TextChoices):
    DELEGATED = "delegated", "Delegated to teammate"
    LATER = "later", "Skipped for later"
    OTHER = "other", "Other"
    PROVISIONED = "provisioned", "Account provisioned by a partner"
    CONNECTOR = "connector", "Signed up through an OAuth connector"
    DEVICE_LOGIN = "device_login", "Signed up through an OAuth device login"


class User(AbstractUser, UUIDTClassicModel, ModelActivityMixin):  # type: ignore[django-manager-missing]
    USERNAME_FIELD = "email"
    REQUIRED_FIELDS = []

    DISABLED = "disabled"
    TOOLBAR = "toolbar"
    TOOLBAR_CHOICES = [(DISABLED, DISABLED), (TOOLBAR, TOOLBAR)]

    current_organization = models.ForeignKey(
        "posthog.Organization",
        models.SET_NULL,
        null=True,
        related_name="users_currently+",
    )
    current_team = models.ForeignKey("posthog.Team", models.SET_NULL, null=True, related_name="teams_currently+")
    # `db_default` keeps raw INSERTs from the Node and Rust services valid, because they do not list this column.
    type = models.CharField(
        max_length=32, choices=UserType.choices, default=UserType.HUMAN.value, db_default=UserType.HUMAN.value
    )
    email = models.EmailField(_("email address"), unique=True)
    pending_email = models.EmailField(_("pending email address awaiting verification"), null=True, blank=True)
    distinct_id = models.CharField(max_length=200, null=True, blank=True, unique=True)
    is_email_verified = models.BooleanField(null=True, blank=True)
    credentials_reviewed_at = models.DateTimeField(null=True, blank=True)
    requested_password_reset_at = models.DateTimeField(null=True, blank=True)
    requested_2fa_reset_at = models.DateTimeField(null=True, blank=True)
    has_seen_product_intro_for = models.JSONField(null=True, blank=True)
    strapi_id = models.PositiveSmallIntegerField(null=True, blank=True)
    is_active = models.BooleanField(
        _("active"),
        default=True,
        help_text=_("Unselect this to temporarily disable an account."),
    )
    role_at_organization = models.CharField(max_length=64, choices=ROLE_CHOICES, null=True, blank=True)
    # Preferences / configuration options

    theme_mode = models.CharField(max_length=20, null=True, blank=True, choices=ThemeMode)
    # These override the notification settings
    partial_notification_settings = models.JSONField(null=True, blank=True)
    anonymize_data = models.BooleanField(default=False, null=True, blank=True)
    allow_impersonation = models.BooleanField(default=True, null=True, blank=True)
    toolbar_mode = models.CharField(max_length=200, null=True, blank=True, choices=TOOLBAR_CHOICES, default=TOOLBAR)
    hedgehog_config = models.JSONField(null=True, blank=True)
    allow_sidebar_suggestions = models.BooleanField(default=True, null=True, blank=True)
    shortcut_position = models.CharField(
        max_length=20, null=True, blank=True, choices=ShortcutPosition, default=ShortcutPosition.ABOVE
    )
    passkeys_enabled_for_2fa = models.BooleanField(
        default=False,
        null=True,
        blank=True,
        help_text="Whether passkeys are enabled for 2FA authentication. Users can disable this to use only TOTP for 2FA while keeping passkeys for login.",
    )
    hide_mcp_hints = models.BooleanField(
        default=False,
        db_default=False,
        null=False,
        blank=False,
        help_text="When true, the user has opted out of in-app hints promoting the PostHog MCP integration after taking actions.",
    )
    ui_configuration = models.JSONField(
        null=True,
        blank=True,
        help_text="Per-user UI customization, such as SQL editor settings, shaped like the "
        "UserUIConfiguration schema. NULL means the user has no customization.",
    )

    # Onboarding exit tracking. Set when the user explicitly leaves the onboarding flow (skip or delegate).
    ONBOARDING_SKIPPED_REASONS = OnboardingSkippedReason.choices
    onboarding_skipped_at = models.DateTimeField(null=True, blank=True)
    onboarding_skipped_reason = models.CharField(
        max_length=32, null=True, blank=True, choices=ONBOARDING_SKIPPED_REASONS
    )
    # Scopes the skip to a specific organization so a user who skips onboarding in Org A
    # still sees onboarding when they switch to Org B. Read by `isOnboardingRedirectSuppressed`
    # on the frontend, which only suppresses the redirect when this matches the current org.
    onboarding_skipped_organization_id = models.UUIDField(null=True, blank=True)
    # Index is created out-of-band via `CREATE INDEX CONCURRENTLY` in a follow-up migration —
    # see 1138_onboarding_delegated_to_invite_index. `db_index=False` keeps Django's base AddField
    # from emitting a blocking CREATE INDEX on posthog_user during deploy.
    onboarding_delegated_to_invite = models.ForeignKey(
        "posthog.OrganizationInvite",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="delegating_users",
        db_index=False,
    )
    # Denormalized org id: filled when the delegation invite is created so that `/api/users/@me/`
    # doesn't need an extra DB query per page load just to surface which org the delegation is scoped to.
    # Not a ForeignKey to avoid extra ALTER TABLE lock overhead on posthog_user. Dangling rows on
    # Organization deletion are tolerated — frontend compares this against current org.id and
    # treats a no-match the same as "no delegation"; consistency is restored the next time the
    # delegation state transitions (accept/cancel/expire).
    onboarding_delegated_to_organization_id = models.UUIDField(null=True, blank=True)
    onboarding_delegation_accepted_at = models.DateTimeField(null=True, blank=True)

    # DEPRECATED
    events_column_config = models.JSONField(default=events_column_config_default)
    # DEPRECATED - Most emails are done via 3rd parties and we use their opt/in out tooling
    email_opt_in = models.BooleanField(default=False, null=True, blank=True)
    # DEPRECATED - Replaced by toolbar OAuth flow. Kept for schema compatibility only;
    # we never drop columns to avoid failures during rolling deploys.
    temporary_token = deprecate_field(models.CharField(max_length=200, null=True, blank=True, unique=True))

    class Meta:
        verbose_name = _("user")
        verbose_name_plural = _("users")
        indexes = [
            models.Index(STRIPPED_EMAIL_EXPRESSION, name="user_stripped_alias_idx"),
            models.Index(GMAIL_CANONICAL_LOCAL_EXPRESSION, name="user_gmail_canonical_idx"),
            # Serves the `LOWER(email)` fold `EmailLookupHandler.get_user_by_email` resolves on.
            models.Index(Lower("email"), name="posthog_user_lower_email_idx"),
        ]

    # Remove unused attributes from `AbstractUser`
    username = cast(Any, None)

    objects: UserManager = UserManager()  # type: ignore[assignment,misc]

    # Reverse relation from social_django.UserSocialAuth.user (related_name="social_auth"); not a DB column.
    if TYPE_CHECKING:
        social_auth: RelatedManager[UserSocialAuth]

    # Snapshot of is_active at load time, used by signal handlers to detect changes.
    # Set in from_db(); not a model field.
    _original_is_active: bool
    _original_is_staff: bool

    @classmethod
    def from_db(cls, db: str | None, field_names: Collection[str], values: Collection[Any], **kwargs: Any) -> Self:
        instance = super().from_db(db, field_names, values, **kwargs)
        instance._original_is_active = instance.is_active
        if "is_staff" in field_names:
            instance._original_is_staff = instance.is_staff
        return instance

    def may_hold_staff(self) -> bool:
        if not settings.STAFF_REQUIREMENTS_ENFORCED:
            return True
        if not (email_allows_staff(self.email) and self.is_active and self.is_email_verified is True):
            return False
        try:
            return OrganizationMembership.objects.filter(
                user=self, organization_id__in=settings.POSTHOG_INTERNAL_ORG_IDS
            ).exists()
        except DjangoValidationError:
            # An entry of the setting is not a UUID, so no membership can be confirmed.
            return False

    def apply_staff_requirements(self) -> None:
        """Withhold staff rights from this instance when the account does not meet the staff requirements."""
        if self.is_staff and not self.may_hold_staff():
            self.withhold_staff_rights()

    # The stored `is_staff` of an instance whose staff rights are withheld, or None when nothing is withheld.
    _withheld_is_staff: bool | None = None

    def withhold_staff_rights(self) -> None:
        """Make this instance act as non-staff without changing the stored value."""
        if self._withheld_is_staff is None:
            self._withheld_is_staff = self.is_staff
        self.is_staff = False

    @property
    def staff_rights_withheld(self) -> bool:
        """Whether this instance holds back staff rights that the stored user has."""
        return bool(self._withheld_is_staff)

    def save(self, *args: Any, **kwargs: Any) -> None:
        # Reading a deferred `is_staff` loads it without the snapshot that `grants_staff` compares against.
        is_staff_deferred = "is_staff" in self.get_deferred_fields()
        stored_is_staff = self.is_staff if self._withheld_is_staff is None else self._withheld_is_staff
        if stored_is_staff and not email_allows_staff(self.email):
            raise ValidationError({"is_staff": STAFF_EMAIL_REQUIRED_MESSAGE})
        if (
            settings.STAFF_REQUIREMENTS_ENFORCED
            and not is_staff_deferred
            and self.grants_staff(stored_is_staff)
            and not getattr(self, "_original_is_active", True)
        ):
            # The account was inactive when loaded, so this save would reactivate it and make it staff at once.
            raise ValidationError({"is_staff": STAFF_REQUIREMENTS_MESSAGE})
        if self._withheld_is_staff is not None and not self._state.adding:
            # Leave the stored value out of the write, so a save neither drops the person's staff rights nor
            # restores rights that another writer revoked after this instance was loaded.
            update_fields = self._update_fields_without_staff(kwargs.get("update_fields"))
            super().save(*args, **{**kwargs, "update_fields": update_fields})
            return
        is_staff = self.is_staff
        self.is_staff = stored_is_staff
        try:
            super().save(*args, **kwargs)
        finally:
            self.is_staff = is_staff
        if kwargs.get("update_fields") is None or "is_staff" in kwargs["update_fields"]:
            self._original_is_staff = stored_is_staff

    def _update_fields_without_staff(self, update_fields: Collection[str] | None) -> frozenset[str]:
        if update_fields is None:
            update_fields = {
                field.attname for field in self._meta.concrete_fields if not field.primary_key and not field.generated
            } - self.get_deferred_fields()
        return frozenset(update_fields) - {"is_staff"}

    def refresh_from_db(
        self, using: str | None = None, fields: Iterable[str] | None = None, from_queryset: Any = None
    ) -> None:
        withheld = self._withheld_is_staff is not None
        field_names = None if fields is None else list(fields)
        super().refresh_from_db(using=using, fields=field_names, from_queryset=from_queryset)
        if field_names is not None and "is_staff" not in field_names:
            return
        self._original_is_staff = self.is_staff
        if withheld:
            self._withheld_is_staff = None
            self.withhold_staff_rights()

    def grants_staff(self, is_staff: bool) -> bool:
        """Whether storing `is_staff` makes staff an account that was not staff when loaded."""
        return is_staff and not getattr(self, "_original_is_staff", False)

    @property
    def is_human(self) -> bool:
        return self.type == UserType.HUMAN

    @property
    def is_service_account(self) -> bool:
        return self.type == UserType.SERVICE_ACCOUNT

    @property
    def is_superuser(self) -> bool:  # type: ignore[override]
        return self.is_staff

    @cached_property
    def teams(self) -> models.QuerySet[Team]:
        """
        All teams the user has access to on any organization, taking into account project based permissioning
        """
        from posthog.constants import AvailableFeature  # noqa: PLC0415
        from posthog.user_permissions import UserPermissions  # noqa: PLC0415 - circular, user_permissions imports User

        user_perms = UserPermissions(self)
        # Fast path: when every organization this user belongs to lacks access control, no project
        # restriction can apply beyond organization membership. Return a lazy queryset so callers
        # such as `.filter(id=X).exists()` answer in Postgres without materializing a candidate list.
        orgs = user_perms.organizations
        if orgs and not any(org.is_feature_available(AvailableFeature.ACCESS_CONTROL) for org in orgs.values()):
            return Team.objects.filter(organization_id__in=orgs.keys()).order_by("id")

        return Team.objects.filter(pk__in=user_perms.team_ids_visible_for_user).order_by("id")

    @cached_property
    def organization(self) -> Optional[Organization]:
        if self.current_organization is None:
            if self.current_team is not None:
                self.current_organization_id = self.current_team.organization_id
            self.current_organization = self.organizations.first()
            if self.current_organization is not None:
                self.save(update_fields=["current_organization"])
        return self.current_organization

    @cached_property
    def team(self) -> Optional[Team]:
        if self.current_team is None and self.organization is not None:
            self.current_team = self.teams.filter(organization=self.current_organization).first()
            if self.current_team:
                self.save(update_fields=["current_team"])
        return self.current_team

    def _get_github_login_from_user_integration(self) -> str | None:
        from posthog.models.user_integration import UserGitHubIntegration

        prefetched_user_integrations = getattr(self, "_prefetched_github_user_integrations", None)
        if prefetched_user_integrations is not None:
            user_integrations = prefetched_user_integrations
        else:
            user_integrations = self.integrations.filter(kind="github")[:1]

        for user_integration in user_integrations:
            login = UserGitHubIntegration(
                user_integration, source="user_github_login", priority=Priority.NORMAL
            ).github_login
            if login:
                return login

        return None

    def _get_github_login_from_social_auth(self) -> str | None:
        for sa in self.social_auth.all():
            if sa.provider != "github":
                continue
            login_val = getattr(sa, "_prefetched_github_login", None)
            if login_val:
                return str(login_val)
            if isinstance(sa.extra_data, dict):
                login = sa.extra_data.get("login")
                if login:
                    return str(login)

        return None

    def _get_github_login_from_team_integration(self) -> str | None:
        # The SDK imports the Integration model, which imports this module.
        from posthog.integrations import CrossTeamFilter, IntegrationManager  # noqa: PLC0415

        prefetched_integrations = getattr(self, "_prefetched_github_integrations", None)
        team_github_integrations = (
            prefetched_integrations
            if prefetched_integrations is not None
            else IntegrationManager.github.any.list_across_teams(
                CrossTeamFilter(created_by_ids=(self.id,), has_config_key="connecting_user_github_login")
            )
        )
        for integration in team_github_integrations:
            if isinstance(integration.config, Mapping):
                login = integration.config.get("connecting_user_github_login")
                if login:
                    return str(login)

        return None

    def get_github_login(self, *, include_team_fallback: bool = True) -> str | None:
        """Resolve this user's GitHub login.

        Precedence:
        1. `UserIntegration` (kind=github) — user's own GitHub integration
        2. `UserSocialAuth` (provider=github) — OAuth login linkage when no GitHub user integration exists
        3. Team-level `Integration` (kind=github) `connecting_user_github_login` — identity stored on the
           team's GitHub integration (e.g. captured at install). Still a supported integration path,
           lowest precedence as an identity fallback when (1)/(2) do not yield a GitHub username.

        Set `include_team_fallback=False` when a member's personal GitHub identity is required.
        """
        login = self._get_github_login_from_user_integration() or self._get_github_login_from_social_auth()
        if login or not include_team_fallback:
            return login
        return self._get_github_login_from_team_integration()

    def join(
        self,
        *,
        organization: Organization,
        level: OrganizationMembership.Level = OrganizationMembership.Level.MEMBER,
    ) -> OrganizationMembership:
        with transaction.atomic():
            membership = OrganizationMembership.objects.create(user=self, organization=organization, level=level)

            self.current_organization = organization
            if not organization.is_feature_available(AvailableFeature.ACCESS_CONTROL):
                # If project access control is NOT applicable, simply prefer open projects just in case
                self.current_team = organization.teams.order_by("id").first()
            else:
                from products.access_control.backend.facade.user_access_control import UserAccessControl

                uac = UserAccessControl(user=self, organization_id=str(organization.id))
                self.current_team = (
                    uac.filter_queryset_by_access_level(organization.teams.all(), include_all_if_admin=True)
                    .order_by("id")
                    .first()
                )
            self.save()

        # Auto-assign default role if configured
        if organization.default_role_id:
            try:
                from products.access_control.backend.models.role import RoleMembership

                role = organization.roles.get(id=organization.default_role_id)
                RoleMembership.objects.create(role=role, user=self, organization_member=membership)
            except Exception as e:
                capture_exception(
                    e,
                    {
                        "organization_id": organization.id,
                        "role_id": organization.default_role_id,
                        "context": "default_role_assignment",
                        "tag": "platform-features",
                    },
                )

        # After role assignment, so role-granted project access is included. Covers joins
        # that don't go through an invite (e.g. domain/SSO auto-join).
        from posthog.models.file_system.starred_products import (  # noqa: PLC0415 - avoids a circular import
            star_default_products_for_accessible_teams,
        )

        star_default_products_for_accessible_teams(self, organization)

        return membership

    @property
    def notification_settings(self) -> Notifications:
        saved = self.partial_notification_settings or {}
        return {
            **NOTIFICATION_DEFAULTS,
            "mobile_push_chat_enabled": saved.get("mobile_push_tasks_enabled", True),
            "mobile_push_loops_enabled": saved.get("mobile_push_tasks_enabled", True),
            **saved,
        }

    def should_send_organization_member_join_email(
        self, organization_id: str, locks: dict[GovernedSetting, bool] | None = None
    ) -> bool:
        """Whether to email this user when someone joins the given organization (default: True).

        Pass `locks` when resolving many users, so a fan-out does not run one query per member.
        """
        settings = effective_notification_settings(self, locks=locks)
        disabled = settings.get("organization_member_join_email_disabled") or {}
        return not bool(disabled.get(str(organization_id), False))

    def leave(self, *, organization: Organization) -> None:
        # The facade imports `posthog.models`, which imports this module.
        from products.authorization.backend.facade import api as authorization  # noqa: PLC0415

        membership: OrganizationMembership = OrganizationMembership.objects.get(user=self, organization=organization)
        if authorization.check(
            resource=Resource.organization(organization.id),
            action=Action.MANAGE_OWNERS,
            subject=Subject(user_id=self.pk),
        ):
            raise ValidationError("Cannot leave the organization as its owner!")
        with transaction.atomic():
            membership.delete()
            if self.current_organization == organization:
                self.current_organization = self.organizations.first()
                self.current_team = (
                    None if self.current_organization is None else self.current_organization.teams.first()
                )
                self.team = self.current_team  # Update cached property
                self.save()

    def update_billing_organization_users(self, organization: Organization) -> None:
        from ee.billing.billing_manager import BillingManager  # avoid circular import

        if is_cloud() and get_cached_instance_license() is not None:
            BillingManager(get_cached_instance_license(), self).update_billing_organization_users(organization)

    def get_analytics_metadata(self):
        team_member_count_all: int = (
            OrganizationMembership.objects.filter(organization__in=self.organizations.all())
            .values("user_id")
            .distinct()
            .count()
        )

        current_organization_membership = None
        if self.organization:
            current_organization_membership = self.organization.memberships.filter(user=self).first()

        project_setup_complete = False
        if self.team and self.team.completed_snippet_onboarding and self.team.ingested_event:
            project_setup_complete = True

        return {
            "realm": get_instance_realm(),
            "anonymize_data": self.anonymize_data,
            "email": self.email if not self.anonymize_data else None,
            "is_signed_up": True,
            "organization_count": self.organization_memberships.count(),
            "project_count": self.teams.count(),
            "team_member_count_all": team_member_count_all,
            "completed_onboarding_once": self.teams.filter(
                completed_snippet_onboarding=True, ingested_event=True
            ).exists(),  # has completed the onboarding at least for one project
            # properties dependent on current project / org below
            "organization_id": str(self.organization.id) if self.organization else None,
            "current_organization_membership_level": (
                current_organization_membership.level if current_organization_membership else None
            ),
            "current_organization_membership_level_name": (
                current_organization_membership.get_level_display() if current_organization_membership else None
            ),
            "project_id": str(self.team.uuid) if self.team else None,
            "project_setup_complete": project_setup_complete,
            "joined_at": self.date_joined,
            "has_password_set": self.has_usable_password(),
            "has_social_auth": self.social_auth.exists(),
            "social_providers": list(self.social_auth.values_list("provider", flat=True)),
            "instance_url": SITE_URL,
            "instance_tag": INSTANCE_TAG,
            "is_email_verified": self.is_email_verified,
            "has_seen_product_intro_for": self.has_seen_product_intro_for,
            "strapi_id": self.strapi_id,
        }

    __repr__ = sane_repr("email", "first_name", "distinct_id")


@receiver(pre_save, sender=User)
def _revoke_sessions_on_user_deactivation(sender: type[User], instance: User, **kwargs: object) -> None:
    """Revoke all of a user's login sessions when they are deactivated (is_active True→False).

    A pre_save signal catches every deactivation path (Django admin, SCIM, ORM). The is_active
    short-circuit keeps the extra query off the hot path — it only runs when saving an
    already-inactive instance, never for active users.
    """
    if instance._state.adding or instance.is_active:
        return
    was_active = sender.objects.filter(pk=instance.pk).values_list("is_active", flat=True).first()
    if was_active:
        from posthog.session.activity import revoke_other_sessions  # noqa: PLC0415 — avoids a circular import

        revoke_other_sessions(instance, keep_session_key=None)
