import { useActions, useValues } from 'kea'

import { IconQuestion, IconScatter } from '@posthog/icons'
import { LemonBanner, LemonButton, Spinner, Tooltip } from '@posthog/lemon-ui'
import { Button, Card, Item, ItemContent, ItemDescription } from '@posthog/quill'

import { PropertyFilters } from 'lib/components/PropertyFilters/PropertyFilters'
import { QuillTestAccountFilterSwitch } from 'lib/components/QuillTestAccountFilterSwitch'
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
import { PatternSummaryCards } from './PatternSummaryCards'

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

    const runSummary = currentRun && currentRunMatchesLevel && (
        <footer aria-label="Run summary" className="border-t px-3 py-2 text-xs text-muted">
            {currentRun.totalItemsAnalyzed.toLocaleString()} {CLUSTERED_ITEM_LABELS[clusteringLevel]} analyzed ·{' '}
            {dayjs(currentRun.windowStart).format('MMM D')}–{dayjs(currentRun.windowEnd).format('MMM D, YYYY')}
            {currentRun.clusteringParams?.focus && (
                <div className="mt-1 break-words whitespace-pre-wrap">
                    <strong>Focus</strong> {currentRun.clusteringParams.focus}
                </div>
            )}
        </footer>
    )
    const showMap = filteredSortedClusters.length > 0 && isScatterPlotExpanded
    const disabledMessage = 'Patterns is off. Enable it to include this project in scheduled runs.'
    const results = (
        <>
            {clusteringLevel !== 'evaluation' && (
                <div className="flex items-center justify-between flex-wrap gap-x-3 gap-y-1 border-b px-3 py-2">
                    <div className="flex items-center flex-wrap gap-1.5 min-w-0">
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
                        <Tooltip title="Filter the items shown in this run by their properties. This does not change how patterns are found or affect future runs.">
                            <IconQuestion className="text-muted" />
                        </Tooltip>
                        {propertyFilteredItemIdsLoading && <Spinner className="text-sm" captureTime />}
                    </div>
                    {todayRailNav ? (
                        <QuillTestAccountFilterSwitch
                            checked={shouldFilterTestAccounts}
                            onChange={setShouldFilterTestAccounts}
                        />
                    ) : (
                        <TestAccountFilterSwitch
                            bordered={false}
                            size="xsmall"
                            checked={shouldFilterTestAccounts}
                            onChange={setShouldFilterTestAccounts}
                        />
                    )}
                </div>
            )}
            {clusteringLevel === 'evaluation' && (
                <div className="px-3 pt-2">
                    <EvaluationFilterBar />
                </div>
            )}
            <div
                className={
                    showMap ? 'grid grid-cols-1 @[1100px]:grid-cols-[minmax(0,3fr)_minmax(360px,2fr)]' : undefined
                }
            >
                <section aria-label="Patterns table" className="min-w-0">
                    {filteredSortedClusters.length > 0 ? (
                        <ClustersTable />
                    ) : (
                        <div className="p-8 text-center text-muted">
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
                    {runSummary}
                </section>
                {showMap && (
                    <aside
                        aria-label="Pattern map"
                        className="min-w-0 border-t @[1100px]:border-t-0 @[1100px]:border-l"
                    >
                        <div className="sticky top-4 p-3">
                            <ClusterScatterPlot />
                            <div className="flex justify-between flex-wrap items-center gap-2 text-xs text-muted mt-3">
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
                    </aside>
                )}
            </div>
        </>
    )

    return (
        <>
            <QuillSurfaceContext.Provider value={todayRailNav}>
                <div data-quill={todayRailNav ? '' : undefined} className="space-y-3 @container">
                    {!configLoading &&
                        !config.enabled &&
                        (todayRailNav ? (
                            <Item tone="info" size="sm">
                                <ItemContent>
                                    <ItemDescription>{disabledMessage}</ItemDescription>
                                </ItemContent>
                            </Item>
                        ) : (
                            <LemonBanner type="info">{disabledMessage}</LemonBanner>
                        ))}
                    <div className="flex items-start justify-between gap-2 flex-wrap">
                        <PatternConfigurationPicker />
                        <div className="flex items-center flex-wrap gap-3">
                            <ClusteringEnabledSwitch />
                            {todayRailNav ? (
                                <Button
                                    size="sm"
                                    variant="outline"
                                    aria-pressed={isScatterPlotExpanded}
                                    onClick={toggleScatterPlotExpanded}
                                    data-attr="clusters-scatter-plot-toggle"
                                >
                                    <IconScatter />
                                    Map
                                </Button>
                            ) : (
                                <LemonButton
                                    size="xsmall"
                                    type="secondary"
                                    icon={<IconScatter />}
                                    active={isScatterPlotExpanded}
                                    aria-pressed={isScatterPlotExpanded}
                                    onClick={toggleScatterPlotExpanded}
                                    data-attr="clusters-scatter-plot-toggle"
                                >
                                    Map
                                </LemonButton>
                            )}
                        </div>
                    </div>
                    <PatternSummaryCards />
                    {todayRailNav ? (
                        <Card size="sm" flush>
                            {results}
                        </Card>
                    ) : (
                        <div className="rounded-lg border bg-surface-primary">{results}</div>
                    )}
                </div>
            </QuillSurfaceContext.Provider>
            <ClusteringJobsPanel />
            <TraceDrawerHost listId="clusters" />
        </>
    )
}
