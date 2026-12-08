import dataclasses
from typing import Any, get_type_hints

import pytest

from posthog.integrations.contracts import FrozenIntegrationRecord

from products.batch_exports.backend.facade.contracts import DestinationTestStep, DestinationTestStepResult
from products.warehouse_sources.backend.connector_gateway import contract
from products.warehouse_sources.backend.facade.types import ExternalDataSourceType, IncrementalField
from products.warehouse_sources.backend.presentation.destination_connection_check import CheckFailure
from products.warehouse_sources.backend.temporal.data_imports.sources.common.base import (
    ExternalWebhookInfo,
    WebhookCreationResult,
    WebhookDeletionResult,
    WebhookSyncResult,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.integration_accounts import (
    IntegrationAccount,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.schema import SourceSchema
from products.warehouse_sources.backend.temporal.data_imports.sources.custom.source import (
    PREVIEW_DEFAULT_ROWS,
    PREVIEW_MAX_ROWS,
    PreviewResult,
)


def _field_names(reference: Any) -> set[str]:
    if dataclasses.is_dataclass(reference):
        return {field.name for field in dataclasses.fields(reference)}
    if hasattr(reference, "_fields"):
        return set(reference._fields)
    return set(get_type_hints(reference))


# The contract copies these types because importing them loads Django. A field added on either side
# must be added on the other, or the service drops it.
@pytest.mark.parametrize(
    "model, reference, left_out",
    [
        (
            contract.IntegrationSnapshot,
            FrozenIntegrationRecord,
            # `team_id` is in `TeamContext`. A connector reads none of the rest.
            {"team_id", "created_at", "created_by_id", "display_name"},
        ),
        (contract.SourceSchema, SourceSchema, set()),
        (contract.IncrementalField, IncrementalField, set()),
        (contract.IntegrationAccount, IntegrationAccount, set()),
        (contract.ExternalWebhookInfo, ExternalWebhookInfo, set()),
        (contract.WebhookCreateResult, WebhookCreationResult, set()),
        (contract.WebhookOutcomeResult, WebhookSyncResult, set()),
        (contract.WebhookOutcomeResult, WebhookDeletionResult, set()),
        (contract.PreviewResourceResult, PreviewResult, set()),
        (contract.DestinationTestStepResult, DestinationTestStep, set()),
        (contract.DestinationTestOutcome, DestinationTestStepResult, set()),
    ],
)
def test_contract_model_has_the_fields_of_its_source_type(model: Any, reference: Any, left_out: set[str]) -> None:
    assert set(model.model_fields) == _field_names(reference) - left_out


def test_destination_check_failure_has_the_values_of_check_failure() -> None:
    assert {member.value for member in contract.DestinationCheckFailure} == {member.value for member in CheckFailure}


@pytest.mark.parametrize(
    "value, reference",
    [
        (contract.CUSTOM_SOURCE_TYPE, ExternalDataSourceType.CUSTOM.value),
        (contract.PREVIEW_DEFAULT_ROWS, PREVIEW_DEFAULT_ROWS),
        (contract.PREVIEW_MAX_ROWS, PREVIEW_MAX_ROWS),
    ],
)
def test_contract_constant_matches_its_source(value: object, reference: object) -> None:
    assert value == reference
