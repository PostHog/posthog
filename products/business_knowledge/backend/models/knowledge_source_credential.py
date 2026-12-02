from django.db import models

from posthog.helpers.encrypted_fields import EncryptedTextField
from posthog.models.scoping.root_mixin import TeamScopedRootMixin
from posthog.models.utils import UUIDModel

from .knowledge_source import KnowledgeSource


class KnowledgeSourceCredential(TeamScopedRootMixin, UUIDModel):
    """
    The secret a source needs to read its content, such as a Notion integration token.

    It is a separate table so that the token never reaches the source serializer or the activity log.
    """

    # db_constraint=False: a real FK constraint takes SHARE ROW EXCLUSIVE on posthog_team while
    # migrating, stalling writes under traffic.
    team = models.ForeignKey(
        "posthog.Team",
        on_delete=models.CASCADE,
        db_constraint=False,
        db_index=False,
        related_name="+",
    )
    source = models.OneToOneField(KnowledgeSource, on_delete=models.CASCADE, related_name="credential")
    token = EncryptedTextField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "posthog_business_knowledge_knowledgesourcecredential"
