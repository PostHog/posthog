import type { ClusteringJobApi, GenerationTrendDayApi, GenerationTrendGroupApi } from '../generated/api.schemas'
import type { ClusteringLevel, ClusteringRun, ClusteringRunOption } from './types'
import { getJobIdFromRunId, getTimestampBoundsFromRunId } from './types'

export interface GroupComparison {
    group: GenerationTrendGroupApi
    count: number
    share: number
    previousShare: number | null
    change: number | null
    status: 'New' | 'Continuing' | 'Returning' | 'Disappeared' | null
}

export function compareClusterDays(today: GenerationTrendDayApi, previous?: GenerationTrendDayApi): GroupComparison[] {
    if (!today.clustered || !today.sampled) {
        return []
    }
    const baseline =
        previous?.clustered && previous.sampled && previous.job_id === today.job_id && previous.day < today.day
            ? previous
            : undefined
    const before = new Map(baseline?.groups.map((g) => [g.id, g]))
    const current = new Map(today.groups.map((g) => [g.id, g]))
    const rows: GroupComparison[] = []
    const groups = new Map([...before, ...current])
    for (const [id, group] of groups) {
        const count = current.get(id)?.count ?? 0
        const share = (100 * count) / today.sampled
        const previousShare = baseline ? (100 * (before.get(id)?.count ?? 0)) / baseline.sampled : null
        let status: GroupComparison['status'] = null
        if (baseline) {
            if (!current.has(id)) {
                status = 'Disappeared'
            } else if (before.has(id)) {
                status = 'Continuing'
            } else {
                status = group.first_seen > baseline.day ? 'New' : 'Returning'
            }
        } else if (group.first_seen === today.day) {
            status = 'New'
        }
        rows.push({
            group,
            count,
            share,
            previousShare,
            change: previousShare === null ? null : share - previousShare,
            status,
        })
    }
    return rows.sort(
        (a, b) =>
            b.count - a.count || (b.previousShare ?? 0) - (a.previousShare ?? 0) || a.group.id.localeCompare(b.group.id)
    )
}

export function runJob(run: ClusteringRunOption): string {
    return run.jobId || getJobIdFromRunId(run.runId) || 'unassigned'
}

interface ClusterSelection {
    jobNames: Map<string, string>
    jobId: string | undefined
    jobRuns: ClusteringRunOption[]
    days: GenerationTrendDayApi[]
    today?: GenerationTrendDayApi
    previous?: GenerationTrendDayApi
    options: { value: string; date: string; daily: boolean }[]
}

export function clusterSelection(
    level: ClusteringLevel,
    jobs: ClusteringJobApi[],
    runs: ClusteringRunOption[],
    history: GenerationTrendDayApi[],
    runId: string | null,
    loadedRun: ClusteringRun | null,
    params: { clusterJob?: string; clusterDate?: string }
): ClusterSelection {
    const latest = runs.find((r) => r.runId === runId)
    const runJobId = latest ? runJob(latest) : runId ? (getJobIdFromRunId(runId) ?? 'unassigned') : null
    const jobNames = new Map(jobs.filter((j) => j.analysis_level === level).map((j) => [j.id, j.name]))
    for (const run of runs) {
        const id = runJob(run)
        if (!jobNames.has(id)) {
            jobNames.set(id, run.jobName || (id === 'unassigned' ? 'Unassigned run' : `Job ${id.slice(0, 8)}`))
        }
    }
    for (const d of history.filter((day) => day.analysis_level === level)) {
        jobNames.set(d.job_id, d.job_name)
    }
    if (runJobId && !jobNames.has(runJobId)) {
        jobNames.set(runJobId, runJobId === 'unassigned' ? 'Unassigned run' : `Job ${runJobId.slice(0, 8)}`)
    }
    const jobId =
        params.clusterJob && jobNames.has(params.clusterJob)
            ? params.clusterJob
            : (runJobId ?? jobNames.keys().next().value)
    const jobRuns = runs.filter((r) => runJob(r) === jobId)
    if (loadedRun && loadedRun.runId === runId && runJobId === jobId && !latest) {
        jobRuns.push({
            runId: loadedRun.runId,
            windowEnd: loadedRun.windowEnd,
            label: loadedRun.timestamp,
            timestamp: loadedRun.timestamp,
        })
    }
    const days = history
        .filter((day) => day.analysis_level === level && day.job_id === jobId)
        .sort((a, b) => b.day.localeCompare(a.day))
    const runDate = (latest?.timestamp ?? (loadedRun?.runId === runId ? loadedRun?.timestamp : undefined))?.slice(0, 10)
    const linkDate =
        runId && /^\d+_(trace|generation)_\d{8}_/.test(runId)
            ? getTimestampBoundsFromRunId(runId).dayStart.slice(0, 10)
            : undefined
    const selected = days.find((day) => day.run_id === runId)
    const today =
        selected ??
        days.find((day) => day.day === (params.clusterDate ?? runDate ?? linkDate)) ??
        (!runDate && !linkDate ? days[0] : undefined)
    const previous = today && days.find((day) => day.clustered && day.day < today.day)
    const dailyDates = new Set(days.map((day) => day.day))
    const options = [
        ...days.map((day) => ({ value: day.run_id, date: day.day, daily: true })),
        ...jobRuns
            .filter((run) => !dailyDates.has(run.timestamp?.slice(0, 10) ?? '') && !run.runId.endsWith('_daily'))
            .map((run) => ({ value: run.runId, date: run.timestamp ?? run.label, daily: false })),
    ].sort((a, b) => b.date.localeCompare(a.date))
    return { jobNames, jobId, jobRuns, days, today, previous, options }
}

export function percentagePoints(change: number | null): string {
    if (change === null) {
        return '—'
    }
    const rounded = Number(change.toFixed(1))
    return `${rounded > 0 ? '+' : ''}${rounded.toFixed(1)} pp`
}
