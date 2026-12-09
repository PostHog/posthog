"""
Temporal registration wiring for managed_warehouse.

Re-exports the workflow/activity registration the temporal worker bootstrap loads, the
workflow classes callers start as children, and the input types they construct.

Imports temporalio (and, through the workflow modules, duckdb), so it must only be
imported off the ``django.setup()`` path — the worker bootstrap, schedule setup, and
temporal activity modules.
"""

from posthog.temporal.common.registration import QueueBinding, TemporalRegistration

from products.managed_warehouse.backend.temporal import (
    ACTIVITIES,
    GIGAHOG_IMPORTS_ACTIVITIES,
    WAREHOUSE_CONTROL_ACTIVITIES,
    WAREHOUSE_CONTROL_WORKFLOWS,
    WORKFLOWS,
)
from products.managed_warehouse.backend.temporal.compaction_types import DucklakeCompactionInput
from products.managed_warehouse.backend.temporal.ducklake_copy_data_imports_workflow import (
    DataImportsDuckLakeCopyInputs,
    DuckLakeCopyDataImportsWorkflow,
)
from products.managed_warehouse.backend.temporal.ducklake_copy_data_modeling_workflow import (
    DuckLakeCopyDataModelingWorkflow,
)
from products.managed_warehouse.backend.temporal.ducklake_register_data_imports_workflow import (
    DuckLakeRegisterDataImportsInputs,
    DuckLakeRegisterDataImportsWorkflow,
    build_register_data_imports_workflow_id,
    should_trigger_gigahog_shadow_registration_activity,
)
from products.managed_warehouse.backend.temporal.types import DataModelingDuckLakeCopyInputs, DuckLakeCopyModelInput

__all__ = [
    "ACTIVITIES",
    "WORKFLOWS",
    "DataImportsDuckLakeCopyInputs",
    "DataModelingDuckLakeCopyInputs",
    "DuckLakeCopyDataImportsWorkflow",
    "DuckLakeCopyDataModelingWorkflow",
    "DuckLakeCopyModelInput",
    "DuckLakeRegisterDataImportsInputs",
    "DuckLakeRegisterDataImportsWorkflow",
    "DucklakeCompactionInput",
    "build_register_data_imports_workflow_id",
    "should_trigger_gigahog_shadow_registration_activity",
]

TEMPORAL = TemporalRegistration(
    queues=(
        QueueBinding(queue_setting="DUCKLAKE_TASK_QUEUE", workflows=tuple(WORKFLOWS), activities=tuple(ACTIVITIES)),
        QueueBinding(
            queue_setting="WAREHOUSE_CONTROL_TASK_QUEUE",
            workflows=tuple(WAREHOUSE_CONTROL_WORKFLOWS),
            activities=tuple(WAREHOUSE_CONTROL_ACTIVITIES),
        ),
        QueueBinding(
            queue_setting="GIGAHOG_IMPORTS_TASK_QUEUE",
            workflows=(),
            activities=tuple(GIGAHOG_IMPORTS_ACTIVITIES),
        ),
    ),
)
