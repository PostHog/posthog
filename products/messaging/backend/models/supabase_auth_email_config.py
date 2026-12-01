from django.db import models

from posthog.helpers.encrypted_fields import EncryptedTextField
from posthog.models.scoping.root_mixin import TeamScopedRootMixin
from posthog.models.utils import UUIDModel


class SupabaseAuthEmailConfig(TeamScopedRootMixin, UUIDModel):
    """Sends a Supabase project's auth emails through the team's transactional email templates.

    Supabase posts every auth email to the team's Send Email Hook endpoint, signed with `hook_secret`.
    `templates` maps each Supabase email action type to the message template that sends it.
    """

    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, db_constraint=False, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    created_by = models.ForeignKey(
        "posthog.User", on_delete=models.SET_NULL, null=True, blank=True, db_constraint=False, related_name="+"
    )
    supabase_url = models.URLField(max_length=200, blank=True, default="")
    hook_secret = EncryptedTextField(null=True, blank=True)
    templates = models.JSONField(default=dict)

    class Meta:
        app_label = "messaging"
        db_table = "posthog_messaging_supabase_auth_email_config"
        constraints = [models.UniqueConstraint(fields=["team"], name="unique_supabase_auth_email_config_per_team")]
