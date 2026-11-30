import { MakeLogicType, actions, afterMount, connect, kea, key, listeners, path, props, reducers, selectors } from 'kea'
import { loaders } from 'kea-loaders'
import posthog from 'posthog-js'

import { ApiError } from 'lib/api-error'
import { dayjs } from 'lib/dayjs'
import { uuid } from 'lib/utils/dom'
import { teamLogic } from 'scenes/teamLogic'

import type { TeamPublicType, TeamType } from '~/types'

import { transactionalEmailLogImpactSessionsRetrieve } from 'products/messaging/frontend/generated/api'
import type { TransactionalEmailImpactSessionsApi } from 'products/messaging/frontend/generated/api.schemas'
import {
    environmentVisionQuotaRetrieve,
    visionObservationsRetryCreate,
    visionRequestsCreate,
    visionRequestsRetrieve,
} from 'products/replay_vision/frontend/generated/api'
import {
    type ObservationRequestApi,
    type ObservationRequestSessionApi,
    ScannerModelEnumApi,
    type VisionQuotaApi,
} from 'products/replay_vision/frontend/generated/api.schemas'
import { OBSERVATION_CREDITS_BY_MODEL } from 'products/replay_vision/frontend/replay_scanners/types'
import { getReplayVisionEditDisabledReason } from 'products/replay_vision/frontend/utils/accessControl'
import type { MonitorVerdict } from 'products/replay_vision/frontend/utils/observation'

import type { LinkTagging } from './impactSteps'

export const SCAN_POLL_INTERVAL_MS = 3000
const POLL_ERROR = "The scan may still be running, but its progress couldn't load. Try again to check on it."
export const SCAN_QUESTION = 'Did the person finish what they came to do?'
const SCAN_MODEL = ScannerModelEnumApi.Gemini3FlashPreview
const SCAN_PROMPT = `At some point in this session the person clicked a link in an email and landed on a page whose URL has a ph_workflow_run parameter. Look only at what they did from that page on, and answer this question: ${SCAN_QUESTION}`

export interface AfterClickingScanLogicProps {
    workflowId: string
    days: number
    linkTagging: LinkTagging
}

export type SessionAnswer = { sessionId: string; verdict: MonitorVerdict; reasoning: string }

export type SkipReason = 'skipped_limit' | 'skipped_quota' | 'skipped_scanner_limit'

export type CreditsLeft =
    | { kind: 'loading' }
    | { kind: 'unavailable' }
    | { kind: 'uncapped' }
    | { kind: 'left'; credits: number }

export type AfterClickingScanState =
    | { kind: 'loading-sessions' }
    | { kind: 'sessions-error' }
    | { kind: 'no-sessions' }
    | { kind: 'ready'; sessionCount: number; hasMore: boolean }
    | { kind: 'confirm'; sessionIds: string[]; credits: number; creditsLeft: CreditsLeft }
    | { kind: 'scanning'; done: number; total: number }
    | {
          kind: 'finished'
          answers: SessionAnswer[]
          skipped: Partial<Record<SkipReason, string[]>>
          withoutAnswer: number
      }
    | { kind: 'scan-error'; message: string }
    | { kind: 'every-session-failed'; sessionIds: string[] }

export function scanDisabledReason(currentTeam: TeamPublicType | TeamType | null): string | null {
    return currentTeam?.project_id && currentTeam.id !== currentTeam.project_id
        ? "Replay vision can only scan sessions in the project's main environment."
        : getReplayVisionEditDisabledReason()
}

function scanErrorMessage(error: unknown, polling: boolean): string {
    const shown = error instanceof ApiError && (error.status === 400 || error.status === 403) && error.detail
    return shown || (polling ? POLL_ERROR : "Replay vision couldn't scan these sessions. Try again.")
}

function sessionAnswer(session: ObservationRequestSessionApi): SessionAnswer | null {
    const output = session.scanner_result?.model_output as Record<string, unknown> | null | undefined
    const verdict = output?.verdict
    return verdict === 'yes' || verdict === 'no' || verdict === 'inconclusive'
        ? { sessionId: session.session_id, verdict, reasoning: String(output?.reasoning ?? '') }
        : null
}

function isSkipReason(outcome: string | null): outcome is SkipReason {
    return outcome === 'skipped_limit' || outcome === 'skipped_quota' || outcome === 'skipped_scanner_limit'
}

function latestSessions(requests: ObservationRequestApi[]): ObservationRequestSessionApi[] {
    const latest = new Map<string, ObservationRequestSessionApi>()
    for (const request of requests) {
        for (const session of request.sessions) {
            latest.set(session.session_id, session)
        }
    }
    return [...latest.values()]
}

function scanRequestsState(requests: ObservationRequestApi[]): AfterClickingScanState {
    const current = requests[requests.length - 1]
    if (current.status === 'running') {
        const started = current.sessions.filter((session) => session.state !== 'skipped')
        const done = started.filter((session) => session.state !== 'pending' && session.state !== 'running')
        return { kind: 'scanning', done: done.length, total: started.length }
    }
    const sessions = latestSessions(requests)
    const started = sessions.filter((session) => session.state !== 'skipped')
    if (started.length > 0 && started.every((session) => session.state === 'failed' || session.state === 'lost')) {
        return { kind: 'every-session-failed', sessionIds: started.map((session) => session.session_id) }
    }
    const answers = sessions.map(sessionAnswer).filter((answer): answer is SessionAnswer => answer !== null)
    const skipped: Partial<Record<SkipReason, string[]>> = {}
    for (const session of sessions) {
        if (session.state === 'skipped' && isSkipReason(session.scan_outcome)) {
            skipped[session.scan_outcome] = [...(skipped[session.scan_outcome] ?? []), session.session_id]
        }
    }
    const skippedCount = Object.values(skipped).reduce((count, ids) => count + ids.length, 0)
    return { kind: 'finished', answers, skipped, withoutAnswer: sessions.length - answers.length - skippedCount }
}

function creditsLeft(quota: VisionQuotaApi | 'unavailable' | null, quotaLoading: boolean): CreditsLeft {
    if (quotaLoading) {
        return { kind: 'loading' }
    }
    if (!quota || quota === 'unavailable' || quota.awaiting_billing_sync) {
        return { kind: 'unavailable' }
    }
    return quota.remaining === null ? { kind: 'uncapped' } : { kind: 'left', credits: quota.remaining }
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface afterClickingScanLogicValues {
    currentTeam: TeamPublicType | TeamType | null // teamLogic
    currentTeamId: number | null // teamLogic
    confirmSessionIds: string[] | null
    quota: VisionQuotaApi | 'unavailable' | null
    quotaLoading: boolean
    scanError: unknown
    scanRequests: ObservationRequestApi[]
    scanStarting: boolean
    scanState: AfterClickingScanState
    sessionIds: string[]
    sessions: TransactionalEmailImpactSessionsApi | null
    sessionsLoading: boolean
    startingSessionIds: string[] | null
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface afterClickingScanLogicActions {
    askToScan: (sessionIds: string[]) => {
        sessionIds: string[]
    }
    cancelScan: () => {
        value: true
    }
    failScan: (error: unknown) => {
        error: unknown
    }
    loadQuota: (_: void) => void
    loadQuotaFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    loadQuotaSuccess: (
        quota: VisionQuotaApi | 'unavailable',
        payload?: void
    ) => {
        quota: VisionQuotaApi | 'unavailable'
        payload?: void
    }
    loadSessions: (_: void) => void
    loadSessionsFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    loadSessionsSuccess: (
        sessions: TransactionalEmailImpactSessionsApi,
        payload?: void
    ) => {
        sessions: TransactionalEmailImpactSessionsApi
        payload?: void
    }
    scanSessions: () => {
        value: true
    }
    setScanRequest: (request: ObservationRequestApi) => {
        request: ObservationRequestApi
    }
    startScan: (sessionIds: string[]) => {
        sessionIds: string[]
    }
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface afterClickingScanLogicMeta {
    key: string
    __keaTypeGenInternalSelectorTypes: {
        sessionIds: (sessions: TransactionalEmailImpactSessionsApi | null) => string[]
        scanState: (
            sessions: TransactionalEmailImpactSessionsApi | null,
            sessionIds: string[],
            sessionsLoading: boolean,
            confirmSessionIds: string[] | null,
            quota: VisionQuotaApi | 'unavailable' | null,
            quotaLoading: boolean,
            scanRequests: ObservationRequestApi[],
            startingSessionIds: string[] | null,
            scanStarting: boolean,
            scanError: unknown
        ) => AfterClickingScanState
    }
}

export type afterClickingScanLogicType = MakeLogicType<
    afterClickingScanLogicValues,
    afterClickingScanLogicActions,
    AfterClickingScanLogicProps,
    afterClickingScanLogicMeta
>

export const afterClickingScanLogic = kea<afterClickingScanLogicType>([
    props({} as AfterClickingScanLogicProps),
    key((props) => `${props.workflowId}:${props.days}:${props.linkTagging}`),
    path((key) => ['products', 'workflows', 'frontend', 'Transactional', 'impact', 'afterClickingScanLogic', key]),
    connect(() => ({ values: [teamLogic, ['currentTeamId', 'currentTeam']] })),
    actions({
        askToScan: (sessionIds: string[]) => ({ sessionIds }),
        cancelScan: true,
        startScan: (sessionIds: string[]) => ({ sessionIds }),
        scanSessions: true,
        setScanRequest: (request: ObservationRequestApi) => ({ request }),
        failScan: (error: unknown) => ({ error }),
    }),
    loaders(({ props, values }) => ({
        sessions: [
            null as TransactionalEmailImpactSessionsApi | null,
            {
                loadSessions: async (_: void, breakpoint) => {
                    try {
                        return await transactionalEmailLogImpactSessionsRetrieve(String(values.currentTeamId), {
                            workflow_id: props.workflowId,
                            date_from: dayjs()
                                .subtract(props.days * 24, 'hour')
                                .toISOString(),
                            landed_before: dayjs().subtract(24, 'hour').toISOString(),
                        })
                    } finally {
                        breakpoint()
                    }
                },
            },
        ],
        quota: [
            null as VisionQuotaApi | 'unavailable' | null,
            {
                loadQuota: async (_: void): Promise<VisionQuotaApi | 'unavailable'> => {
                    try {
                        return await environmentVisionQuotaRetrieve(String(values.currentTeamId))
                    } catch {
                        return 'unavailable'
                    }
                },
            },
        ],
    })),
    reducers({
        confirmSessionIds: [
            null as string[] | null,
            { askToScan: (_, { sessionIds }) => sessionIds, cancelScan: () => null, startScan: () => null },
        ],
        scanRequests: [
            [] as ObservationRequestApi[],
            {
                setScanRequest: (requests, { request }) =>
                    requests.some(({ id }) => id === request.id)
                        ? requests.map((known) => (known.id === request.id ? request : known))
                        : [...requests, request],
            },
        ],
        startingSessionIds: [
            null as string[] | null,
            { startScan: (_, { sessionIds }) => sessionIds, setScanRequest: () => null },
        ],
        scanStarting: [
            false,
            { startScan: () => true, scanSessions: () => true, setScanRequest: () => false, failScan: () => false },
        ],
        scanError: [
            null as unknown,
            { startScan: () => null, scanSessions: () => null, failScan: (_, { error }) => error },
        ],
    }),
    selectors({
        sessionIds: [
            (s) => [s.sessions],
            (sessions: afterClickingScanLogicValues['sessions']): string[] =>
                sessions?.sessions.map(({ session_id }) => session_id) ?? [],
        ],
        scanState: [
            (s) => [
                s.sessions,
                s.sessionIds,
                s.sessionsLoading,
                s.confirmSessionIds,
                s.quota,
                s.quotaLoading,
                s.scanRequests,
                s.startingSessionIds,
                s.scanStarting,
                s.scanError,
            ],
            (
                sessions: afterClickingScanLogicValues['sessions'],
                sessionIds: afterClickingScanLogicValues['sessionIds'],
                sessionsLoading: afterClickingScanLogicValues['sessionsLoading'],
                confirmSessionIds: afterClickingScanLogicValues['confirmSessionIds'],
                quota: afterClickingScanLogicValues['quota'],
                quotaLoading: afterClickingScanLogicValues['quotaLoading'],
                scanRequests: afterClickingScanLogicValues['scanRequests'],
                startingSessionIds: afterClickingScanLogicValues['startingSessionIds'],
                scanStarting: afterClickingScanLogicValues['scanStarting'],
                scanError: afterClickingScanLogicValues['scanError']
            ): AfterClickingScanState => {
                if (scanError) {
                    return { kind: 'scan-error', message: scanErrorMessage(scanError, !startingSessionIds) }
                }
                if (confirmSessionIds) {
                    return {
                        kind: 'confirm',
                        sessionIds: confirmSessionIds,
                        credits: confirmSessionIds.length * OBSERVATION_CREDITS_BY_MODEL[SCAN_MODEL],
                        creditsLeft: creditsLeft(quota, quotaLoading),
                    }
                }
                if (startingSessionIds && scanStarting) {
                    return { kind: 'scanning', done: 0, total: startingSessionIds.length }
                }
                if (scanRequests.length > 0) {
                    return scanRequestsState(scanRequests)
                }
                if (sessionsLoading) {
                    return { kind: 'loading-sessions' }
                }
                if (!sessions) {
                    return { kind: 'sessions-error' }
                }
                if (sessionIds.length === 0) {
                    return { kind: 'no-sessions' }
                }
                return { kind: 'ready', sessionCount: sessionIds.length, hasMore: sessions.has_more }
            },
        ],
    }),
    listeners(({ actions, values, props, cache }) => ({
        askToScan: () => actions.loadQuota(),
        startScan: async ({ sessionIds }, breakpoint) => {
            cache.scanKey = uuid()
            // pinned: analytics event name - renaming breaks dashboards
            posthog.capture('transactional email impact scan started', {
                sessions: sessionIds.length,
                days: props.days,
            })
            const retried = latestSessions(values.scanRequests).filter(
                (session) => sessionIds.includes(session.session_id) && session.state === 'failed'
            )
            await Promise.allSettled(
                retried.flatMap(({ observation_id }) =>
                    observation_id ? [visionObservationsRetryCreate(String(values.currentTeamId), observation_id)] : []
                )
            )
            breakpoint()
            actions.scanSessions()
        },
        scanSessions: async (_, breakpoint) => {
            cache.disposables.dispose('scanPoll')
            const startingSessionIds = values.startingSessionIds
            const current = values.scanRequests[values.scanRequests.length - 1]
            let request: ObservationRequestApi
            try {
                request = startingSessionIds
                    ? await visionRequestsCreate(String(values.currentTeamId), {
                          session_ids: startingSessionIds,
                          inline: {
                              prompt: SCAN_PROMPT,
                              scanner_config: { allow_inconclusive: true },
                              model: SCAN_MODEL,
                          },
                          reference: `workflows-email:${props.workflowId}`,
                          idempotency_key: cache.scanKey,
                      })
                    : await visionRequestsRetrieve(String(values.currentTeamId), current.id)
            } catch (error) {
                breakpoint()
                actions.failScan(error)
                return
            }
            breakpoint()
            actions.setScanRequest(request)
        },
        setScanRequest: ({ request }) => {
            if (request.status === 'running') {
                cache.disposables.add(() => {
                    const timer = setTimeout(() => actions.scanSessions(), SCAN_POLL_INTERVAL_MS)
                    return () => clearTimeout(timer)
                }, 'scanPoll')
                return
            }
            // pinned: analytics event name - renaming breaks dashboards
            posthog.capture('transactional email impact scan completed', {
                sessions: request.sessions.length,
                answered: request.sessions.filter((session) => sessionAnswer(session)).length,
                days: props.days,
            })
        },
        failScan: ({ error }) => {
            // pinned: analytics event name - renaming breaks dashboards
            posthog.capture('transactional email impact scan failed', {
                stage: values.startingSessionIds ? 'start' : 'poll',
                status: error instanceof ApiError ? (error.status ?? null) : null,
                days: props.days,
            })
        },
    })),
    afterMount(({ actions }) => actions.loadSessions()),
])
