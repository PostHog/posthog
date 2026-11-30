import { BindLogic, useActions, useAsyncActions, useValues } from 'kea'
import { combineUrl, router } from 'kea-router'
import { useEffect, useState } from 'react'

import { IconChevronDown, IconInfo } from '@posthog/icons'
import {
    LemonButton,
    LemonCollapse,
    LemonDialog,
    LemonInput,
    LemonSelect,
    LemonSwitch,
    LemonTable,
    LemonTag,
    LemonTagType,
    Link,
    Spinner,
    Tooltip,
} from '@posthog/lemon-ui'

import { AppMetricsSparkline } from 'lib/components/AppMetrics/AppMetricsSparkline'
import { CopyToClipboardInline } from 'lib/components/CopyToClipboard'
import { TZLabel } from 'lib/components/TZLabel'
import { FEATURE_FLAGS } from 'lib/constants'
import { dayjs } from 'lib/dayjs'
import { More } from 'lib/lemon-ui/LemonButton/More'
import { LemonMenu, LemonMenuOverlay } from 'lib/lemon-ui/LemonMenu'
import { LemonTableColumn } from 'lib/lemon-ui/LemonTable'
import { LemonTableLink } from 'lib/lemon-ui/LemonTable/LemonTableLink'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { getAccessControlDisabledReason } from 'lib/utils/accessControlUtils'
import { pluralize } from 'lib/utils/strings'
import { urls } from 'scenes/urls'

import {
    AccessControlLevel,
    AccessControlResourceType,
    DataWarehouseSyncInterval,
    ExternalDataSchemaStatus,
    ExternalDataSource,
    ExternalDataSourceSchema,
} from '~/types'

import { failedDestinationFor } from 'products/data_warehouse/frontend/shared/components/destinationFailure'
import {
    splitQualifiedTableName,
    supportsDirectQuery,
} from 'products/data_warehouse/frontend/shared/components/forms/schemaGroupingUtils'
import { DATA_WAREHOUSE_APP_SOURCE } from 'products/data_warehouse/frontend/shared/components/metrics/DataWarehouseMetrics'
import {
    SchemaEditorAction,
    SourceEditorAction,
    useSchemaEditorAccess,
} from 'products/data_warehouse/frontend/shared/components/SourceEditorAction'
import { WarehouseTableAccessControlModal } from 'products/data_warehouse/frontend/shared/components/WarehouseTableAccessControlModal'
import { confirmPendingSelfManagedBulkSync } from 'products/data_warehouse/frontend/shared/confirmPendingSelfManagedSync'
import { isFileUploadSource } from 'products/data_warehouse/frontend/shared/fileUploadSources'
import { destinationLookupLogic } from 'products/data_warehouse/frontend/shared/logics/destinationLookupLogic'
import { sourceManagementLogic } from 'products/data_warehouse/frontend/shared/logics/sourceManagementLogic'
import {
    IncrementalSyncBlockedMessageMap,
    SYNC_FREQUENCY_ORDER,
    StatusTagSetting,
    SyncFrequencyLabelMap,
    SyncTypeLabelMap,
    allowedSyncFrequencies,
} from 'products/data_warehouse/frontend/utils'
import type {
    ExternalDataDestinationApi,
    WebhookIssueEnumApi,
} from 'products/warehouse_sources/frontend/generated/api.schemas'

import { addTableLogic } from './addTableLogic'
import { AddTableModal } from './AddTableModal'
import { DirectQuerySchemasTab } from './DirectQuerySchemasTab'
import { replaceFileDisabledReason, replaceFileLogic, replaceFileTarget } from './replaceFileLogic'
import { ReplaceFileModal } from './ReplaceFileModal'
import {
    BulkSyncMethod,
    bulkSyncMethodDisabledReason,
    bulkSyncMethodOptions,
    sourceSettingsLogic,
} from './sourceSettingsLogic'

const frequencyRank = (frequency: DataWarehouseSyncInterval | null | undefined): number =>
    frequency ? SYNC_FREQUENCY_ORDER.indexOf(frequency) : -1

// Disabled reason for a row's edit controls, based on the user's effective access to that table.
const schemaEditDisabledReason = (schema: ExternalDataSourceSchema): string | null =>
    getAccessControlDisabledReason(
        AccessControlResourceType.WarehouseTable,
        AccessControlLevel.Editor,
        schema.user_access_level
    )

// Only data columns use this, so the sync toggle and row actions still look clickable on a schema that is not syncing.
const dimWhenNotSyncing = (_: unknown, schema: ExternalDataSourceSchema): string =>
    schema.should_sync ? '' : 'opacity-60'

const PENDING_SELF_MANAGED_TABLE_NOTE =
    'This table reads your bucket until you turn on syncing. The first sync imports it into PostHog.'

type SchemaColumn = LemonTableColumn<ExternalDataSourceSchema, keyof ExternalDataSourceSchema | undefined>

// A file upload schema has no schedule or sync method to choose, and never syncs on its own, so it isn't dimmed.
const FILE_UPLOAD_HIDDEN_COLUMN_KEYS = ['sync_type', 'sync_frequency', 'should_sync']

function fileUploadColumns(isFileUpload: boolean, columns: SchemaColumn[]): SchemaColumn[] {
    if (!isFileUpload) {
        return columns
    }
    return columns
        .filter((column) => !FILE_UPLOAD_HIDDEN_COLUMN_KEYS.includes(column.key ?? ''))
        .map((column) => (column.className === dimWhenNotSyncing ? { ...column, className: undefined } : column))
}

interface SchemaStatusDisplay {
    type: LemonTagType
    label: string
    tooltip: string | null
}

const schemaStatusDisplay = (
    schema: ExternalDataSourceSchema,
    status: ExternalDataSchemaStatus
): SchemaStatusDisplay => {
    // An empty table after a completed sync usually means a row filter that matches nothing, a missing
    // permission, or an empty source. An incremental sync that finds no new rows still leaves rows in
    // the table, so it doesn't trigger this.
    const completedWithNoRows =
        status === ExternalDataSchemaStatus.Completed &&
        !!schema.last_synced_at &&
        (schema.table ? schema.table.row_count === 0 : true)
    if (completedWithNoRows) {
        const filterHint = schema.row_filters?.length
            ? ' Check that the row filters on this table match some rows.'
            : ''
        return {
            type: 'warning',
            label: 'Completed, no rows',
            tooltip: `The sync finished but brought in no rows. Check that the source has data and that the account you connected can read it.${filterHint} Open the sync logs for details.`,
        }
    }
    return {
        type: StatusTagSetting[status] || 'default',
        label: status,
        tooltip: status === ExternalDataSchemaStatus.Failed ? (schema.latest_error ?? null) : null,
    }
}

export interface SchemasTabProps {
    id: string
}

const WEBHOOK_ISSUE_LABELS: Record<WebhookIssueEnumApi, string> = {
    not_registered: 'No webhook',
    missing_inputs: 'Webhook setup incomplete',
    not_routed: 'Missing from webhook',
}

const WEBHOOK_ISSUE_TOOLTIPS: Record<WebhookIssueEnumApi, string> = {
    not_registered:
        'This table uses webhook sync, but the source has no active webhook. Each sync reads the source API instead, which is slower and can read the whole table. Set up the webhook on the Webhook tab, or change the sync method.',
    missing_inputs:
        'The webhook is missing a required setting, such as its signing secret, so PostHog drops every event it receives. Add the missing setting on the Webhook tab.',
    not_routed:
        "The source's webhook doesn't include this table, so PostHog drops its events. Set up the webhook again on the Webhook tab to add it.",
}

export function SchemasTab({ id }: SchemasTabProps): JSX.Element {
    const logicProps = { id, availableSources: {} }

    return (
        <BindLogic logic={sourceSettingsLogic} props={logicProps}>
            <SchemasTabInner id={id} />
        </BindLogic>
    )
}

function SchemasTabInner({ id }: { id: string }): JSX.Element {
    const { source } = useValues(sourceSettingsLogic)

    const isDirectQuerySource = source?.access_method === 'direct'

    if (isDirectQuerySource) {
        return <DirectQuerySchemasTab id={id} />
    }

    return <ManagedSchemasTab id={id} />
}

function ManagedSchemasTab({ id }: { id: string }): JSX.Element {
    const {
        source,
        sourceLoading,
        filteredSchemas,
        groupedFilteredSchemas,
        showEnabledSchemasOnly,
        schemaNameFilter,
        statusFilter,
        syncMethodFilter,
        frequencyFilter,
        schemaFilterOptions,
        syncingNow,
        refreshingSchemas,
    } = useValues(sourceSettingsLogic)
    const {
        setShowEnabledSchemasOnly,
        setSchemaNameFilter,
        setStatusFilter,
        setSyncMethodFilter,
        setFrequencyFilter,
        syncNow,
        refreshSchemas,
        updateSchema,
        reloadSchema,
        resyncSchema,
        cancelSchema,
        deleteTable,
        loadJobs,
    } = useActions(sourceSettingsLogic)
    const { featureFlags } = useValues(featureFlagLogic)
    const { loadDestinations } = useActions(destinationLookupLogic)
    const { destinationsById } = useValues(destinationLookupLogic)
    const { openReplaceFile } = useActions(replaceFileLogic({ sourceId: id }))
    const { openAddTable } = useActions(addTableLogic({ sourceId: id }))
    // A source that reads a whole bucket can't discover tables, so it gets Add table without the flag.
    const canAddTables =
        !!source?.supports_adding_tables &&
        (!!featureFlags[FEATURE_FLAGS.WAREHOUSE_OBJECT_STORAGE_ADD_TABLE] || source.supports_table_discovery === false)
    const showDestinations = !!featureFlags[FEATURE_FLAGS.WAREHOUSE_MULTI_DESTINATION]
    const isFileUpload = isFileUploadSource(source)
    const fileUploadSchema = isFileUpload ? source?.schemas[0] : undefined
    const onReplaceFile = isFileUpload
        ? (schema: ExternalDataSourceSchema): void => openReplaceFile(replaceFileTarget(schema))
        : undefined
    // The schema filters are hidden for file uploads, so a saved filter (e.g. "Show enabled only",
    // which an upload's schema never matches) must not hide its table.
    const visibleSchemas = isFileUpload ? (source?.schemas ?? []) : filteredSchemas
    const visibleSchemaGroups = isFileUpload ? [] : groupedFilteredSchemas

    useEffect(() => {
        if (showDestinations) {
            loadDestinations()
        }
    }, [showDestinations, loadDestinations])

    // Load (and poll) jobs so the Row count column can show live progress for in-progress
    // syncs, before the warehouse table exists. loadJobsSuccess reschedules itself.
    useEffect(() => {
        if (source && source.access_method !== 'direct') {
            loadJobs()
        }
    }, [loadJobs, source])

    const showMetrics = !!featureFlags[FEATURE_FLAGS.DWH_SOURCE_METRICS]
    const warehouseAccessControlEnabled = !!featureFlags[FEATURE_FLAGS.HOGQL_WAREHOUSE_ACCESS_CONTROL]
    // `id` is the cleaned source id; URLs use the `managed-` prefix
    const prefixedSourceId = `managed-${id}`

    // Singleton modal — track which schema's access controls are open.
    const [accessControlSchema, setAccessControlSchema] = useState<ExternalDataSourceSchema | null>(null)
    const openAccessControl = warehouseAccessControlEnabled
        ? (schema: ExternalDataSourceSchema): void => setAccessControlSchema(schema)
        : undefined

    return (
        <>
            <div className="flex items-start justify-between gap-2 mb-2">
                {isFileUpload ? (
                    <div className="text-secondary text-sm">
                        {source?.file_name
                            ? `This table comes from the file ${source.file_name}. `
                            : 'This table comes from a file you uploaded. '}
                        To update its data, replace the file.
                    </div>
                ) : (
                    <div className="flex flex-wrap items-center gap-3 min-w-0">
                        <LemonSwitch
                            checked={showEnabledSchemasOnly}
                            onChange={setShowEnabledSchemasOnly}
                            label="Show enabled only"
                        />
                        <LemonInput
                            type="search"
                            placeholder="Filter schemas"
                            size="small"
                            value={schemaNameFilter}
                            onChange={setSchemaNameFilter}
                        />
                        <LemonSelect
                            size="small"
                            placeholder="All statuses"
                            value={statusFilter}
                            onChange={setStatusFilter}
                            options={[
                                { value: null, label: 'All statuses' },
                                ...schemaFilterOptions.statuses.map((status) => ({ value: status, label: status })),
                            ]}
                        />
                        <LemonSelect
                            size="small"
                            placeholder="All sync methods"
                            value={syncMethodFilter}
                            onChange={setSyncMethodFilter}
                            options={[
                                { value: null, label: 'All sync methods' },
                                ...schemaFilterOptions.syncMethods.map((method) => ({
                                    value: method === 'none' ? 'none' : method,
                                    label: method === 'none' ? 'Not set up' : SyncTypeLabelMap[method],
                                })),
                            ]}
                        />
                        <LemonSelect
                            size="small"
                            placeholder="All frequencies"
                            value={frequencyFilter}
                            onChange={setFrequencyFilter}
                            options={[
                                { value: null, label: 'All frequencies' },
                                ...schemaFilterOptions.frequencies.map((frequency) => ({
                                    value: frequency,
                                    label: SyncFrequencyLabelMap[frequency],
                                })),
                            ]}
                        />
                        <span className="text-muted text-sm">
                            {pluralize(filteredSchemas.length, 'schema', 'schemas')}
                        </span>
                    </div>
                )}
                <div className="flex items-center gap-2 shrink-0">
                    {isFileUpload && (
                        <SchemaEditorAction schema={fileUploadSchema ?? null}>
                            <LemonButton
                                type="primary"
                                onClick={() => fileUploadSchema && onReplaceFile?.(fileUploadSchema)}
                                disabledReason={replaceFileDisabledReason(fileUploadSchema)}
                                data-attr="schemas-tab-replace-file"
                            >
                                Replace file
                            </LemonButton>
                        </SchemaEditorAction>
                    )}
                    {source?.direct_query_enabled && supportsDirectQuery(source.source_type) && (
                        <LemonButton
                            type="secondary"
                            to={urls.sqlEditor({ connectionId: id })}
                            tooltip="Open the SQL editor with this source selected as a live connection"
                            data-attr="schemas-tab-query-directly"
                        >
                            Query directly
                        </LemonButton>
                    )}
                    {!isFileUpload && (
                        <>
                            <SourceEditorAction source={source}>
                                <LemonButton
                                    type="secondary"
                                    loading={syncingNow}
                                    onClick={() => {
                                        LemonDialog.open({
                                            title: 'Sync all enabled schemas?',
                                            content: (
                                                <div className="text-sm text-secondary">
                                                    This will trigger a sync for all schemas you have enabled. New sync
                                                    jobs will appear in the Syncs tab.
                                                </div>
                                            ),
                                            primaryButton: {
                                                children: 'Sync now',
                                                type: 'primary',
                                                onClick: () => syncNow(),
                                            },
                                            secondaryButton: { children: 'Cancel', type: 'tertiary' },
                                        })
                                    }}
                                    disabledReason={
                                        sourceLoading
                                            ? 'Source is loading'
                                            : refreshingSchemas
                                              ? 'Schema refresh in progress'
                                              : undefined
                                    }
                                >
                                    Sync all enabled schemas
                                </LemonButton>
                            </SourceEditorAction>
                            <SourceEditorAction source={source}>
                                {canAddTables ? (
                                    <LemonButton
                                        type="secondary"
                                        onClick={openAddTable}
                                        disabledReason={sourceLoading ? 'Source is loading' : undefined}
                                        data-attr="schemas-tab-add-table"
                                        sideAction={
                                            source?.supports_table_discovery !== false
                                                ? {
                                                      icon: <IconChevronDown />,
                                                      'aria-label': 'More ways to add tables',
                                                      dropdown: {
                                                          placement: 'bottom-end',
                                                          overlay: (
                                                              <LemonMenuOverlay
                                                                  items={[
                                                                      {
                                                                          label: 'Find new tables',
                                                                          tooltip:
                                                                              "Scan the source's folder for tables you have not added yet",
                                                                          onClick: () => refreshSchemas(),
                                                                          disabledReason: refreshingSchemas
                                                                              ? 'Schema refresh in progress'
                                                                              : syncingNow
                                                                                ? 'Sync in progress'
                                                                                : undefined,
                                                                          'data-attr': 'schemas-tab-find-new-tables',
                                                                      },
                                                                  ]}
                                                              />
                                                          ),
                                                      },
                                                  }
                                                : undefined
                                        }
                                    >
                                        Add table
                                    </LemonButton>
                                ) : (
                                    <LemonButton
                                        type="secondary"
                                        loading={refreshingSchemas}
                                        onClick={() => refreshSchemas()}
                                        disabledReason={
                                            sourceLoading
                                                ? 'Source is loading'
                                                : syncingNow
                                                  ? 'Sync in progress'
                                                  : undefined
                                        }
                                    >
                                        Pull new schemas
                                    </LemonButton>
                                )}
                            </SourceEditorAction>
                        </>
                    )}
                </div>
            </div>
            {visibleSchemaGroups.length > 1 ? (
                <div className="border rounded bg-bg-light">
                    <LemonCollapse
                        multiple
                        embedded
                        defaultActiveKeys={visibleSchemaGroups.map((group) => group.schemaName)}
                        panels={visibleSchemaGroups.map(({ schemaName, tables }) => ({
                            key: schemaName,
                            header: (
                                <div className="flex items-center justify-between gap-3 w-full">
                                    <span className="font-semibold truncate">{schemaName}</span>
                                    <span className="text-xs text-muted-alt whitespace-nowrap">
                                        {tables.filter((schema) => schema.should_sync).length} of {tables.length}{' '}
                                        enabled
                                    </span>
                                </div>
                            ),
                            content: (
                                <ManagedSchemaTable
                                    schemas={tables}
                                    inSchemaGroup
                                    isLoading={sourceLoading}
                                    source={source}
                                    sourceId={id}
                                    prefixedSourceId={prefixedSourceId}
                                    updateSchema={updateSchema}
                                    reloadSchema={reloadSchema}
                                    resyncSchema={resyncSchema}
                                    cancelSchema={cancelSchema}
                                    deleteTable={deleteTable}
                                    openAccessControl={openAccessControl}
                                    onReplaceFile={onReplaceFile}
                                    showMetrics={showMetrics}
                                    destinationsById={showDestinations ? destinationsById : {}}
                                />
                            ),
                        }))}
                    />
                </div>
            ) : (
                <ManagedSchemaTable
                    schemas={visibleSchemas}
                    isLoading={sourceLoading}
                    source={source}
                    sourceId={id}
                    prefixedSourceId={prefixedSourceId}
                    updateSchema={updateSchema}
                    reloadSchema={reloadSchema}
                    resyncSchema={resyncSchema}
                    cancelSchema={cancelSchema}
                    deleteTable={deleteTable}
                    openAccessControl={openAccessControl}
                    onReplaceFile={onReplaceFile}
                    showMetrics={showMetrics}
                    destinationsById={showDestinations ? destinationsById : {}}
                />
            )}
            {isFileUpload && <ReplaceFileModal sourceId={id} />}
            {canAddTables && <AddTableModal sourceId={id} />}
            {accessControlSchema?.table && (
                <WarehouseTableAccessControlModal
                    isOpen={!!accessControlSchema}
                    onClose={() => setAccessControlSchema(null)}
                    tableId={accessControlSchema.table.id}
                    title={accessControlSchema.label ?? accessControlSchema.name}
                    description="Control who can query, sync, and manage this table. Members without editor access can't trigger syncs, change its settings, or delete it."
                />
            )}
        </>
    )
}

interface ManagedSchemaTableProps {
    schemas: ExternalDataSourceSchema[]
    isLoading: boolean
    source: ExternalDataSource | null
    sourceId: string
    prefixedSourceId: string
    updateSchema: (schema: ExternalDataSourceSchema) => void
    reloadSchema: (schema: ExternalDataSourceSchema) => void
    resyncSchema: (schema: ExternalDataSourceSchema) => void
    cancelSchema: (schema: ExternalDataSourceSchema) => void
    deleteTable: (schema: ExternalDataSourceSchema) => void
    /** Undefined when the warehouse access control feature is off. */
    openAccessControl?: (schema: ExternalDataSourceSchema) => void
    /** Set only for a file upload source, whose tables are refreshed by replacing the file. */
    onReplaceFile?: (schema: ExternalDataSourceSchema) => void
    showMetrics: boolean
    destinationsById: Record<string, ExternalDataDestinationApi>
    /** Rendered inside a namespace group — the group header already shows the namespace, so strip it from row names. */
    inSchemaGroup?: boolean
}

function ManagedSchemaTable({
    schemas,
    isLoading,
    source,
    sourceId,
    prefixedSourceId,
    updateSchema,
    reloadSchema,
    resyncSchema,
    cancelSchema,
    deleteTable,
    openAccessControl,
    onReplaceFile,
    showMetrics,
    destinationsById,
    inSchemaGroup = false,
}: ManagedSchemaTableProps): JSX.Element {
    const { schemaReloadingById } = useValues(sourceManagementLogic)
    const { inProgressRowsBySchema } = useValues(sourceSettingsLogic)
    const { backfillSchemaHistory } = useAsyncActions(sourceSettingsLogic)
    const { setSelectedSchemas } = useActions(sourceSettingsLogic)
    const [initialLoad, setInitialLoad] = useState(true)

    useEffect(() => {
        if (initialLoad && !isLoading) {
            setInitialLoad(false)
        }
    }, [isLoading, initialLoad])

    const isFileUpload = !!onReplaceFile

    return (
        <LemonTable
            dataSource={schemas}
            rowKey="id"
            loading={initialLoad}
            disableTableWhileLoading={false}
            pagination={{ pageSize: 100, hideOnSinglePage: true }}
            bulkSelection={
                isFileUpload
                    ? undefined
                    : {
                          getKey: (schema) => schema.id,
                          isRowSelectable: (schema) => {
                              const reason = schemaEditDisabledReason(schema)
                              return reason ? { disabledReason: reason } : true
                          },
                          noun: ['schema', 'schemas'],
                          barClassName: 'mb-2',
                          renderActions: (ctx) => (
                              <SchemaBulkActions schemas={ctx.selectedRecords} clearSelection={ctx.clearSelection} />
                          ),
                      }
            }
            columns={fileUploadColumns(isFileUpload, [
                {
                    title: 'Schema',
                    key: 'name',
                    className: dimWhenNotSyncing,
                    sorter: (a, b) => (a.label ?? a.name).localeCompare(b.label ?? b.name),
                    render: function RenderName(_, schema) {
                        const fullName = schema.label ?? schema.name
                        const name = inSchemaGroup ? splitQualifiedTableName(fullName).tableName : fullName
                        return (
                            <LemonTableLink
                                to={urls.dataWarehouseSourceSchema(prefixedSourceId, schema.id)}
                                // Renders the description outside the anchor, so a click on the copy button
                                // copies the table name and does not open the schema page.
                                truncateDescription
                                title={
                                    <div className="flex items-center gap-1">
                                        <span>{name}</span>
                                        {schema.description && (
                                            <Tooltip title={schema.description}>
                                                <IconInfo className="text-muted-alt text-base" />
                                            </Tooltip>
                                        )}
                                    </div>
                                }
                                description={((): JSX.Element | undefined => {
                                    const tableName = schema.table?.hogql_name ?? schema.table?.name
                                    if (!tableName && schema.pending_self_managed_table && !schema.should_sync) {
                                        return <span>{PENDING_SELF_MANAGED_TABLE_NOTE}</span>
                                    }
                                    return tableName ? (
                                        <CopyToClipboardInline
                                            explicitValue={tableName}
                                            description="table name"
                                            selectable
                                            iconSize="xsmall"
                                            data-attr="source-schema-table-name-copy"
                                        >
                                            <code>{tableName}</code>
                                        </CopyToClipboardInline>
                                    ) : undefined
                                })()}
                            />
                        )
                    },
                },
                {
                    title: 'Status',
                    key: 'status',
                    className: dimWhenNotSyncing,
                    sorter: (a, b) => (a.status ?? '').localeCompare(b.status ?? ''),
                    render: (_, schema) => {
                        if (!schema.status) {
                            return <span className="text-muted">—</span>
                        }
                        const openSyncsForSchema = (): void => {
                            setSelectedSchemas([schema.name])
                            router.actions.push(
                                combineUrl(urls.dataWarehouseSource(prefixedSourceId, 'syncs'), {
                                    schema: schema.name,
                                }).url
                            )
                        }
                        const { type, label, tooltip } = schemaStatusDisplay(schema, schema.status)
                        const tagContent = (
                            <LemonTag type={type} forceClickable onClick={openSyncsForSchema}>
                                {label}
                            </LemonTag>
                        )
                        const statusTag = tooltip ? (
                            <Tooltip title={tooltip} interactive>
                                {tagContent}
                            </Tooltip>
                        ) : (
                            tagContent
                        )
                        const destination =
                            schema.status === ExternalDataSchemaStatus.Failed
                                ? failedDestinationFor(
                                      schema.latest_error,
                                      Object.keys(destinationsById),
                                      destinationsById
                                  )
                                : null
                        return (
                            <div className="flex flex-col items-start gap-1">
                                {statusTag}
                                {destination && (
                                    <Link
                                        className="text-xs"
                                        to={urls.warehouseDestination(destination.id)}
                                        data-attr="warehouse-schema-failed-destination-link"
                                    >
                                        {`Could not deliver to ${destination.name}`}
                                    </Link>
                                )}
                            </div>
                        )
                    },
                },
                {
                    title: 'Sync method',
                    key: 'sync_type',
                    className: dimWhenNotSyncing,
                    render: (_, schema) => {
                        const blockedReason = schema.incremental_sync_blocked
                        const syncMethod = schema.sync_type ? (
                            <LemonTag type={blockedReason ? 'warning' : 'primary'}>
                                {SyncTypeLabelMap[schema.sync_type]}
                            </LemonTag>
                        ) : (
                            <span className="text-muted">Not set up</span>
                        )
                        // The schema scene hides the sync method section for a file upload, so no link here.
                        if (isFileUpload) {
                            return syncMethod
                        }
                        const webhookIssue = schema.webhook_issue
                        const webhookTag = webhookIssue ? (
                            <Tooltip title={WEBHOOK_ISSUE_TOOLTIPS[webhookIssue]}>
                                <Link
                                    to={urls.dataWarehouseSource(prefixedSourceId, 'webhook')}
                                    subtle
                                    // Pinned: data-attr values are product analytics keys.
                                    data-attr={
                                        webhookIssue === 'not_registered'
                                            ? 'schemas-tab-webhook-not-registered'
                                            : `schemas-tab-webhook-${webhookIssue}`
                                    }
                                >
                                    <LemonTag type="danger">{WEBHOOK_ISSUE_LABELS[webhookIssue]}</LemonTag>
                                </Link>
                            </Tooltip>
                        ) : null
                        const syncMethodLink = (
                            <Tooltip
                                title={
                                    blockedReason
                                        ? IncrementalSyncBlockedMessageMap[blockedReason]
                                        : schema.sync_type
                                          ? 'Change the sync method for this table'
                                          : 'Set up the sync method for this table'
                                }
                                interactive={!!blockedReason}
                            >
                                <Link
                                    to={urls.dataWarehouseSourceSchema(
                                        prefixedSourceId,
                                        schema.id,
                                        'configuration',
                                        'sync-method'
                                    )}
                                    subtle
                                    data-attr="schemas-tab-sync-method"
                                >
                                    {syncMethod}
                                </Link>
                            </Tooltip>
                        )
                        if (!webhookTag) {
                            return syncMethodLink
                        }
                        return (
                            <div className="flex flex-wrap items-center gap-1">
                                {syncMethodLink}
                                {webhookTag}
                            </div>
                        )
                    },
                },
                {
                    title: 'Frequency',
                    key: 'sync_frequency',
                    className: dimWhenNotSyncing,
                    sorter: (a, b) => frequencyRank(a.sync_frequency) - frequencyRank(b.sync_frequency),
                    render: (_, schema) => (schema.sync_frequency ? SyncFrequencyLabelMap[schema.sync_frequency] : '—'),
                },
                {
                    title: 'Last synced',
                    key: 'last_synced_at',
                    className: dimWhenNotSyncing,
                    sorter: (a, b) =>
                        (a.last_synced_at ? dayjs(a.last_synced_at).valueOf() : 0) -
                        (b.last_synced_at ? dayjs(b.last_synced_at).valueOf() : 0),
                    render: (_, schema) => {
                        const lastSynced = schema.last_synced_at ? (
                            <TZLabel time={schema.last_synced_at} formatDate="MMM DD, YYYY" formatTime="HH:mm" />
                        ) : (
                            <span className="text-muted">Never</span>
                        )
                        const lastChecked = schema.last_checked_at
                        if (
                            !lastChecked ||
                            (schema.last_synced_at && !dayjs(lastChecked).isAfter(schema.last_synced_at))
                        ) {
                            return lastSynced
                        }
                        return (
                            <div className="flex flex-col">
                                {lastSynced}
                                <span className="text-xs text-muted">
                                    Checked <TZLabel time={lastChecked} />, no new rows
                                </span>
                            </div>
                        )
                    },
                },
                {
                    title: 'Row count',
                    key: 'rows_synced',
                    className: dimWhenNotSyncing,
                    align: 'right',
                    sorter: (a, b) => (a.table?.row_count ?? 0) - (b.table?.row_count ?? 0),
                    render: (_, schema) => {
                        if (schema.table) {
                            return schema.table.row_count?.toLocaleString() ?? 0
                        }
                        // No table yet during the first sync — fall back to the running job's live count.
                        if (schema.status === ExternalDataSchemaStatus.Running) {
                            const rows = inProgressRowsBySchema[schema.id] ?? 0
                            return (
                                <span className="flex items-center justify-end gap-1">
                                    <Spinner textColored className="text-sm" />
                                    {rows.toLocaleString()}
                                </span>
                            )
                        }
                        if (schema.status === ExternalDataSchemaStatus.Completed) {
                            return 0
                        }
                        return <span className="text-muted">—</span>
                    },
                },
                ...(showMetrics
                    ? [
                          {
                              title: 'Rows synced (7d)',
                              key: 'rows_synced_sparkline',
                              className: dimWhenNotSyncing,
                              render: function RenderSparkline(_: unknown, schema: ExternalDataSourceSchema) {
                                  const lastSyncedAt = schema.last_synced_at ? dayjs(schema.last_synced_at) : null
                                  const syncedWithin7Days =
                                      lastSyncedAt?.isSameOrAfter(dayjs().subtract(7, 'day')) ?? false

                                  if (!syncedWithin7Days) {
                                      return <span className="text-muted">—</span>
                                  }

                                  return (
                                      <AppMetricsSparkline
                                          logicKey={`dwh-schema-sparkline-${schema.id}`}
                                          loadOnChanges
                                          successMetricNames={['rows_synced']}
                                          metricLabels={{ rows_synced: 'Rows synced' }}
                                          forceParams={{
                                              appSource: DATA_WAREHOUSE_APP_SOURCE,
                                              appSourceId: sourceId,
                                              instanceId: schema.id,
                                              metricName: ['rows_synced'],
                                              breakdownBy: 'metric_name',
                                              interval: 'day',
                                              dateFrom: '-7d',
                                          }}
                                      />
                                  )
                              },
                          },
                      ]
                    : []),
                {
                    title: 'Enabled',
                    key: 'should_sync',
                    sorter: (a, b) => Number(a.should_sync) - Number(b.should_sync),
                    render: function RenderShouldSync(_, schema) {
                        return (
                            <SchemaEditorAction schema={schema}>
                                <LemonSwitch
                                    checked={schema.should_sync}
                                    onChange={(active) => {
                                        if (active && (!schema.sync_type || schema.incremental_sync_blocked)) {
                                            // No sync method saved yet — send the user to set one up
                                            // before the schema can be enabled. A schema whose sync
                                            // method a run proved unusable goes to the same place,
                                            // because the sync settings hold every resolution and
                                            // re-enabling here would only repeat the failure.
                                            router.actions.push(
                                                urls.dataWarehouseSourceSchema(
                                                    prefixedSourceId,
                                                    schema.id,
                                                    'configuration',
                                                    'sync-method'
                                                )
                                            )
                                            return
                                        }
                                        if (!active && schema.sync_type === 'cdc') {
                                            LemonDialog.open({
                                                title: 'Disable CDC table?',
                                                content: (
                                                    <div className="text-sm text-secondary space-y-2">
                                                        <p>
                                                            Disabling{' '}
                                                            <strong>{schema.table?.name ?? schema.name}</strong> will
                                                            remove it from the replication publication. Changes made
                                                            while disabled will be permanently lost.
                                                        </p>
                                                        <p>
                                                            Re-enabling this table will require a{' '}
                                                            <strong>full resync</strong> to ensure data consistency.
                                                        </p>
                                                    </div>
                                                ),
                                                primaryButton: {
                                                    children: 'Disable',
                                                    status: 'danger',
                                                    onClick: () => updateSchema({ ...schema, should_sync: false }),
                                                },
                                                secondaryButton: { children: 'Cancel', type: 'tertiary' },
                                            })
                                        } else if (!active && schema.sync_type === 'webhook') {
                                            LemonDialog.open({
                                                title: 'Disable webhook sync?',
                                                description:
                                                    'Turning off this table will stop the webhook from consuming any more data. When you re-enable it, a full refresh sync will need to be completed to ensure no data is missing.',
                                                primaryButton: {
                                                    children: 'Disable',
                                                    status: 'danger',
                                                    onClick: () => updateSchema({ ...schema, should_sync: false }),
                                                },
                                                secondaryButton: { children: 'Cancel' },
                                            })
                                        } else {
                                            updateSchema({ ...schema, should_sync: active })
                                        }
                                    }}
                                />
                            </SchemaEditorAction>
                        )
                    },
                },
                {
                    key: 'actions',
                    width: 0,
                    render: function RenderActions(_, schema) {
                        if (schemaReloadingById[schema.id]) {
                            return (
                                <div className="flex justify-end">
                                    <Spinner />
                                </div>
                            )
                        }
                        return (
                            <div className="flex justify-end items-center gap-1">
                                {!isFileUpload && (
                                    <LemonButton
                                        type="secondary"
                                        size="xsmall"
                                        to={urls.dataWarehouseSourceSchema(
                                            prefixedSourceId,
                                            schema.id,
                                            'configuration'
                                        )}
                                        disabledReason={schemaEditDisabledReason(schema)}
                                    >
                                        Configure
                                    </LemonButton>
                                )}
                                <SchemaRowMore
                                    source={source}
                                    schema={schema}
                                    reloadSchema={reloadSchema}
                                    resyncSchema={resyncSchema}
                                    backfillSchemaHistory={backfillSchemaHistory}
                                    cancelSchema={cancelSchema}
                                    deleteTable={deleteTable}
                                    onOpenAccessControl={openAccessControl}
                                    onReplaceFile={onReplaceFile}
                                />
                            </div>
                        )
                    },
                },
            ])}
        />
    )
}

const BULK_SYNC_METHOD_DESCRIPTIONS: Record<BulkSyncMethod, string> = {
    full_refresh:
        'Every sync re-reads the whole table, and every row counts towards your bill. Best for tables that are small, or that have no unique primary key to sync incrementally on.',
    append: 'New rows are added without matching them against what is already synced. Rows that change in the source arrive again as duplicates, so this suits tables that are only ever inserted into.',
    xmin: "Each sync reads the rows inserted or changed since the last sync, from Postgres' xmin system column, so no incremental field is needed. Deleted rows are not removed. Tables that already synced are deleted and resynced from scratch. Tables that can't use xmin, such as views, keep their current sync method.",
}

function SchemaBulkActions({
    schemas,
    clearSelection,
}: {
    schemas: readonly ExternalDataSourceSchema[]
    clearSelection: () => void
}): JSX.Element {
    const {
        bulkEnable,
        bulkDisable,
        bulkSetFrequency,
        bulkSetSyncMethod,
        bulkSyncNow,
        bulkResync,
        bulkDeleteData,
        pausePolling,
        resumePolling,
    } = useActions(sourceSettingsLogic)
    const { bulkEnableLoading, sourceFieldConfig } = useValues(sourceSettingsLogic)

    // Wrap every action so the selection clears once it's been kicked off.
    const run = (action: () => void): void => {
        action()
        clearSelection()
    }

    const selected = [...schemas]
    const count = selected.length

    const frequencyOptions = allowedSyncFrequencies()

    const onEnable = (): void => {
        const pendingSelfManaged = selected.filter((schema) => !schema.should_sync && schema.pending_self_managed_table)
        if (pendingSelfManaged.length > 0) {
            confirmPendingSelfManagedBulkSync(pendingSelfManaged, enableWithDefaults)
            return
        }
        enableWithDefaults()
    }

    const enableWithDefaults = (pendingSelfManagedSyncFrequency?: DataWarehouseSyncInterval): void => {
        const needingDefaults = selected.filter((schema) => !schema.should_sync && !schema.sync_type)
        if (needingDefaults.length === 0) {
            run(() => bulkEnable(selected, pendingSelfManagedSyncFrequency))
            return
        }
        LemonDialog.open({
            title: `Enable ${pluralize(count, 'schema', 'schemas')}?`,
            description: `${pluralize(
                needingDefaults.length,
                'selected schema has',
                'selected schemas have'
            )} no sync method configured yet. Default settings will be applied: incremental sync where the table supports it, otherwise a full refresh. Syncing starts right after enabling.`,
            primaryButton: {
                children: 'Enable',
                type: 'primary',
                onClick: () => run(() => bulkEnable(selected, pendingSelfManagedSyncFrequency)),
            },
            secondaryButton: { children: 'Cancel', type: 'tertiary' },
        })
    }

    const onSetSyncMethod = (syncType: BulkSyncMethod): void => {
        LemonDialog.open({
            title: `Set ${pluralize(count, 'table', 'tables')} to ${SyncTypeLabelMap[syncType]}?`,
            description: BULK_SYNC_METHOD_DESCRIPTIONS[syncType],
            primaryButton: {
                children: 'Set sync method',
                type: 'primary',
                onClick: () => run(() => bulkSetSyncMethod(selected, syncType)),
            },
            secondaryButton: { children: 'Cancel', type: 'tertiary' },
        })
    }

    const onDisable = (): void => {
        const hasDataLossType = selected.some((schema) => schema.sync_type === 'cdc' || schema.sync_type === 'webhook')
        if (!hasDataLossType) {
            run(() => bulkDisable(selected))
            return
        }
        LemonDialog.open({
            title: `Disable ${pluralize(count, 'schema', 'schemas')}?`,
            description:
                'Some selected tables use CDC or webhook sync. Disabling stops consuming changes — re-enabling them later requires a full resync to avoid missing data.',
            primaryButton: {
                children: 'Disable',
                status: 'danger',
                onClick: () => run(() => bulkDisable(selected)),
            },
            secondaryButton: { children: 'Cancel', type: 'tertiary' },
        })
    }

    return (
        <>
            <LemonButton type="secondary" size="small" onClick={onEnable} loading={bulkEnableLoading}>
                Enable
            </LemonButton>
            <LemonButton type="secondary" size="small" onClick={onDisable}>
                Disable
            </LemonButton>
            <LemonMenu
                items={frequencyOptions.map((interval) => ({
                    label: SyncFrequencyLabelMap[interval],
                    onClick: () => run(() => bulkSetFrequency(selected, interval)),
                }))}
            >
                <LemonButton type="secondary" size="small">
                    Set frequency
                </LemonButton>
            </LemonMenu>
            <LemonMenu
                items={bulkSyncMethodOptions(!!sourceFieldConfig?.supportsXmin).map((syncType) => ({
                    label: SyncTypeLabelMap[syncType],
                    disabledReason: bulkSyncMethodDisabledReason(selected, syncType),
                    onClick: () => onSetSyncMethod(syncType),
                }))}
            >
                <LemonButton type="secondary" size="small">
                    Set sync method
                </LemonButton>
            </LemonMenu>
            <LemonButton type="secondary" size="small" onClick={() => run(() => bulkSyncNow(selected))}>
                Sync now
            </LemonButton>
            <More
                size="small"
                // Pause the 5s source refresh while the menu is open — a poll re-renders the table
                // and dismisses the menu out from under the user.
                dropdown={{
                    onVisibilityChange: (visible) => (visible ? pausePolling() : resumePolling()),
                }}
                overlay={
                    <>
                        <LemonButton
                            type="tertiary"
                            size="xsmall"
                            fullWidth
                            status="danger"
                            onClick={() =>
                                LemonDialog.open({
                                    title: `Delete tables and resync ${pluralize(count, 'schema', 'schemas')}?`,
                                    description:
                                        'Existing data for the selected tables is deleted and re-imported from scratch. Only recommended if there is a data-quality issue with previously imported data.',
                                    primaryButton: {
                                        children: 'Delete and resync',
                                        status: 'danger',
                                        onClick: () => run(() => bulkResync(selected)),
                                    },
                                    secondaryButton: { children: 'Cancel', type: 'tertiary' },
                                })
                            }
                        >
                            Delete tables and resync
                        </LemonButton>
                        <LemonButton
                            type="tertiary"
                            size="xsmall"
                            fullWidth
                            status="danger"
                            onClick={() =>
                                LemonDialog.open({
                                    title: `Delete ${pluralize(count, 'table', 'tables')} from PostHog?`,
                                    description:
                                        'Removes the synced tables from PostHog and turns off syncing for them. The data in the source is not touched.',
                                    primaryButton: {
                                        children: 'Delete from PostHog',
                                        status: 'danger',
                                        onClick: () => run(() => bulkDeleteData(selected)),
                                    },
                                    secondaryButton: { children: 'Cancel', type: 'tertiary' },
                                })
                            }
                        >
                            Delete tables from PostHog
                        </LemonButton>
                    </>
                }
            />
        </>
    )
}

export function SchemaRowMore({
    source,
    schema,
    reloadSchema,
    resyncSchema,
    backfillSchemaHistory,
    cancelSchema,
    deleteTable,
    onOpenAccessControl,
    onReplaceFile,
}: {
    source: ExternalDataSource | null
    schema: ExternalDataSourceSchema
    reloadSchema: (schema: ExternalDataSourceSchema) => void
    resyncSchema: (schema: ExternalDataSourceSchema) => void
    backfillSchemaHistory?: (schema: ExternalDataSourceSchema) => Promise<void> | void
    cancelSchema: (schema: ExternalDataSourceSchema) => void
    deleteTable: (schema: ExternalDataSourceSchema) => void
    onOpenAccessControl?: (schema: ExternalDataSourceSchema) => void
    onReplaceFile?: (schema: ExternalDataSourceSchema) => void
}): JSX.Element {
    const { disabledReason } = useSchemaEditorAccess(schema)
    // An uploaded file has no outside system whose data stays untouched.
    const externalSourceType = isFileUploadSource(source) ? null : source?.source_type

    return (
        <More
            key={disabledReason ? 'locked' : 'editable'}
            disabledReason={disabledReason}
            overlay={
                <>
                    {onOpenAccessControl && schema.table && (
                        <LemonButton
                            type="tertiary"
                            size="xsmall"
                            fullWidth
                            onClick={() => onOpenAccessControl(schema)}
                        >
                            Access control
                        </LemonButton>
                    )}
                    {onReplaceFile ? (
                        <LemonButton
                            type="tertiary"
                            size="xsmall"
                            fullWidth
                            onClick={() => onReplaceFile(schema)}
                            disabledReason={replaceFileDisabledReason(schema)}
                            data-attr="schema-row-replace-file"
                        >
                            Replace file
                        </LemonButton>
                    ) : (
                        <Tooltip
                            title={
                                schema.sync_type === 'cdc'
                                    ? 'Trigger a CDC extraction run now.'
                                    : schema.incremental
                                      ? 'Sync incremental data since the last run.'
                                      : 'Sync all data.'
                            }
                        >
                            <LemonButton
                                type="tertiary"
                                size="xsmall"
                                fullWidth
                                onClick={() => reloadSchema(schema)}
                                disabledReason={
                                    !schema.sync_type
                                        ? 'Set up the sync method first'
                                        : schema.status === 'Running'
                                          ? 'A sync is already running'
                                          : undefined
                                }
                            >
                                {schema.sync_type === 'cdc' ? 'Sync CDC now' : 'Sync now'}
                            </LemonButton>
                        </Tooltip>
                    )}
                    {schema.status === 'Running' && (
                        <LemonButton
                            type="tertiary"
                            size="xsmall"
                            fullWidth
                            status="danger"
                            onClick={() => cancelSchema(schema)}
                        >
                            Cancel sync
                        </LemonButton>
                    )}
                    {schema.sync_type === 'cdc' && (
                        <Tooltip title="Re-snapshot the full table and replay all CDC changes on top. Use this to recover from a corrupted or out-of-sync table.">
                            <LemonButton
                                type="tertiary"
                                size="xsmall"
                                fullWidth
                                status="danger"
                                onClick={() => {
                                    LemonDialog.open({
                                        title: 'Full resync — all existing data will be replaced',
                                        content: (
                                            <div className="text-sm text-secondary space-y-2">
                                                <p>
                                                    This will re-snapshot the entire table from the source database. All
                                                    rows currently in the{' '}
                                                    <strong>{schema.table?.name ?? schema.name}</strong> table will be
                                                    replaced with the new snapshot.
                                                </p>
                                                {schema.history_table_name && (
                                                    <p>
                                                        The <strong>{schema.history_table_name}</strong> history table
                                                        will also be reset — all change history will be lost and
                                                        replaced with the new snapshot as the starting point.
                                                    </p>
                                                )}
                                            </div>
                                        ),
                                        primaryButton: {
                                            children: 'Full resync',
                                            status: 'danger',
                                            onClick: () => resyncSchema(schema),
                                        },
                                        secondaryButton: { children: 'Cancel', type: 'tertiary' },
                                    })
                                }}
                            >
                                Full resync
                            </LemonButton>
                        </Tooltip>
                    )}
                    {backfillSchemaHistory && schema.history_backfill_available && (
                        <Tooltip title="Load the history from before the earliest date in this table, without deleting the rows already synced.">
                            <LemonButton
                                type="tertiary"
                                size="xsmall"
                                fullWidth
                                data-attr="schema-row-backfill-history"
                                disabledReason={schema.status === 'Running' ? 'A sync is already running' : undefined}
                                onClick={() => {
                                    LemonDialog.open({
                                        title: `Backfill history for ${schema.table?.name ?? schema.name}?`,
                                        content: (
                                            <div className="text-sm text-secondary space-y-2">
                                                <p>
                                                    The next sync loads the history the source offers from before the
                                                    earliest date already in this table, and adds it to the table. Dates
                                                    the table already holds are not loaded again. No rows are deleted.
                                                </p>
                                                <p>A table can backfill its history once.</p>
                                                <p>
                                                    The source can take 1-2 days to prepare the history. Until it is
                                                    ready, this table gets no new rows.
                                                </p>
                                            </div>
                                        ),
                                        primaryButton: {
                                            children: 'Backfill history',
                                            onClick: () => backfillSchemaHistory(schema),
                                        },
                                        secondaryButton: { children: 'Cancel', type: 'tertiary' },
                                        shouldAwaitSubmit: true,
                                    })
                                }}
                            >
                                Backfill history
                            </LemonButton>
                        </Tooltip>
                    )}
                    {(schema.incremental || schema.sync_type === 'webhook') && (
                        <Tooltip title="Completely resync data by deleting the existing table and re-importing. Only recommended if there is an issue with data quality in previously imported data.">
                            <LemonButton
                                type="tertiary"
                                size="xsmall"
                                fullWidth
                                status="danger"
                                onClick={() => resyncSchema(schema)}
                            >
                                Delete table and resync
                            </LemonButton>
                        </Tooltip>
                    )}
                    {schema.table && (
                        <Tooltip
                            title={`Delete this table from PostHog. ${
                                externalSourceType ? `This will not delete the data in ${externalSourceType}` : ''
                            }`}
                        >
                            <LemonButton
                                type="tertiary"
                                size="xsmall"
                                fullWidth
                                status="danger"
                                onClick={() => {
                                    LemonDialog.open({
                                        title: `Delete ${schema.table?.name ?? schema.name} from PostHog?`,
                                        description: `This also turns off syncing for the table.${
                                            externalSourceType
                                                ? ` The data in ${externalSourceType} will not be touched.`
                                                : ''
                                        }`,
                                        primaryButton: {
                                            children: 'Delete',
                                            status: 'danger',
                                            onClick: () => deleteTable(schema),
                                        },
                                        secondaryButton: { children: 'Cancel', type: 'tertiary' },
                                    })
                                }}
                            >
                                Delete table from PostHog
                            </LemonButton>
                        </Tooltip>
                    )}
                </>
            }
        />
    )
}
