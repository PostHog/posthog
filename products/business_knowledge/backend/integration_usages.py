"""The knowledge sources that use an integration row. The integrations SDK loads this module."""

from posthog.integrations import IntegrationUsage

from products.business_knowledge.backend.models import KnowledgeSource
from products.business_knowledge.backend.source_credentials import (
    KNOWLEDGE_SOURCE_USAGE_TYPE,
    reference_for_integration,
)


def integration_usages(team_id: int, integration_id: int) -> list[IntegrationUsage]:
    sources = KnowledgeSource.objects.for_team(team_id).filter(
        credentials_integration_id=reference_for_integration(integration_id)
    )
    return [
        IntegrationUsage(type=KNOWLEDGE_SOURCE_USAGE_TYPE, id=str(source.id), name=source.name)
        for source in sources.only("id", "name")
    ]
