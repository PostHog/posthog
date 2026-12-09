import { useActions, useValues } from 'kea'
import { router } from 'kea-router'
import posthog from 'posthog-js'
import { useEffect } from 'react'

import { IconQuestion, IconScatter } from '@posthog/icons'
import { LemonBanner, LemonButton, LemonSegmentedButton, LemonSelect, Spinner, Tooltip } from '@posthog/lemon-ui'

import { PropertyFilters } from 'lib/components/PropertyFilters/PropertyFilters'
import { TaxonomicFilterGroupType } from 'lib/components/TaxonomicFilter/types'
import { TestAccountFilterSwitch } from 'lib/components/TestAccountFiltersSwitch'
import { dayjs } from 'lib/dayjs'
import { teamLogic } from 'scenes/teamLogic'
import { urls } from 'scenes/urls'

import { groupsModel } from '~/models/groupsModel'

import type { ClusterTrendDayApi } from '../generated/api.schemas'
import { TraceDrawerHost } from '../redesign/trace/TraceDrawerHost'
import { clusterSelection, runJob } from './clusterComparison'
import { ClusterHistoryModal } from './ClusterHistoryModal'
import { clusteringConfigLogic } from './clusteringConfigLogic'
import { ClusteringEnabledSwitch } from './ClusteringEnabledSwitch'
import { ClusteringJobsButton } from './ClusteringJobsButton'
import { clusteringJobsLogic } from './clusteringJobsLogic'
import { ClusterScatterPlot } from './ClusterScatterPlot'
import { clustersLogic } from './clustersLogic'
import { ClustersTable } from './ClustersTable'
import { clusterTrendHistoryLogic } from './clusterTrendHistoryLogic'
import { CLUSTERED_ITEM_LABELS } from './constants'
import { EvaluationFilterBar } from './EvaluationFilterBar'

export function ClustersView(): JSX.Element {
    const { currentTeamIdStrict } = useValues(teamLogic)
    const { config } = useValues(clusteringConfigLogic)
    return config.trends_enabled ? <TrendClustersView teamId={String(currentTeamIdStrict)} /> : <ClusterResults />
}

function TrendClustersView({ teamId }: { teamId: string }): JSX.Element {
    const logic = clusterTrendHistoryLogic({ teamId })
    const { history, historyFailed } = useValues(logic)
    const { loadHistory } = useActions(logic)
    return (
        <>
            {historyFailed && (
                <LemonBanner type="warning" action={{ children: 'Retry', onClick: loadHistory }}>
                    Daily group history could not be loaded.
                </LemonBanner>
            )}
            <ClusterResults history={history} />
        </>
    )
}

function ClusterResults({ history }: { history?: ClusterTrendDayApi[] }): JSX.Element {
    const {
        clusteringLevel,
        clusteringRuns,
        clusteringRunsLoading,
        currentRun,
        currentRunLoading,
        filteredSortedClusters,
        effectiveRunId,
        selectedRunId,
        isScatterPlotExpanded,
        propertyFilters,
        shouldFilterTestAccounts,
        propertyFilteredItemIdsLoading,
    } = useValues(clustersLogic)
    const {
        setClusteringLevel,
        setSelectedRunId,
        toggleScatterPlotExpanded,
        setPropertyFilters,
        setShouldFilterTestAccounts,
    } = useActions(clustersLogic)
    const { groupsTaxonomicTypes } = useValues(groupsModel)
    const { jobs } = useValues(clusteringJobsLogic)
    const { config, configLoading } = useValues(clusteringConfigLogic)
    const { searchParams } = useValues(router)
    const { jobNames, jobId, jobRuns, days, today, options } = clusterSelection(
        clusteringLevel,
        jobs,
        clusteringRuns,
        history ?? [],
        selectedRunId,
        currentRun,
        searchParams
    )
    const update = (changes: Record<string, string | undefined>, runId: string | null = effectiveRunId): void => {
        router.actions.push(urls.aiObservabilityClusters(runId || undefined), {
            ...searchParams,
            compareDate: undefined,
            clusterLevel: clusteringLevel,
            ...changes,
        })
    }
    const requestedRun = today?.runId
    useEffect(() => {
        if (requestedRun && (requestedRun !== effectiveRunId || searchParams.compareDate !== undefined)) {
            router.actions.replace(urls.aiObservabilityClusters(requestedRun), {
                ...router.values.searchParams,
                clusterLevel: clusteringLevel,
                clusterDate: today?.day,
                clusterView: undefined,
                compareDate: undefined,
            })
        }
    }, [requestedRun, effectiveRunId, clusteringLevel, today?.day, searchParams.compareDate])
    const navigate = (id: string, day?: string): void => {
        update(
            {
                clusterView: undefined,
                clusterDate: day,
                clusterGroup: undefined,
            },
            id
        )
    }
    const showRun =
        !!currentRun &&
        currentRun.runId === effectiveRunId &&
        (!history || (today ? effectiveRunId === today.runId : jobRuns.some((r) => r.runId === effectiveRunId)))
    const isLoading = clusteringRunsLoading || currentRunLoading || (!!today && effectiveRunId !== today.runId)
    const historyOnly = !!today && !isLoading && !showRun
    const filtered = propertyFilters.length > 0 || shouldFilterTestAccounts
    const focus = [today, ...days].flatMap((d) => d?.groups ?? []).find((g) => g.id === searchParams.clusterGroup)

    return (
        <div className="space-y-4 @container">
            {!configLoading && !config.enabled && (
                <LemonBanner type="info">
                    Clustering is off. Enable it to include this project in scheduled runs.
                </LemonBanner>
            )}
            <div className="flex items-center justify-between gap-2 flex-wrap">
                <div className="flex items-center gap-2 flex-wrap">
                    <LemonSegmentedButton
                        value={clusteringLevel === 'evaluation' ? undefined : clusteringLevel}
                        onChange={setClusteringLevel}
                        options={[
                            { value: 'trace', label: 'Traces' },
                            { value: 'generation', label: 'Generations' },
                        ]}
                        size="small"
                        data-attr="clusters-level-toggle"
                    />
                    {history ? (
                        <>
                            <LemonSelect
                                size="small"
                                aria-label="Clustering job"
                                value={jobId}
                                options={[...jobNames].map(([value, label]) => ({ value, label }))}
                                placeholder="Select a job"
                                onChange={(id) => {
                                    posthog.capture('llma clusters job selected', { level: clusteringLevel })
                                    const targetDays = history
                                        .filter((d) => d.jobId === id && d.analysisLevel === clusteringLevel)
                                        .sort((a, b) => b.day.localeCompare(a.day))
                                    const date = today?.day ?? currentRun?.timestamp.slice(0, 10)
                                    const target = targetDays.find((d) => d.day === date) ?? targetDays[0]
                                    const runs = clusteringRuns.filter((r) => runJob(r) === id)
                                    const saved = runs.find((r) => r.timestamp?.slice(0, 10) === date) ?? runs[0]
                                    update(
                                        {
                                            clusterJob: id,
                                            clusterView: undefined,
                                            clusterDate: target?.day,
                                            clusterGroup: undefined,
                                        },
                                        target?.runId ?? saved?.runId ?? null
                                    )
                                }}
                            />
                            <LemonSelect
                                size="small"
                                aria-label="Run date (UTC)"
                                data-attr="clusters-run-select"
                                value={
                                    today?.runId ??
                                    (jobRuns.some((r) => r.runId === effectiveRunId)
                                        ? (effectiveRunId ?? undefined)
                                        : undefined)
                                }
                                options={options.map((o) => ({
                                    value: o.value,
                                    label: dayjs.utc(o.date).isValid()
                                        ? dayjs.utc(o.date).format(o.daily ? 'MMM D, YYYY' : 'MMM D, YYYY HH:mm [UTC]')
                                        : o.date,
                                }))}
                                placeholder="Select a run date"
                                loading={clusteringRunsLoading}
                                disabledReason={!options.length ? 'No runs for this job' : undefined}
                                onChange={(id) => navigate(id, days.find((d) => d.runId === id)?.day)}
                            />
                        </>
                    ) : (
                        <LemonSelect
                            size="small"
                            value={effectiveRunId || undefined}
                            onChange={(value) => setSelectedRunId(value || null)}
                            options={clusteringRuns.map((run) => ({
                                value: run.runId,
                                label: `${jobNames.get(runJob(run))} · ${run.label}`,
                            }))}
                            placeholder={clusteringRunsLoading ? 'Loading runs…' : 'Select a run'}
                            loading={clusteringRunsLoading}
                            disabledReason={!clusteringRuns.length ? 'No clustering runs yet' : undefined}
                            data-attr="clusters-run-select"
                        />
                    )}
                    {today?.previousDay && (
                        <span className="text-xs text-muted">
                            Compared with {dayjs.utc(today.previousDay).format('MMM D, YYYY')}
                        </span>
                    )}
                    {isLoading && <Spinner className="text-base" captureTime />}
                </div>
                <div className="flex items-center gap-2 flex-wrap">
                    <ClusteringEnabledSwitch />
                    <ClusteringJobsButton />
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
            {showRun && currentRun && (
                <div className="text-xs text-muted">
                    {currentRun.totalItemsAnalyzed.toLocaleString()} {CLUSTERED_ITEM_LABELS[clusteringLevel]}{' '}
                    {today ? 'sampled' : 'analyzed'} ·{' '}
                    {today ? (
                        dayjs.utc(today.day).format('MMM D, YYYY [UTC]')
                    ) : (
                        <>
                            {dayjs(currentRun.windowStart).format('MMM D')}–
                            {dayjs(currentRun.windowEnd).format('MMM D, YYYY')}
                        </>
                    )}
                </div>
            )}
            {clusteringLevel !== 'evaluation' && (
                <div className="flex gap-x-4 gap-y-2 items-center flex-wrap">
                    <PropertyFilters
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
                    <Tooltip title="Filter the items shown in this run by their properties. This does not change how clusters are created or affect future runs.">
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
            {today && filtered && (
                <div className="text-xs text-muted">Clear filters to compare the full sample across dates.</div>
            )}
            <EvaluationFilterBar />
            {today && !today.clustered && !isLoading ? (
                <div className="rounded border p-6 text-center text-muted">
                    Too few {CLUSTERED_ITEM_LABELS[clusteringLevel]} to cluster on this date. Select an earlier date.
                </div>
            ) : historyOnly || (showRun && (filteredSortedClusters.length > 0 || (today?.clustered && !filtered))) ? (
                <div
                    className={
                        isScatterPlotExpanded && !historyOnly
                            ? 'grid grid-cols-1 @[1400px]:grid-cols-[minmax(0,5fr)_minmax(360px,3fr)] gap-4 items-start'
                            : ''
                    }
                >
                    <div className="min-w-0">
                        {historyOnly && (
                            <div className="text-sm text-muted mb-2">
                                Only group totals are available for this date.
                            </div>
                        )}
                        {(!historyOnly || !filtered) && (
                            <ClustersTable
                                historyOnly={historyOnly}
                                today={filtered ? undefined : today}
                                onHistory={(id) => {
                                    posthog.capture('llma clusters daily comparison selected', { group_selected: true })
                                    update({ clusterGroup: id })
                                }}
                            />
                        )}
                    </div>
                    {isScatterPlotExpanded && !historyOnly && (
                        <div className="min-w-0 border rounded bg-surface-primary p-3 sticky top-4">
                            <ClusterScatterPlot />
                            <div className="flex justify-between items-center gap-2 text-xs text-muted mt-3">
                                <span>Drag to zoom · Double-click to reset</span>
                                <Tooltip
                                    title="Each dot is an item. Similar items sit near each other. Hover a cluster row to highlight its dots, or click a dot to open its conversation."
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
                        ? 'Loading clusters…'
                        : showRun
                          ? 'No clusters match the current filters.'
                          : config.enabled
                            ? 'No clustering runs yet. Scheduled analysis needs at least 10 eligible items. Check your jobs and their filters to see what’s included.'
                            : 'No clustering runs yet. Enable clustering to start finding patterns in your data.'}
                </div>
            )}
            {focus && today && (
                <ClusterHistoryModal
                    group={focus}
                    days={days}
                    selected={today.day}
                    onClose={() => update({ clusterGroup: undefined })}
                    onSelect={(d) => navigate(d.runId, d.day)}
                />
            )}
            <TraceDrawerHost listId="clusters" />
        </div>
    )
}
