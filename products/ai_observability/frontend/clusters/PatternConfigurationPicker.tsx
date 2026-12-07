import './PatternConfigurationPicker.scss'

import { useActions, useValues } from 'kea'

import { IconPencil } from '@posthog/icons'
import { LemonButton, LemonSegmentedButton, LemonSelect, Spinner } from '@posthog/lemon-ui'

import { AccessControlAction } from 'lib/components/AccessControlAction'

import { AccessControlLevel, AccessControlResourceType } from '~/types'

import { clusteringJobsLogic } from './clusteringJobsLogic'
import { clustersLogic } from './clustersLogic'
import { NewPatternConfigurationButton } from './NewPatternConfigurationButton'
import { getJobIdFromRunId } from './types'

export function PatternConfigurationPicker(): JSX.Element {
    const { jobs } = useValues(clusteringJobsLogic)
    const { openJobsPanel } = useActions(clusteringJobsLogic)
    const {
        clusteringLevel,
        visibleRuns,
        clusteringRunsLoading,
        currentRun,
        currentRunLoading,
        effectiveRunId,
        configurationId,
    } = useValues(clustersLogic)
    const { setClusteringLevel, setSelectedRunId } = useActions(clustersLogic)
    const selectedRun = visibleRuns.find((run) => run.runId === effectiveRunId)
    const activeId =
        configurationId ||
        selectedRun?.jobId ||
        (currentRun?.runId === effectiveRunId && currentRun?.jobId) ||
        (effectiveRunId && getJobIdFromRunId(effectiveRunId))
    const selectedJob = jobs.find((job) => job.id === activeId)
    const scope = clusteringLevel === 'evaluation' ? undefined : clusteringLevel
    const options = visibleRuns.map((run) => {
        const jobId = run.jobId || getJobIdFromRunId(run.runId)
        const name =
            jobs.find((job) => job.id === jobId)?.name ||
            run.jobName ||
            (jobId ? `Configuration ${jobId.slice(0, 8)}` : 'Unassigned run')
        return { value: run.runId, label: configurationId ? run.label : `${name} · ${run.label}` }
    })
    if (configurationId && scope) {
        options.push({ value: 'all', label: 'Show runs from all configurations' })
    }

    return (
        <div className="min-w-0 flex-1 space-y-3">
            <div className="flex flex-wrap items-center gap-2" role="group" aria-label="Pattern configurations">
                {jobs.map((job) => (
                    <LemonButton
                        key={job.id}
                        size="small"
                        type="secondary"
                        className="pattern-configuration-pill max-w-full"
                        truncate
                        aria-label={job.name}
                        aria-pressed={job.id === activeId}
                        active={job.id === activeId}
                        tooltip={`${job.analysis_level === 'trace' ? 'Traces' : 'Generations'}${job.enabled ? '' : ' · Disabled'}`}
                        onClick={() => setClusteringLevel(job.analysis_level, job.id)}
                    >
                        {job.name}
                    </LemonButton>
                ))}
                <NewPatternConfigurationButton scope={scope} />
            </div>
            <div className="flex flex-wrap items-center gap-2">
                <LemonSegmentedButton
                    value={scope}
                    onChange={(level) => setClusteringLevel(level)}
                    options={[
                        { value: 'trace', label: 'Traces' },
                        { value: 'generation', label: 'Generations' },
                    ]}
                    size="small"
                    data-attr="clusters-level-toggle"
                />
                <LemonSelect
                    size="small"
                    value={effectiveRunId || undefined}
                    onChange={(value) =>
                        value === 'all' && scope ? setClusteringLevel(scope) : setSelectedRunId(value || null)
                    }
                    options={options}
                    placeholder={clusteringRunsLoading ? 'Loading runs…' : 'Select a run'}
                    loading={clusteringRunsLoading}
                    disabledReason={!options.length ? 'No pattern runs yet' : undefined}
                    data-attr="clusters-run-select"
                />
                {selectedJob && (
                    <AccessControlAction
                        resourceType={AccessControlResourceType.AiObservabilityClusters}
                        minAccessLevel={AccessControlLevel.Editor}
                    >
                        <LemonButton
                            type="secondary"
                            size="small"
                            icon={<IconPencil />}
                            className="max-w-full"
                            truncate
                            onClick={() => openJobsPanel(selectedJob)}
                        >
                            Edit {selectedJob.name}
                        </LemonButton>
                    </AccessControlAction>
                )}
                {(clusteringRunsLoading || currentRunLoading) && <Spinner className="text-base" captureTime />}
            </div>
        </div>
    )
}
