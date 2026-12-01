// Mirrors the backend's push-history rule in pull_request_list.py. The latest run per workflow decides
// the verdict, and wall time runs from the earliest start to the latest completed end among the runs
// that are not no-ops.

import type { PushCISampleApi } from '../generated/api.schemas'
import { WorkflowRun, isDecisiveFailure } from './lifecycle'
import { isNoOpRun } from './runHealth'
import { VERDICT_COLOR } from './runStatus'

export interface PushRound {
    headSha: string
    startedAt: string | null
    /** Null until a run that did CI work completes. */
    wallSeconds: number | null
    failed: boolean
    pending: boolean
}

export function pushRoundFromSample(sample: PushCISampleApi): PushRound {
    return {
        headSha: sample.head_sha,
        startedAt: sample.started_at,
        wallSeconds: sample.wall_seconds,
        failed: sample.failed,
        pending: sample.pending,
    }
}

function sortedTimes(times: (string | null)[]): string[] {
    return times.filter((at): at is string => !!at).sort()
}

export function pushRoundOf(headSha: string, runs: WorkflowRun[]): PushRound {
    const latestByWorkflow = new Map<string, WorkflowRun>()
    for (const run of runs) {
        const seen = latestByWorkflow.get(run.workflow)
        if (!seen || (run.startedAt ?? '') > (seen.startedAt ?? '')) {
            latestByWorkflow.set(run.workflow, run)
        }
    }
    const latest = [...latestByWorkflow.values()]
    const workRuns = runs.filter((run) => !isNoOpRun(run))
    const startedAt = sortedTimes(runs.map((run) => run.startedAt))[0] ?? null
    const workStart = sortedTimes(workRuns.map((run) => run.startedAt))[0]
    const workEnd = sortedTimes(workRuns.map((run) => run.finishedAt)).at(-1)
    return {
        headSha,
        startedAt,
        wallSeconds:
            workStart && workEnd ? Math.max(0, Math.round((Date.parse(workEnd) - Date.parse(workStart)) / 1000)) : null,
        failed: latest.some((run) => isDecisiveFailure(run.conclusion)),
        pending: latest.some((run) => run.conclusion === null),
    }
}

export function pushRoundColor(round: PushRound): string {
    return round.failed ? VERDICT_COLOR.danger : round.pending ? VERDICT_COLOR.warning : VERDICT_COLOR.success
}

export function pushRoundVerdictLabel(round: PushRound): string {
    if (round.failed) {
        return round.pending ? 'failing · still running' : 'failed'
    }
    return round.pending ? 'running' : 'passed'
}
