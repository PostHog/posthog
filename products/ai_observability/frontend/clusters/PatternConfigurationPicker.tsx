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
import { NewPatternConfigurationButton } from './NewPatternConfigurationButton'
import { getJobIdFromRunId, getLevelFromRunId } from './types'

export function PatternConfigurationPicker(): JSX.Element {
    const todayRailNav = useFeatureFlag('TODAY_RAIL_NAV')
    const { jobs } = useValues(clusteringJobsLogic)
    const { openJobsPanel } = useActions(clusteringJobsLogic)
    const {
        clusteringLevel,
        clusteringRuns,
        clusteringRunsLoading,
        currentRun,
        currentRunLoading,
        effectiveRunId,
        configurationId,
    } = useValues(clustersLogic)
    const { setClusteringLevel, setSelectedRunId } = useActions(clustersLogic)
    const runs = [...clusteringRuns]
    if (currentRun && currentRun.runId === effectiveRunId && !runs.some((run) => run.runId === effectiveRunId)) {
        runs.unshift({
            runId: currentRun.runId,
            jobId: currentRun.jobId,
            windowEnd: currentRun.windowEnd || currentRun.timestamp,
            label: dayjs(currentRun.timestamp).format('MMM D, YYYY h:mm A'),
        })
    }
    const selectedRun = runs.find((run) => run.runId === effectiveRunId)
    const activeId = configurationId || selectedRun?.jobId || (effectiveRunId && getJobIdFromRunId(effectiveRunId))
    const selectedJob = jobs.find((job) => job.id === activeId)
    const options = runs.map((run) => {
        const jobId = run.jobId || getJobIdFromRunId(run.runId)
        const name =
            jobs.find((job) => job.id === jobId)?.name ||
            run.jobName ||
            (jobId ? `Configuration ${jobId.slice(0, 8)}` : 'Unassigned run')
        const level = getLevelFromRunId(run.runId)
        return { value: run.runId, label: `${run.label} · ${name} (${level})` }
    })
    const selectRun = (runId: string | null): void => {
        const run = runs.find((item) => item.runId === runId)
        if (run) {
            setSelectedRunId(run.runId, run.jobId || getJobIdFromRunId(run.runId))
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
                {selectedJob && (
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
                {jobs.map((job) => {
                    const props = {
                        'aria-label': job.name,
                        'aria-pressed': job.id === activeId,
                        tooltip: `${job.analysis_level === 'trace' ? 'Traces' : 'Generations'}${job.enabled ? '' : ' · Disabled'}`,
                        onClick: () => setClusteringLevel(job.analysis_level, job.id),
                    }
                    return todayRailNav ? (
                        <Button
                            key={job.id}
                            size="xs"
                            variant="outline"
                            className="pattern-configuration-pill max-w-full"
                            {...props}
                        >
                            <span className="truncate">{job.name}</span>
                        </Button>
                    ) : (
                        <LemonButton
                            key={job.id}
                            size="xxsmall"
                            type="tertiary"
                            className="pattern-configuration-pill max-w-full"
                            truncate
                            {...props}
                        >
                            {job.name}
                        </LemonButton>
                    )
                })}
                <NewPatternConfigurationButton scope={clusteringLevel === 'evaluation' ? undefined : clusteringLevel} />
            </div>
        </div>
    )
}
