import { useActions, useValues } from 'kea'

import { IconQuestion, IconScatter } from '@posthog/icons'
import { LemonBanner, LemonButton, Spinner, Tooltip } from '@posthog/lemon-ui'

import { PropertyFilters } from 'lib/components/PropertyFilters/PropertyFilters'
import { TaxonomicFilterGroupType } from 'lib/components/TaxonomicFilter/types'
import { TestAccountFilterSwitch } from 'lib/components/TestAccountFiltersSwitch'
import { dayjs } from 'lib/dayjs'
import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'
import { QuillSurfaceContext } from 'lib/ui/QuillSurface/quillSurfaceContext'

import { groupsModel } from '~/models/groupsModel'

import { TraceDrawerHost } from '../redesign/trace/TraceDrawerHost'
import { clusteringConfigLogic } from './clusteringConfigLogic'
import { ClusteringEnabledSwitch } from './ClusteringEnabledSwitch'
import { ClusteringJobsPanel } from './ClusteringJobsPanel'
import { ClusterScatterPlot } from './ClusterScatterPlot'
import { clustersLogic } from './clustersLogic'
import { ClustersTable } from './ClustersTable'
import { CLUSTERED_ITEM_LABELS } from './constants'
import { EvaluationFilterBar } from './EvaluationFilterBar'
import { PatternConfigurationPicker } from './PatternConfigurationPicker'

export function ClustersView(): JSX.Element {
    const todayRailNav = useFeatureFlag('TODAY_RAIL_NAV')
    const {
        clusteringLevel,
        configurationId,
        clusteringRunsLoading,
        currentRun,
        currentRunLoading,
        filteredSortedClusters,
        effectiveRunId,
        currentRunMatchesLevel,
        isScatterPlotExpanded,
        propertyFilters,
        shouldFilterTestAccounts,
        propertyFilteredItemIdsLoading,
    } = useValues(clustersLogic)
    const { toggleScatterPlotExpanded, setPropertyFilters, setShouldFilterTestAccounts } = useActions(clustersLogic)
    const { groupsTaxonomicTypes } = useValues(groupsModel)

    const { config, configLoading } = useValues(clusteringConfigLogic)
    const isLoading = clusteringRunsLoading || currentRunLoading

    return (
        <div className="space-y-4 @container">
            {!configLoading && !config.enabled && (
                <LemonBanner type="info">
                    Patterns is off. Enable it to include this project in scheduled runs.
                </LemonBanner>
            )}
            <div className="flex items-start justify-between gap-2 flex-wrap">
                <PatternConfigurationPicker />
                <div className="flex items-center gap-2 flex-wrap">
                    <ClusteringEnabledSwitch />

                    <LemonButton
                        size="small"
                        type="secondary"
                        icon={<IconScatter />}
                        onClick={toggleScatterPlotExpanded}
                        active={isScatterPlotExpanded}
                        data-attr="clusters-scatter-plot-toggle"
                    >
                        Map
                    </LemonButton>
                </div>
            </div>
            {currentRun && currentRunMatchesLevel && (
                <div className="text-xs text-muted">
                    {currentRun.totalItemsAnalyzed.toLocaleString()} {CLUSTERED_ITEM_LABELS[clusteringLevel]} analyzed ·{' '}
                    {dayjs(currentRun.windowStart).format('MMM D')}–{dayjs(currentRun.windowEnd).format('MMM D, YYYY')}
                </div>
            )}
            {currentRunMatchesLevel && currentRun?.clusteringParams?.focus && (
                <div className="text-sm break-words whitespace-pre-wrap">
                    <strong>Focus</strong> {currentRun.clusteringParams.focus}
                </div>
            )}
            {clusteringLevel !== 'evaluation' && (
                <div className="flex gap-x-4 gap-y-2 items-center flex-wrap">
                    <div data-quill={todayRailNav ? '' : undefined}>
                        <QuillSurfaceContext.Provider value={todayRailNav}>
                            <PropertyFilters
                                buttonSize="xsmall"
                                buttonText={clusteringLevel === 'trace' ? 'Filter traces' : 'Filter generations'}
                                propertyFilters={propertyFilters}
                                taxonomicGroupTypes={[
                                    TaxonomicFilterGroupType.EventProperties,
                                    TaxonomicFilterGroupType.PersonProperties,
                                    ...groupsTaxonomicTypes,
                                    TaxonomicFilterGroupType.Cohorts,
                                    TaxonomicFilterGroupType.HogQLExpression,
                                ]}
                                onChange={setPropertyFilters}
                                pageKey={`llm-analytics-clusters-${effectiveRunId || 'none'}`}
                            />
                        </QuillSurfaceContext.Provider>
                    </div>
                    <Tooltip title="Filter the items shown in this run by their properties. This does not change how patterns are found or affect future runs.">
                        <IconQuestion className="text-muted" />
                    </Tooltip>
                    <div className="flex-1" />
                    {propertyFilteredItemIdsLoading && <Spinner className="text-sm" captureTime />}
                    <TestAccountFilterSwitch
                        checked={shouldFilterTestAccounts}
                        onChange={setShouldFilterTestAccounts}
                    />
                </div>
            )}
            <EvaluationFilterBar />
            {filteredSortedClusters.length > 0 ? (
                <div
                    className={
                        isScatterPlotExpanded
                            ? 'grid grid-cols-1 @[1100px]:grid-cols-[minmax(0,3fr)_minmax(360px,2fr)] gap-4 items-start'
                            : ''
                    }
                >
                    <div className="min-w-0">
                        <ClustersTable />
                    </div>
                    {isScatterPlotExpanded && (
                        <div className="min-w-0 border rounded bg-surface-primary p-3 sticky top-4">
                            <ClusterScatterPlot />
                            <div className="flex justify-between items-center gap-2 text-xs text-muted mt-3">
                                <span>Drag to zoom · Double-click to reset</span>
                                <Tooltip
                                    title="Each dot is an item. Similar items sit near each other. Hover a pattern row to highlight its dots, or click a dot to open its conversation."
                                    docLink="https://posthog.com/docs/ai-observability/clusters"
                                >
                                    <span
                                        className="inline-flex items-center gap-1"
                                        data-attr="clusters-scatter-plot-wth"
                                    >
                                        <IconQuestion /> About this map
                                    </span>
                                </Tooltip>
                            </div>
                        </div>
                    )}
                </div>
            ) : (
                <div className="border rounded p-12 text-center text-muted">
                    {isLoading
                        ? 'Loading patterns…'
                        : currentRun && currentRunMatchesLevel
                          ? 'No patterns match the current filters.'
                          : configurationId
                            ? 'No runs yet for this configuration.'
                            : config.enabled
                              ? 'No pattern runs yet. Scheduled analysis needs at least 10 eligible items. Check your configurations and their filters to see what’s included.'
                              : 'No pattern runs yet. Enable Patterns to start finding patterns in your data.'}
                </div>
            )}
            <ClusteringJobsPanel />
            <TraceDrawerHost listId="clusters" />
        </div>
    )
}
