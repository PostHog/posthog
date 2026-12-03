"""The integration rows that hold the secrets of knowledge sources, such as a Notion token.

A source owns one row and points at it with `KnowledgeSource.credentials_integration_id`.
"""

from uuid import UUID

from posthog.integrations import IntegrationManager, IntegrationNotFound, IntegrationReference

KNOWLEDGE_SOURCE_USAGE_TYPE = "knowledge_source"


def store_notion_token(
    *, team_id: int, source_id: UUID, token: str, display_name: str, created_by_id: int | None
) -> str:
    """Create the integration row for the token of one source and return the reference to store on the source."""
    row = IntegrationManager.notion.token.create(
        team_id,
        external_id=str(source_id),
        config={"display_name": display_name},
        sensitive_config={"access_token": token},
        created_by_id=created_by_id,
    )
    return row.reference


def read_notion_token(*, team_id: int, reference: str | None) -> str | None:
    """The token behind the reference, or None when the row is gone or its secret cannot be read."""
    integration_id = _legacy_id(reference)
    if integration_id is None:
        return None
    try:
        token = IntegrationManager.notion.token.get(team_id, integration_id).access_token
    except (IntegrationNotFound, ValueError):
        # `access_token` raises a ValueError when no configured key can decrypt the stored value.
        return None
    return token if isinstance(token, str) and token else None


def delete_source_credentials(*, team_id: int, reference: str | None) -> None:
    integration_id = _legacy_id(reference)
    if integration_id is None:
        return
    try:
        # The source that used the row is the one being deleted, so its usage must not block the delete.
        IntegrationManager.notion.token.delete(team_id, integration_id, ignore_usages=True)
    except IntegrationNotFound:
        pass


def reference_for_integration(integration_id: int) -> str:
    return str(IntegrationReference.from_legacy_id(integration_id))


def _legacy_id(reference: str | None) -> int | None:
    if not reference:
        return None
    try:
        # A UUID reference cannot resolve until the rows live in the credentials service.
        return IntegrationReference.parse(reference).legacy_id
    except ValueError:
        return None
