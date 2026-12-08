from typing import Any

from django.contrib import admin
from django.contrib.auth.admin import UserAdmin as DjangoUserAdmin
from django.contrib.auth.forms import UserChangeForm as DjangoUserChangeForm
from django.contrib.auth.hashers import UNUSABLE_PASSWORD_PREFIX
from django.core.exceptions import ValidationError
from django.http import HttpRequest, HttpResponse, HttpResponseRedirect
from django.urls import reverse
from django.utils.html import format_html
from django.utils.http import urlencode
from django.utils.safestring import mark_safe
from django.utils.translation import gettext_lazy as _

from django_otp.plugins.otp_totp.models import TOTPDevice

from posthog.admin.console.moved import MovedToConsole
from posthog.admin.console.records import SUPPORT_TICKET_PARAM
from posthog.admin.inlines.organization_member_inline import OrganizationMemberForUserInline
from posthog.admin.inlines.personal_api_key_inline import PersonalAPIKeyInline
from posthog.admin.inlines.scim_provisioned_user_inline import SCIMProvisionedUserInline
from posthog.admin.inlines.totp_device_inline import TOTPDeviceInline
from posthog.admin.inlines.user_social_auth_inline import UserSocialAuthInline
from posthog.helpers.email_utils import EmailLookupHandler
from posthog.models import User
from posthog.models.user import STAFF_EMAIL_REQUIRED_MESSAGE, email_allows_staff
from posthog.models.webauthn_credential import WebauthnCredential


class UserChangeForm(DjangoUserChangeForm):
    # Django's password field renders the first characters of the salt and hash. UserAdmin shows
    # password_display instead, which shows no part of the hash.
    password = None  # type: ignore[assignment]

    class Meta(DjangoUserChangeForm.Meta):
        exclude = ("password",)

    def clean(self) -> dict[str, Any]:
        super().clean()
        is_active = self.cleaned_data.get("is_active", self.instance.is_active)
        is_staff = self.cleaned_data.get("is_staff", self.instance.is_staff)
        if (
            self.instance.pk
            and self.instance.is_human
            and not (is_active and is_staff)
            and self._is_last_active_staff()
        ):
            raise ValidationError(
                "At least one active staff account must remain. Grant staff access to another active user first."
            )
        return self.cleaned_data

    def _is_last_active_staff(self) -> bool:
        # Non-staff edits only lock their own row. A concurrent grant then cannot make this
        # form's save remove staff access after validation.
        users = User.objects.humans().select_for_update()
        if users.filter(pk=self.instance.pk).exclude(is_active=True, is_staff=True).exists():
            return False

        # The admin POST holds these locks through save. Lock in the same order so simultaneous
        # removals cannot each count the other user as the remaining staff.
        active_staff_ids = users.filter(is_active=True, is_staff=True).order_by("pk").values_list("pk", flat=True)[:2]
        return not any(staff_id != self.instance.pk for staff_id in active_staff_ids)

    def clean_is_staff(self) -> bool:
        is_staff = bool(self.cleaned_data.get("is_staff", False))
        if is_staff and not email_allows_staff(self.instance.email):
            raise ValidationError(STAFF_EMAIL_REQUIRED_MESSAGE)

        return is_staff

    def clean_passkeys_enabled_for_2fa(self):
        # Mirror the API-side guard in UserSerializer.validate_passkeys_enabled_for_2fa:
        # only allow enabling if the user has a verified passkey.
        value = bool(self.cleaned_data.get("passkeys_enabled_for_2fa", False))
        if value and not WebauthnCredential.objects.filter(user=self.instance, verified=True).exists():
            raise ValidationError("Cannot enable passkeys for 2FA — this user has no verified passkey.")
        return value


@admin.register(User)
class UserAdmin(DjangoUserAdmin):
    """Define admin model for custom User model with no email field."""

    form = UserChangeForm
    change_password_form = None  # This view is not exposed in our subclass of UserChangeForm

    inlines = [
        OrganizationMemberForUserInline,
        PersonalAPIKeyInline,
        TOTPDeviceInline,
        UserSocialAuthInline,
        SCIMProvisionedUserInline,
    ]
    fieldsets = (
        (
            None,
            {
                "fields": (
                    "id",
                    "distinct_id",
                    "email",
                    "password_display",
                    "current_organization",
                    "is_email_verified",
                    "email_verification_status",
                    "pending_email",
                    "strapi_id",
                    "revoke_sessions_link",
                    "two_factor_status",
                    "passkeys_enabled_for_2fa",
                    "allow_impersonation",
                    "log_in_as_moved",
                )
            },
        ),
        (_("Personal info"), {"fields": ("first_name", "last_name")}),
        (_("Permissions"), {"fields": ("is_active", "is_staff", "groups")}),
        (_("Important dates"), {"fields": ("last_login", "date_joined")}),
        ("Danger zone", {"fields": ("deletion_moved",)}),
    )
    add_fieldsets = ((None, {"classes": ("wide",), "fields": ("email", "password1", "password2")}),)
    list_display = (
        "id",
        "email",
        "first_name",
        "last_name",
        "current_team_link",
        "current_organization_link",
        "is_staff",
    )
    list_display_links = ("id", "email")
    list_filter = ("is_staff", "is_active", "groups")
    list_select_related = ("current_team", "current_organization")
    search_fields = ("email", "first_name", "last_name", "distinct_id")
    readonly_fields = [
        "id",
        "distinct_id",
        "email",
        "password_display",
        "pending_email",
        "current_team",
        "current_organization",
        "is_email_verified",
        "email_verification_status",
        "revoke_sessions_link",
        "two_factor_status",
        "allow_impersonation",
        "log_in_as_moved",
        "last_login",
        "date_joined",
        "deletion_moved",
    ]
    ordering = ("email",)

    def changelist_view(self, request: HttpRequest, extra_context: dict[str, Any] | None = None) -> HttpResponse:
        # Support tools (Hogdesk) link here as `?q=<email>&ticket=<ticket url>`.
        if SUPPORT_TICKET_PARAM not in request.GET:
            return super().changelist_view(request, extra_context)
        ticket = request.GET[SUPPORT_TICKET_PARAM]
        # Exact email only: the list search matches substrings, and a near miss has to stay on the list where staff
        # can see it.
        # Legacy accounts can differ only by letter case. Two matches stay on the list so staff pick the account.
        matches = list(
            EmailLookupHandler.users_matching_email(request.GET.get("q", "").strip(), User.objects.all())[:2]
        )
        if len(matches) == 1:
            user = matches[0]
            console_url = reverse("admin_console_user", kwargs={"pk": user.pk})
            return HttpResponseRedirect(f"{console_url}?{urlencode({SUPPORT_TICKET_PARAM: ticket})}")
        # Django reads an unknown query parameter as a field lookup, and a `ticket` lookup on User fails.
        query = request.GET.copy()
        del query[SUPPORT_TICKET_PARAM]
        return HttpResponseRedirect(f"{request.path}?{query.urlencode()}" if query else request.path)

    @admin.display(description="Current Team")
    def current_team_link(self, user: User):
        if not user.team:
            return "–"

        return format_html(
            '<a href="{}">{}</a>',
            reverse("admin:posthog_team_change", args=[user.team.pk]),
            user.team.name,
        )

    @admin.display(description="Current Organization")
    def current_organization_link(self, user: User):
        if not user.organization:
            return "–"

        return format_html(
            '<a href="{}">{}</a>',
            reverse("admin:posthog_organization_change", args=[user.organization.pk]),
            user.organization.name,
        )

    @admin.display(description="Password")
    def password_display(self, user: User):
        reset_link = MovedToConsole.action("user", user, "sign-in", "Resetting the password")
        if not user.password or user.password.startswith(UNUSABLE_PASSWORD_PREFIX):
            return format_html("<p><strong>No password set.</strong></p><p>{}</p>", reset_link)
        return reset_link

    @admin.display(description="Web sessions")
    def revoke_sessions_link(self, user: User):
        return MovedToConsole.action("user", user, "sign-in", "Revoking web sessions")

    @admin.display(description="Email Verification")
    def email_verification_status(self, user: User):
        if user.is_email_verified:
            return mark_safe('<p style="color: green;">✓ Verified</p>')
        return format_html(
            '<p style="color: red;">✗ Not verified</p><br>{}',
            MovedToConsole.action("user", user, "sign-in", "Sending a verification email"),
        )

    @admin.display(description="Two-factor authentication")
    def two_factor_status(self, user: User):
        has_totp = TOTPDevice.objects.filter(user=user, confirmed=True).exists()
        has_passkeys = WebauthnCredential.objects.filter(user=user, verified=True).exists()
        passkeys_enabled_for_2fa = user.passkeys_enabled_for_2fa

        status_parts = []
        if has_totp:
            status_parts.append("TOTP device")
        if has_passkeys and passkeys_enabled_for_2fa:
            status_parts.append("Passkeys (2FA enabled)")
        elif has_passkeys:
            status_parts.append("Passkeys (2FA disabled)")

        if status_parts:
            status_text = ", ".join(status_parts)
            return format_html(
                '<p style="color: green;">✓ Enabled: {}</p><br>{}',
                status_text,
                MovedToConsole.action("user", user, "sign-in", "Sending a 2FA reset email"),
            )
        else:
            return mark_safe('<p style="color: gray;">✗ Not configured</p>')

    def has_delete_permission(self, request, obj=None):
        # Deleting a user asks for a reason, checks what cascades with the account and logs the reason to every
        # organization of the user, so it runs as an operation in PostHog Admin. The old delete URL redirects there.
        return False

    @admin.display(description="Log in as user")
    def log_in_as_moved(self, user: User):
        if not user.pk:
            return "-"
        return MovedToConsole.action("user", user, "log-in-as", "Logging in as the user")

    @admin.display(description="Delete user")
    def deletion_moved(self, user: User):
        if not user.pk:
            return "-"
        return MovedToConsole.action("user", user, "deletion", "Deleting the user")
