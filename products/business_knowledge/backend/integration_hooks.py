"""The work of a foreign key from a knowledge source to its integration row. The integrations SDK loads this module."""

from posthog.integrations import IntegrationRecord

from products.business_knowledge.backend.models import KnowledgeSource
from products.business_knowledge.backend.source_credentials import reference_for_integration


def before_integration_delete(row: IntegrationRecord) -> None:
    # SET_NULL. The next sync of the source then reports that its token is missing.
    KnowledgeSource.objects.for_team(row.team_id).filter(
        credentials_integration_id=reference_for_integration(row.id)
    ).update(credentials_integration_id=None)
