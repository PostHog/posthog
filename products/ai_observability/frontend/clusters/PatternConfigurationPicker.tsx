import './PatternConfigurationPicker.scss'

import { useActions, useValues } from 'kea'

import { IconCalendar, IconPencil } from '@posthog/icons'
import { LemonButton, LemonSelect, Spinner } from '@posthog/lemon-ui'
import { Button, Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@posthog/quill'

import { AccessControlAction } from 'lib/components/AccessControlAction'
import { dayjs } from 'lib/dayjs'
import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'

import { AccessControlLevel, AccessControlResourceType } from '~/types'

import { clusteringJobsLogic } from './clusteringJobsLogic'
import { clustersLogic } from './clustersLogic'
import { ALL_PATTERN_RUNS } from './constants'
import { NewPatternConfigurationButton } from './NewPatternConfigurationButton'
import { getJobIdFromRunId, getLevelFromRunId } from './types'

export function PatternConfigurationPicker(): JSX.Element {
    const todayRailNav = useFeatureFlag('TODAY_RAIL_NAV')
    const { jobs } = useValues(clusteringJobsLogic)
    const { openJobsPanel } = useActions(clusteringJobsLogic)
    const {
        clusteringLevel,
        visibleRuns,
        clusteringRunsLoading,
        currentRunLoading,
        effectiveRunId,
        configurationId,
        selectedRunId,
        currentRunMatchesLevel,
    } = useValues(clustersLogic)
    const { setClusteringLevel, setSelectedRunId } = useActions(clustersLogic)
    const selectedRun = visibleRuns.find((run) => run.runId === effectiveRunId)
    const activeId = configurationId || selectedRun?.jobId || (effectiveRunId && getJobIdFromRunId(effectiveRunId))
    const selectedJob = jobs.find((job) => job.id === activeId)
    const allRuns = configurationId === ALL_PATTERN_RUNS
    const options = visibleRuns.map((run) => ({
        value: run.runId,
        label: allRuns
            ? `${run.label} · ${run.jobName || jobs.find((job) => job.id === run.jobId)?.name || (run.jobId ? 'Archived configuration' : 'Unassigned')} (${getLevelFromRunId(run.runId)})`
            : run.label,
    }))
    const selectRun = (runId: string | null): void => {
        const run = visibleRuns.find((item) => item.runId === runId)
        if (run) {
            setSelectedRunId(run.runId)
        }
    }
    const date = selectedRun
        ? dayjs(selectedRun.windowEnd).format('MMM D, YYYY')
        : clusteringRunsLoading
          ? 'Loading dates…'
          : 'Select a run date'
    const disabledReason = options.length ? undefined : 'No pattern runs yet'
    const editLabel = `Edit ${selectedJob?.name}`

    return (
        <div data-quill={todayRailNav ? '' : undefined} className="min-w-0 flex-1 space-y-2">
            <div className="flex flex-wrap items-center gap-1.5">
                {todayRailNav ? (
                    <Select items={options} value={effectiveRunId} onValueChange={selectRun}>
                        <SelectTrigger
                            render={<Button variant="outline" size="xs" disabledReason={disabledReason} />}
                            aria-label={`Run date, ${date}`}
                            data-attr="clusters-run-select"
                        >
                            <IconCalendar />
                            <SelectValue>{date}</SelectValue>
                        </SelectTrigger>
                        <SelectContent>
                            {options.map((option) => (
                                <SelectItem key={option.value} value={option.value}>
                                    {option.label}
                                </SelectItem>
                            ))}
                        </SelectContent>
                    </Select>
                ) : (
                    <LemonSelect
                        size="xsmall"
                        type="secondary"
                        value={effectiveRunId || undefined}
                        icon={<IconCalendar />}
                        aria-label={`Run date, ${date}`}
                        onChange={selectRun}
                        options={options}
                        renderButtonContent={() => date}
                        disabledReason={disabledReason}
                        data-attr="clusters-run-select"
                    />
                )}
                {selectedJob && (!selectedRunId || currentRunMatchesLevel) && (
                    <AccessControlAction
                        resourceType={AccessControlResourceType.AiObservabilityClusters}
                        minAccessLevel={AccessControlLevel.Editor}
                    >
                        {todayRailNav ? (
                            <Button
                                variant="outline"
                                size="xs"
                                aria-label={editLabel}
                                tooltip={editLabel}
                                onClick={() => openJobsPanel(selectedJob)}
                            >
                                <IconPencil />
                                Edit
                            </Button>
                        ) : (
                            <LemonButton
                                type="secondary"
                                size="xsmall"
                                icon={<IconPencil />}
                                aria-label={editLabel}
                                tooltip={editLabel}
                                onClick={() => openJobsPanel(selectedJob)}
                            >
                                Edit
                            </LemonButton>
                        )}
                    </AccessControlAction>
                )}
                {(clusteringRunsLoading || currentRunLoading) && <Spinner className="text-xs" captureTime />}
            </div>
            <div className="flex flex-wrap items-center gap-1.5" role="group" aria-label="Pattern configurations">
                {[
                    ...jobs.map((job) => ({
                        id: job.id,
                        name: job.name,
                        level: job.analysis_level,
                        tooltip: `${job.analysis_level === 'trace' ? 'Traces' : 'Generations'}${job.enabled ? '' : ' · Disabled'}`,
                    })),
                    {
                        id: ALL_PATTERN_RUNS,
                        name: 'All runs',
                        level: clusteringLevel === 'generation' ? ('generation' as const) : ('trace' as const),
                        tooltip: 'Includes runs from deleted configurations and unassigned runs',
                    },
                ].map((choice) => {
                    const props = {
                        'aria-label': choice.name,
                        'aria-pressed': choice.id === activeId,
                        tooltip: choice.tooltip,
                        onClick: () => setClusteringLevel(choice.level, choice.id),
                    }
                    return todayRailNav ? (
                        <Button
                            key={choice.id}
                            size="xs"
                            variant="outline"
                            className="pattern-configuration-pill max-w-full"
                            {...props}
                        >
                            <span className="truncate">{choice.name}</span>
                        </Button>
                    ) : (
                        <LemonButton
                            key={choice.id}
                            size="xxsmall"
                            type="tertiary"
                            className="pattern-configuration-pill max-w-full"
                            truncate
                            {...props}
                        >
                            {choice.name}
                        </LemonButton>
                    )
                })}
                <NewPatternConfigurationButton scope={clusteringLevel === 'evaluation' ? undefined : clusteringLevel} />
            </div>
        </div>
    )
}
