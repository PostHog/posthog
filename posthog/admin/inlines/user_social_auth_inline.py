from django.contrib import admin

from social_django.models import UserSocialAuth


class UserSocialAuthInline(admin.TabularInline):
    """
    Inline table for UserSocialAuth records on the User admin page.
    Allows viewing and deleting social auth connections.
    """

    model = UserSocialAuth
    extra = 0
    # `extra_data` holds the provider's OAuth tokens, so never show it here.
    fields = ("provider", "uid", "login", "created", "modified")
    readonly_fields = fields
    can_delete = True
    show_change_link = False
    verbose_name = "Social auth connection"
    verbose_name_plural = "Social auth connections"

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_view_permission(self, request, obj=None):
        return True

    @admin.display(description="Login")
    def login(self, obj: UserSocialAuth) -> str:
        extra_data = obj.extra_data if isinstance(obj.extra_data, dict) else {}
        return str(extra_data.get("login") or "")
