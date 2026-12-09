import type { ClusteringJobApi, ClusterTrendDayApi } from '../generated/api.schemas'
import type { ClusteringLevel, ClusteringRun, ClusteringRunOption } from './types'
import { getJobIdFromRunId } from './types'

export function runJob(run: Pick<ClusteringRunOption, 'jobId' | 'runId'>): string {
    return run.jobId || getJobIdFromRunId(run.runId) || 'unassigned'
}

interface ClusterSelection {
    jobNames: Map<string, string>
    jobId: string | undefined
    jobRuns: ClusteringRunOption[]
    days: ClusterTrendDayApi[]
    today?: ClusterTrendDayApi
    options: { value: string; date: string; daily: boolean }[]
}

export function clusterSelection(
    level: ClusteringLevel,
    jobs: ClusteringJobApi[],
    runs: ClusteringRunOption[],
    history: ClusterTrendDayApi[],
    runId: string | null,
    loadedRun: ClusteringRun | null,
    params: { clusterJob?: string; clusterDate?: string }
): ClusterSelection {
    const levelDays = history.filter((day) => day.analysisLevel === level).sort((a, b) => b.day.localeCompare(a.day))
    const linkedRun = runs.find((r) => r.runId === runId)
    const linkedDay = levelDays.find((d) => d.runId === runId)
    const runJobId = linkedDay?.jobId ?? (runId ? runJob(linkedRun ?? { runId }) : null)
    const jobNames = new Map(jobs.filter((j) => j.analysis_level === level).map((j) => [j.id, j.name]))
    for (const run of runs) {
        const id = runJob(run)
        if (!jobNames.has(id)) {
            jobNames.set(id, run.jobName || (id === 'unassigned' ? 'Unassigned run' : `Job ${id.slice(0, 8)}`))
        }
    }
    for (const d of levelDays) {
        jobNames.set(d.jobId, d.jobName)
    }
    if (runJobId && !jobNames.has(runJobId)) {
        jobNames.set(runJobId, runJobId === 'unassigned' ? 'Unassigned run' : `Job ${runJobId.slice(0, 8)}`)
    }
    const requestedJob = params.clusterJob && jobNames.has(params.clusterJob) ? params.clusterJob : undefined
    const latestJob = runs.length ? runJob(runs[0]) : levelDays[0]?.jobId
    const jobId = runJobId ?? requestedJob ?? latestJob ?? jobNames.keys().next().value
    const jobRuns = runs.filter((r) => runJob(r) === jobId)
    if (loadedRun && loadedRun.runId === runId && runJobId === jobId && !linkedRun) {
        jobRuns.push({
            runId: loadedRun.runId,
            windowEnd: loadedRun.windowEnd,
            label: loadedRun.timestamp,
            timestamp: loadedRun.timestamp,
        })
    }
    const days = levelDays.filter((day) => day.jobId === jobId)
    const defaultDay = params.clusterDate ? days.find((day) => day.day === params.clusterDate) : days[0]
    const today = runId ? linkedDay : defaultDay
    const dailyRunIds = new Set(days.map((day) => day.runId))
    const options = [
        ...days.map((day) => ({ value: day.runId, date: day.day, daily: true })),
        ...jobRuns
            .filter((run) => !dailyRunIds.has(run.runId))
            .map((run) => ({
                value: run.runId,
                date: run.timestamp ?? run.label,
                daily: false,
            })),
    ].sort((a, b) => b.date.localeCompare(a.date))
    return { jobNames, jobId, jobRuns, days, today, options }
}

export function percentagePoints(change: number | null): string {
    if (change === null) {
        return '—'
    }
    const rounded = Number(change.toFixed(1))
    return `${rounded > 0 ? '+' : ''}${rounded.toFixed(1)} pp`
}
