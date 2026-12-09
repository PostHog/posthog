from typing import TYPE_CHECKING

from products.managed_warehouse.backend.temporal.compaction_workflow import (
    DucklakeCompactionWorkflow,
    run_ducklake_compaction,
)
from products.managed_warehouse.backend.temporal.ducklake_copy_data_imports_workflow import (
    DuckLakeCopyDataImportsWorkflow,
    cleanup_data_imports_staging_activity,
    copy_data_imports_to_ducklake_activity,
    ducklake_copy_data_imports_gate_activity,
    prepare_data_imports_ducklake_metadata_activity,
    verify_data_imports_ducklake_copy_activity,
)
from products.managed_warehouse.backend.temporal.ducklake_copy_data_modeling_workflow import (
    DuckLakeCopyDataModelingWorkflow,
    cleanup_data_modeling_staging_activity,
    copy_data_modeling_model_to_ducklake_activity,
    ducklake_copy_workflow_gate_activity,
    prepare_data_modeling_ducklake_metadata_activity,
    verify_ducklake_copy_activity,
)
from products.managed_warehouse.backend.temporal.ducklake_register_data_imports_workflow import (
    DuckLakeRegisterDataImportsWorkflow,
    cleanup_ducklake_registration_tables_activity,
    copy_and_register_ducklake_data_imports_activity,
    copy_and_register_gigahog_data_imports_activity,
    ducklake_register_data_imports_gate_activity,
    mint_gigahog_import_lease_activity,
    prepare_ducklake_data_imports_registration_activity,
    should_trigger_gigahog_shadow_registration_activity,
)
from products.managed_warehouse.backend.temporal.gigahog_backfill import (
    BackfillGigahogImportsWorkflow,
    list_gigahog_backfill_candidates_activity,
)
from products.managed_warehouse.backend.temporal.model_alias_workflow import (
    ReconcileModelAliasesWorkflow,
    reconcile_trino_model_aliases_activity,
)
from products.managed_warehouse.backend.temporal.source_job_state import record_managed_warehouse_source_job_activity
from products.managed_warehouse.backend.temporal.view_translation_workflow import (
    ManagedWarehouseViewTranslationWorkflow,
    compile_managed_warehouse_team_views_activity,
    fail_managed_warehouse_view_translation_activity,
    finalize_managed_warehouse_view_translation_activity,
    prepare_managed_warehouse_view_translation_activity,
)

if TYPE_CHECKING:
    from posthog.temporal.common.registration import ActivityDefinition

WORKFLOWS = [
    BackfillGigahogImportsWorkflow,
    ReconcileModelAliasesWorkflow,
    DucklakeCompactionWorkflow,
    DuckLakeCopyDataImportsWorkflow,
    DuckLakeCopyDataModelingWorkflow,
    DuckLakeRegisterDataImportsWorkflow,
    ManagedWarehouseViewTranslationWorkflow,
]
ACTIVITIES: list[ActivityDefinition] = [
    reconcile_trino_model_aliases_activity,
    cleanup_data_imports_staging_activity,
    cleanup_data_modeling_staging_activity,
    cleanup_ducklake_registration_tables_activity,
    copy_data_imports_to_ducklake_activity,
    copy_data_modeling_model_to_ducklake_activity,
    copy_and_register_ducklake_data_imports_activity,
    copy_and_register_gigahog_data_imports_activity,
    ducklake_copy_data_imports_gate_activity,
    ducklake_copy_workflow_gate_activity,
    ducklake_register_data_imports_gate_activity,
    list_gigahog_backfill_candidates_activity,
    mint_gigahog_import_lease_activity,
    prepare_data_imports_ducklake_metadata_activity,
    prepare_data_modeling_ducklake_metadata_activity,
    prepare_ducklake_data_imports_registration_activity,
    prepare_managed_warehouse_view_translation_activity,
    record_managed_warehouse_source_job_activity,
    run_ducklake_compaction,
    should_trigger_gigahog_shadow_registration_activity,
    compile_managed_warehouse_team_views_activity,
    fail_managed_warehouse_view_translation_activity,
    finalize_managed_warehouse_view_translation_activity,
    verify_data_imports_ducklake_copy_activity,
    verify_ducklake_copy_activity,
]
WAREHOUSE_CONTROL_WORKFLOWS = [
    DuckLakeRegisterDataImportsWorkflow,
    BackfillGigahogImportsWorkflow,
]
WAREHOUSE_CONTROL_ACTIVITIES: list[ActivityDefinition] = [
    ducklake_register_data_imports_gate_activity,
    prepare_ducklake_data_imports_registration_activity,
    mint_gigahog_import_lease_activity,
    record_managed_warehouse_source_job_activity,
    should_trigger_gigahog_shadow_registration_activity,
    list_gigahog_backfill_candidates_activity,
]
GIGAHOG_IMPORTS_ACTIVITIES: list[ActivityDefinition] = [
    copy_and_register_gigahog_data_imports_activity,
]
