import { useActions, useValues } from 'kea'

import { Button, FieldLegend, FieldSet, Skeleton, Text } from '@posthog/quill'

import { FEATURE_FLAGS } from 'lib/constants'
import { LinkPrimitive } from 'lib/lemon-ui/Link'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { getAccessControlDisabledReason } from 'lib/utils/accessControlUtils'
import { QuillIncrementalConfigOptions } from 'scenes/data-warehouse/editor/QuillIncrementalConfigOptions'
import { dataWarehouseViewsLogic } from 'scenes/data-warehouse/saved_queries/dataWarehouseViewsLogic'
import { materializationJobsLogic } from 'scenes/data-warehouse/saved_queries/materializationJobsLogic'
import {
    formatWatermark,
    materializedSettingsReasons,
    refreshModeChange,
} from 'scenes/data-warehouse/saved_queries/materializationJobUtils'
import { QuillSyncFrequencySelect } from 'scenes/data-warehouse/saved_queries/QuillSyncFrequencySelect'
import { SyncFrequencyValue, defaultCadenceWithin } from 'scenes/data-warehouse/saved_queries/SyncFrequencySelect'

import { AccessControlLevel, AccessControlResourceType, DataWarehouseSavedQuery } from '~/types'

import { QuillSkipUnchangedBuildsSwitch } from '../skipUnchangedBuilds/QuillSkipUnchangedBuildsSwitch'

const MATERIALIZATION_DOCS_URL = 'https://posthog.com/docs/data-warehouse/views#materializing-and-scheduling-a-view'

function RefreshModeSettings({
    savedQuery,
    disabledReason,
}: {
    savedQuery: DataWarehouseSavedQuery
    disabledReason: string | undefined
}): JSX.Element | null {
    const jobsLogic = materializationJobsLogic({ viewId: savedQuery.id, kind: 'view' })
    const { incrementalCheck, incrementalDraft } = useValues(jobsLogic)
    const { setIncrementalDraft } = useActions(jobsLogic)
    const { structuralChange, refreshModeChanged } = refreshModeChange(savedQuery.incremental, incrementalDraft)

    if (savedQuery.managed_viewset_kind || !incrementalCheck) {
        return null
    }
    return (
        <FieldSet className="max-w-160" disabled={!!disabledReason}>
            <FieldLegend>Refresh mode</FieldLegend>
            <QuillIncrementalConfigOptions
                check={incrementalCheck}
                draft={incrementalDraft}
                onChange={setIncrementalDraft}
            />
            {refreshModeChanged && incrementalDraft.enabled && (
                <Text size="xs" variant="muted" className="m-0">
                    {structuralChange
                        ? 'Changing these settings rebuilds the whole table on the next run. After that, runs update only new rows.'
                        : 'The new lookback applies from the next run.'}
                </Text>
            )}
        </FieldSet>
    )
}

/** Settings of a materialized view. Endpoints show none: their cadence and refresh mode live on the endpoint. */
function MaterializedViewSettings({
    savedQuery,
    blockedReason,
    accessReason,
}: {
    savedQuery: DataWarehouseSavedQuery
    blockedReason: string | undefined
    accessReason: string | undefined
}): JSX.Element {
    const { featureFlags } = useValues(featureFlagLogic)
    const jobsLogic = materializationJobsLogic({ viewId: savedQuery.id, kind: 'view' })
    const {
        dataModelingJobs,
        startingMaterialization,
        syncFrequencyDraft,
        savingMaterialization,
        cadencePin,
        nodeFrequency,
        nodeFrequencyLoading,
    } = useValues(jobsLogic)
    const { setSyncFrequencyDraft, setPinDraft } = useActions(jobsLogic)
    const { updatingDataWarehouseSavedQuery, materializationActionLoading } = useValues(dataWarehouseViewsLogic)
    const { frequencyReason, refreshModeReason, cadenceNote } = materializedSettingsReasons({
        running: dataModelingJobs?.results?.[0]?.status === 'Running',
        startingMaterialization,
        blockedReason,
        hasCadenceDraft: syncFrequencyDraft !== null,
    })
    const incrementalState = savedQuery.incremental?.enabled ? savedQuery.incremental_state : null

    return (
        <>
            {incrementalState?.last_run_mode === 'incremental' && (
                <Text size="xs" variant="muted" className="m-0">
                    Updating new rows only, up to {formatWatermark(incrementalState.watermark)}
                </Text>
            )}
            {nodeFrequencyLoading && !nodeFrequency ? (
                <Skeleton className="h-8 w-80 max-w-full" />
            ) : (
                <QuillSyncFrequencySelect
                    bounds={savedQuery.sync_frequency_bounds}
                    disabledReason={frequencyReason}
                    value={syncFrequencyDraft ?? (savedQuery.sync_frequency as SyncFrequencyValue) ?? 'never'}
                    onChange={setSyncFrequencyDraft}
                    loading={savingMaterialization || updatingDataWarehouseSavedQuery || materializationActionLoading}
                    pin={cadencePin}
                    onUnpin={() => setPinDraft(false)}
                />
            )}
            {cadenceNote && (
                <Text size="xs" variant="muted" className="m-0">
                    {cadenceNote}
                </Text>
            )}
            {featureFlags[FEATURE_FLAGS.DATA_MODELING_SKIP_UNCHANGED_BUILDS] && !savedQuery.managed_viewset_kind && (
                <QuillSkipUnchangedBuildsSwitch savedQueryId={savedQuery.id} disabledReason={accessReason} />
            )}
            <RefreshModeSettings savedQuery={savedQuery} disabledReason={refreshModeReason} />
        </>
    )
}

function UnmaterializedSettings({
    savedQuery,
    kind,
    blockedReason,
}: {
    savedQuery: DataWarehouseSavedQuery
    kind: 'view' | 'endpoint'
    blockedReason: string | undefined
}): JSX.Element {
    const jobsLogic = materializationJobsLogic({ viewId: savedQuery.id, kind })
    const { initialSyncFrequency, incrementalCheck, incrementalDraft } = useValues(jobsLogic)
    const { setInitialSyncFrequency, setIncrementalDraft } = useActions(jobsLogic)

    return (
        <>
            <Text size="xs" className="m-0">
                Materialized views are a way to pre-compute data in your data warehouse. This allows you to run queries
                faster and more efficiently.{' '}
                <Button
                    variant="link"
                    size="inline"
                    render={<LinkPrimitive to={MATERIALIZATION_DOCS_URL} target="_blank" />}
                    data-attr="materializing-help"
                >
                    Learn more about materialization
                </Button>
            </Text>
            {kind !== 'endpoint' && (
                <QuillSyncFrequencySelect
                    data-attr="initial-sync-frequency"
                    bounds={savedQuery.sync_frequency_bounds}
                    disabledReason={blockedReason}
                    value={defaultCadenceWithin(savedQuery.sync_frequency_bounds, initialSyncFrequency)}
                    onChange={(newValue) => setInitialSyncFrequency(newValue)}
                />
            )}
            {kind !== 'endpoint' && (
                <div className="max-w-160">
                    <QuillIncrementalConfigOptions
                        check={incrementalCheck}
                        draft={incrementalDraft}
                        onChange={setIncrementalDraft}
                    />
                </div>
            )}
        </>
    )
}

export function QuillMaterializationSettings({
    savedQuery,
    kind,
}: {
    savedQuery: DataWarehouseSavedQuery
    kind: 'view' | 'endpoint'
}): JSX.Element {
    const { savingMaterialization } = useValues(materializationJobsLogic({ viewId: savedQuery.id, kind }))
    const { materializationActionLoading } = useValues(dataWarehouseViewsLogic)
    const accessReason =
        getAccessControlDisabledReason(
            AccessControlResourceType.WarehouseObjects,
            AccessControlLevel.Editor,
            savedQuery.user_access_level
        ) ?? undefined
    const actionReason = materializationActionLoading ? 'Updating materialization' : undefined

    return (
        <div className="flex flex-col gap-4">
            {savedQuery.is_materialized ? (
                kind === 'endpoint' ? null : (
                    <MaterializedViewSettings
                        savedQuery={savedQuery}
                        accessReason={accessReason}
                        blockedReason={
                            (savingMaterialization ? 'Saving materialization settings' : undefined) ||
                            accessReason ||
                            actionReason
                        }
                    />
                )
            ) : (
                <UnmaterializedSettings
                    savedQuery={savedQuery}
                    kind={kind}
                    blockedReason={accessReason || actionReason}
                />
            )}
        </div>
    )
}
