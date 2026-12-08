import { LemonTableColumn, LemonTableColumns } from 'lib/lemon-ui/LemonTable'
import { LemonTag, LemonTagType } from 'lib/lemon-ui/LemonTag'
import { humanFriendlyDetailedTime } from 'lib/utils/datetime'

import type {
    ManagedWarehouseReadinessStateEnumApi,
    ManagedWarehouseSourceTableStatusApi,
} from 'products/data_warehouse/frontend/generated/api.schemas'

// Shared between the Overview tab's dataset/source cards and the per-source schema modal, so a
// readiness state reads and ranks identically everywhere it appears.

export const STATUS_LABELS: Record<ManagedWarehouseReadinessStateEnumApi, string> = {
    not_configured: 'Not configured',
    waiting: 'Waiting',
    backfilling: 'Backfilling',
    up_to_date: 'Up to date',
    needs_attention: 'Needs attention',
    sync_paused: 'Sync paused',
}

export const STATUS_TAG_TYPES: Record<ManagedWarehouseReadinessStateEnumApi, LemonTagType> = {
    not_configured: 'muted',
    waiting: 'warning',
    backfilling: 'primary',
    up_to_date: 'success',
    needs_attention: 'danger',
    sync_paused: 'default',
}

// Most severe first, matching the order the API returns sources/tables in.
export const STATUS_SEVERITY: Record<ManagedWarehouseReadinessStateEnumApi, number> = {
    needs_attention: 0,
    backfilling: 1,
    waiting: 2,
    up_to_date: 3,
    sync_paused: 4,
    not_configured: 5,
}

export function StatusTag({ readinessState }: { readinessState: ManagedWarehouseReadinessStateEnumApi }): JSX.Element {
    return <LemonTag type={STATUS_TAG_TYPES[readinessState]}>{STATUS_LABELS[readinessState]}</LemonTag>
}

type SourceWorkflowType = NonNullable<ManagedWarehouseSourceTableStatusApi['workflow_type']>
type SourceWorkflowStatus = NonNullable<ManagedWarehouseSourceTableStatusApi['workflow_status']>

const WORKFLOW_LABELS: Record<SourceWorkflowType, string> = {
    copy: 'Copy',
    register: 'Register',
}

const WORKFLOW_STATUS_LABELS: Record<SourceWorkflowStatus, string> = {
    running: 'Running',
    completed: 'Completed',
    failed: 'Failed',
    skipped: 'Skipped',
    stale: 'Stale',
}

// The second import target. Only an organization with a Hoglake backend beside DuckLake has it.
const hoglakeColumn: LemonTableColumn<
    ManagedWarehouseSourceTableStatusApi,
    keyof ManagedWarehouseSourceTableStatusApi | undefined
> = {
    title: 'Hoglake',
    key: 'hoglake',
    render: (_, table) => {
        const hoglake = table.hoglake
        if (!hoglake) {
            return null
        }
        return (
            <div className="space-y-1 max-w-96">
                <StatusTag readinessState={hoglake.readiness_state} />
                <div className="text-xs text-muted">{hoglake.detail}</div>
                {hoglake.last_applied_at && (
                    <div className="text-xs text-muted">
                        Registered {humanFriendlyDetailedTime(hoglake.last_applied_at)}
                    </div>
                )}
            </div>
        )
    },
}

// Per-schema detail columns: used by the drill-down modal, scoped to one source's schemas.
const sourceSchemaColumns: LemonTableColumns<ManagedWarehouseSourceTableStatusApi> = [
    {
        title: 'Table',
        dataIndex: 'table_name',
        render: (_, table) => <code>{table.table_name}</code>,
        sorter: (a, b) => a.table_name.localeCompare(b.table_name),
    },
    {
        title: 'Warehouse status',
        key: 'readiness_state',
        render: (_, table) => (
            <div className="space-y-1 max-w-96">
                <StatusTag readinessState={table.readiness_state} />
                <div className="text-xs text-muted">{table.detail}</div>
            </div>
        ),
        sorter: (a, b) => STATUS_SEVERITY[a.readiness_state] - STATUS_SEVERITY[b.readiness_state],
    },
    {
        title: 'Workflow',
        key: 'workflow',
        render: (_, table) => {
            if (!table.workflow_type || !table.workflow_status) {
                return 'Not run yet'
            }
            return (
                <div className="space-y-1">
                    <div>
                        {WORKFLOW_LABELS[table.workflow_type]}: {WORKFLOW_STATUS_LABELS[table.workflow_status]}
                    </div>
                    {table.workflow_started_at && (
                        <div className="text-xs text-muted">
                            Started {humanFriendlyDetailedTime(table.workflow_started_at)}
                        </div>
                    )}
                </div>
            )
        },
    },
    {
        title: 'Last source import',
        dataIndex: 'last_synced_at',
        render: (lastSyncedAt) =>
            typeof lastSyncedAt === 'string' ? humanFriendlyDetailedTime(lastSyncedAt) : 'Not synced yet',
        sorter: (a, b) => new Date(a.last_synced_at ?? 0).getTime() - new Date(b.last_synced_at ?? 0).getTime(),
    },
    {
        title: 'Applied to warehouse',
        dataIndex: 'last_applied_at',
        render: (lastAppliedAt) =>
            typeof lastAppliedAt === 'string' ? humanFriendlyDetailedTime(lastAppliedAt) : 'Not recorded yet',
        sorter: (a, b) => new Date(a.last_applied_at ?? 0).getTime() - new Date(b.last_applied_at ?? 0).getTime(),
    },
]

export function sourceSchemaColumnsFor(
    schemas: ManagedWarehouseSourceTableStatusApi[]
): LemonTableColumns<ManagedWarehouseSourceTableStatusApi> {
    return schemas.some((schema) => schema.hoglake) ? [...sourceSchemaColumns, hoglakeColumn] : sourceSchemaColumns
}
